import asyncio
import hashlib
import io
import json
import sys
import wave
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from aiohttp import web

from runtime.inference.voice_conversion.catalog import DownloadFile, VoiceConversionCatalog
from runtime.inference.voice_conversion.contract import PreparedVoice, VoiceConversionError, VoiceConversionErrorCode
from runtime.inference.voice_conversion.installer import VoiceConversionInstaller
from runtime.inference.voice_conversion.providers.local_worker import LocalWorkerProvider
from runtime.workers.vc_host.dsp import LiveWindow, decode_s16, encode_s16, prepare_reference, read_prepared, resample
from runtime.workers.vc_host.protocol import MAGIC, VcProtocolError, encode_message, read_message
from runtime.workers.vc_host.server import VcWorker, serve


def tone(rate: int, seconds: float, hertz: float = 220.0, level: float = 0.3) -> np.ndarray:
    return (np.sin(2 * np.pi * hertz * np.arange(round(rate * seconds)) / rate) * level).astype(np.float32)


# --- Messages --------------------------------------------------------------------------------------------------------


def test_messages_survive_the_pipe_and_damage_is_noticed():
    data = encode_message({"op": "convert"}, b"\1\2")
    assert read_message(io.BytesIO(data)) == ({"op": "convert"}, b"\1\2")
    assert read_message(io.BytesIO(b"")) is None
    for broken in (data[:-1], data[:5], b"XXXX" + data[4:], MAGIC + b"\xff" * 8):
        with pytest.raises(VcProtocolError):
            read_message(io.BytesIO(broken))


def test_the_worker_answers_errors_and_goes_on():
    out = io.BytesIO()
    serve(VcWorker(), io.BytesIO(
        encode_message({"op": "nonsense"}) + encode_message({"op": "__init__"})
        + encode_message({"op": "convert", "stream": "x"}, b"\0\0") + encode_message({"op": "health"})
    ), out)
    out.seek(0)
    replies = [read_message(out)[0] for _ in range(4)]
    assert [reply["ok"] for reply in replies] == [False, False, False, True]


# --- Signal processing -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("source, target", [(48000, 22050), (24000, 22050), (22050, 48000), (16000, 48000), (48000, 16000)])
def test_resampling_keeps_speech_and_removes_sound_that_would_fold_back(source, target):
    middle = slice(target // 10, -target // 10)
    result = resample(tone(source, 0.5), source, target)
    assert np.abs(result - tone(target, 0.5)[:len(result)])[middle].max() < 0.003
    if target < source:
        assert np.abs(resample(tone(source, 0.5, target * 0.55), source, target)[middle]).max() < 0.01


def test_resampling_a_part_equals_the_same_part_of_the_whole():
    speech = tone(48000, 0.5)
    whole = resample(speech, 48000, 22050)
    assert np.allclose(resample(speech, 48000, 22050, 3000, 2000), whole[3000:5000], atol=1e-6)


@pytest.mark.parametrize("rate", [16000, 24000, 44100, 48000])
def test_live_window_joins_shifted_results_without_a_dip(rate):
    window = LiveWindow(rate, 5, 30)
    speech, output = tone(rate, 3.2), []
    for index in range(20):
        assert window.push(speech[index * window.block:(index + 1) * window.block])
        # A model places its waveform slightly differently every time.
        shift = int(index * 0.41 % 1 * rate / 220)
        output.append(window.take(np.roll(window.source(rate), shift), rate))
    joined = np.concatenate(output)[window.block * 7:]
    frame = rate // 200
    loudness = np.sqrt(np.square(joined[:len(joined) // frame * frame].reshape(-1, frame)).mean(axis=1))
    assert loudness.min() > 0.17 and loudness.max() < 0.25


def test_live_window_rests_in_silence_and_forgets_after_reset():
    window = LiveWindow(48000, 5, 30)
    noise = np.full(window.block, 0.0005, dtype=np.float32)
    assert not window.push(noise)
    assert not window.take(None, 48000).any()
    for _ in range(3):
        window.push(tone(48000, 0.16))
        window.take(window.source(48000), 48000)
    window.reset()
    assert not window.push(np.zeros(window.block, dtype=np.float32))
    assert not window.take(None, 48000).any()
    with pytest.raises(ValueError, match="too little"):
        window.push(tone(48000, 0.16))
        window.take(np.zeros(100, dtype=np.float32), 48000)


@pytest.mark.parametrize("width", [2, 3, 4])
def test_a_reference_is_trimmed_mixed_and_resampled(tmp_path, width):
    speech = np.concatenate([np.zeros(44100), tone(44100, 4)])
    whole = np.rint(speech * (2 ** (width * 8 - 1) - 1)).astype("<i4")
    raw = np.repeat(whole, 2).view(np.uint8).reshape(-1, 4)[:, :width].tobytes()
    with wave.open(str(tmp_path / "in.wav"), "wb") as clip:
        clip.setnchannels(2)
        clip.setsampwidth(width)
        clip.setframerate(44100)
        clip.writeframes(raw)
    info = prepare_reference(tmp_path / "in.wav", tmp_path / "vc" / "out.wav", rate=16000, seconds=2)
    samples, rate = read_prepared(tmp_path / "vc" / "out.wav")
    assert info == {"sample_rate_hz": 16000, "duration_seconds": 2.0} and rate == 16000 and len(samples) == 32000
    # Only the short lead-in before the first word stays.
    assert np.abs(samples[1600:]).max() == pytest.approx(0.3, abs=0.01)
    assert np.flatnonzero(np.abs(samples) > 0.05)[0] < 1000


def test_a_silent_reference_is_refused(tmp_path):
    with wave.open(str(tmp_path / "in.wav"), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(16000)
        clip.writeframes(bytes(64000))
    with pytest.raises(ValueError, match="clear speech"):
        prepare_reference(tmp_path / "in.wav", tmp_path / "out.wav", rate=16000, seconds=2)


# --- The real worker process, with a fake model ----------------------------------------------------------------------


@pytest.fixture
def world(tmp_path):
    descriptor = VoiceConversionCatalog().load().resolve("tone-color")
    installer = SimpleNamespace(engine=tmp_path / "engine.dll", model=tmp_path / "model.gguf")
    installer.engine.write_bytes(b"x")
    installer.model.write_bytes(b"x")
    installer.engine_library = lambda: installer.engine
    installer.model_path = lambda _descriptor: installer.model
    profile = SimpleNamespace(
        resolve_interpreter=lambda _root: Path(sys.executable), resolved_environment=lambda: {}, startup_timeout_seconds=30,
    )
    provider = LocalWorkerProvider(
        descriptor=descriptor, project_root=Path(__file__).resolve().parents[1], installer=installer,
        log_dir=tmp_path / "logs", profile_catalog=SimpleNamespace(resolve=lambda _name: profile),
        worker_module="tests.support.voice_conversion_worker",
    )
    with wave.open(str(tmp_path / "reference.wav"), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(48000)
        clip.writeframes(encode_s16(tone(48000, 3)))
    return SimpleNamespace(provider=provider, installer=installer, folder=tmp_path)


async def open_session(world, rate=48000):
    output = world.folder / "conditioning.wav"
    await world.provider.prepare_profile(world.folder / "reference.wav", output)
    return await world.provider.open_session(voice=PreparedVoice("anna", output, "x"), sample_rate_hz=rate)


@pytest.mark.asyncio
@pytest.mark.parametrize("rate", [24000, 48000])
async def test_worker_converts_live_speech_and_returns_all_of_it(world, rate):
    await world.provider.load()
    try:
        session = await open_session(world, rate)
        block = session.info.block_samples
        assert block == rate * 160 // 1000 and session.info.algorithmic_latency_ms == 220
        speech = tone(rate, 1.0)
        parts = [await session.convert(encode_s16(speech[i:i + block])) for i in range(0, 6 * block, block)]
        parts.append(await session.flush(encode_s16(speech[6 * block:])))
        result = decode_s16(b"".join(parts))
        assert len(result) == len(speech) + rate * 60 // 1000
        # The fake model halves the level. The sound arrives 60 ms late and none of its end is lost.
        assert np.abs(result[rate // 5:len(speech)]).max() == pytest.approx(0.15, abs=0.01)
        assert np.abs(result[len(speech):len(speech) + rate // 50]).max() > 0.1
        assert (await session.flush()) == b""
        diagnostics = await world.provider.diagnostics()
        assert diagnostics["execution"] == "vulkan" and diagnostics["process_id"]
        await session.close()
    finally:
        await world.provider.unload()
    assert not await world.provider.healthy()
    assert "native library banner" in (world.folder / "logs" / "vc-worker-tone-color.log").read_text()


@pytest.mark.asyncio
async def test_a_native_crash_is_reported_and_the_provider_can_load_again(world):
    await world.provider.load()
    try:
        session = await open_session(world)
        loud = encode_s16(np.full(session.info.block_samples, 1.0, dtype=np.float32))
        with pytest.raises(VoiceConversionError) as caught:
            for _ in range(3):
                await session.convert(loud)
        assert caught.value.code is VoiceConversionErrorCode.PROVIDER_CRASHED
        assert not await world.provider.healthy()
        await world.provider.load()
        assert await world.provider.healthy()
    finally:
        await world.provider.unload()


@pytest.mark.asyncio
async def test_a_cancelled_request_does_not_shift_later_replies(world):
    await world.provider.load()
    try:
        session = await open_session(world)
        size = session.info.block_samples
        waiting = asyncio.create_task(session.convert(encode_s16(tone(48000, 0.16))))
        await asyncio.sleep(0)
        waiting.cancel()
        assert (await world.provider.diagnostics())["execution"] == "vulkan"
        assert len(await session.convert(encode_s16(tone(48000, 0.16)))) == size * 2
    finally:
        await world.provider.unload()


@pytest.mark.asyncio
async def test_a_model_that_cannot_load_leaves_no_process(world):
    world.installer.model.write_bytes(b"")
    with pytest.raises(VoiceConversionError, match="the model file is empty") as caught:
        await world.provider.load()
    assert caught.value.code is VoiceConversionErrorCode.LOAD_FAILED
    assert (await world.provider.diagnostics())["process_id"] is None
    world.installer.model = None
    with pytest.raises(VoiceConversionError, match="needs the Tone Color model"):
        await world.provider.load()


# --- Downloads -------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_downloads_are_kept_only_when_they_match(tmp_path, monkeypatch):
    monkeypatch.delenv("VOXPASSPORT_AUDIOCPP_LIBRARY", raising=False)
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("audio/bin/audiocpp.dll", "library")
    files = {"engine.zip": package.getvalue(), "model.gguf": b"weights"}

    async def serve_file(request):
        return web.Response(body=files[request.match_info["name"]])

    app = web.Application()
    app.router.add_get("/{name}", serve_file)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    address = f"http://127.0.0.1:{runner.addresses[0][1]}"
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    try:
        engine = tmp_path / "engine.json"
        engine.write_text(json.dumps({"version": "1", "platforms": {"test": {
            "url": f"{address}/engine.zip", "size_bytes": len(files["engine.zip"]),
            "sha256": hashlib.sha256(files["engine.zip"]).hexdigest(), "library": "audiocpp.dll",
        }}}), encoding="utf-8")
        installer = VoiceConversionInstaller(tmp_path / "store", engine_manifest=engine, platform="test")
        shipped = VoiceConversionCatalog().load().resolve("tone-color")
        good = replace(shipped, download=DownloadFile(f"{address}/model.gguf", 7, hashlib.sha256(b"weights").hexdigest()))

        for wrong in (replace(good.download, sha256="0" * 64), replace(good.download, size_bytes=3)):
            with pytest.raises(RuntimeError):
                await installer.install(replace(good, download=wrong))
            assert installer.model_path(good) is None and installer.progress("tone-color")["phase"] == "failed"
        assert not list((tmp_path / "store").rglob("*.partial")) and not list((tmp_path / "store").rglob("*.zip"))

        await installer.install(good)
        assert installer.engine_library().read_text() == "library"
        assert installer.model_path(good).read_bytes() == b"weights"
        assert installer.progress("tone-color")["percent"] == 100
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_a_system_without_a_packaged_engine_can_name_its_own(tmp_path, monkeypatch):
    monkeypatch.delenv("VOXPASSPORT_AUDIOCPP_LIBRARY", raising=False)
    installer = VoiceConversionInstaller(tmp_path, platform="other")
    descriptor = VoiceConversionCatalog().load().resolve("meanvc2")
    assert not installer.can_install(descriptor)
    with pytest.raises(VoiceConversionError, match="no packaged voice engine"):
        installer.start(descriptor)
    own = tmp_path / "libaudiocpp.so"
    own.write_bytes(b"x")
    monkeypatch.setenv("VOXPASSPORT_AUDIOCPP_LIBRARY", str(own))
    assert installer.engine_library() == own and installer.can_install(descriptor)
