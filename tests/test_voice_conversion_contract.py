import array
import asyncio
import json

import pytest

from runtime.inference.protocol import ModelCapability, SampleFormat
from runtime.inference.voice_conversion.catalog import (
    DEFAULT_MANIFEST_DIR,
    VoiceConversionCatalog,
    VoiceConversionCatalogError,
    create_provider,
)
from runtime.inference.voice_conversion.contract import VoiceConversionError, VoiceConversionErrorCode
from runtime.inference.voice_conversion.profiles import VoiceConversionProfiles
from runtime.inference.voice_conversion.stream import VoiceConversionStream, mono_s16
from tests.support.voice_conversion import FakeSession, crash, frame, pcm, until, values

BLOCK = 7680


# --- Manifests -------------------------------------------------------------------------------------------------------


def test_shipped_manifests_are_valid_and_hide_internal_settings():
    entries = VoiceConversionCatalog().load().entries()
    assert {entry.provider_id for entry in entries} == {"meanvc2", "tone-color", "seed-vc", "chatterbox"}
    for entry in entries:
        public = entry.to_dict()
        assert public["capability"] == ModelCapability.VOICE_CONVERSION.value
        assert public["license"]["name"] and public["license"]["url"].startswith("https://")
        assert not {"adapter", "adapter_entrypoint", "engine"} & set(public)
        assert entry.engine["model_sample_rate_hz"] == entry.model_sample_rate_hz == entry.voice_sample_rate_hz
        assert len(entry.download.sha256) == 64
        # Nothing has been measured on Romanian yet, so nothing may claim it.
        assert entry.cross_lingual == "unverified"


@pytest.mark.parametrize("change, reason", [
    ({"capability": "TTS"}, "capability"),
    ({"surprise": 1}, "unknown fields"),
    ({"provider_id": "../escape"}, "provider_id"),
    ({"adapter": "no-class"}, "adapter"),
    ({"execution_mode": "somewhere"}, "execution_mode"),
    ({"audio": {}}, "missing or invalid"),
    ({"features": {"devices": ["cpu"], "cross_lingual": "yes"}}, "cross_lingual"),
])
def test_invalid_manifests_are_refused(tmp_path, change, reason):
    manifest = json.loads((DEFAULT_MANIFEST_DIR / "meanvc2.json").read_text(encoding="utf-8"))
    (tmp_path / "x.json").write_text(json.dumps({**manifest, **change}), encoding="utf-8")
    with pytest.raises(VoiceConversionCatalogError, match=reason):
        VoiceConversionCatalog(tmp_path).load()


def test_an_adapter_must_be_a_voice_conversion_provider():
    from dataclasses import replace

    descriptor = VoiceConversionCatalog().load().resolve("meanvc2")
    with pytest.raises(VoiceConversionCatalogError, match="not a voice-conversion provider"):
        create_provider(replace(descriptor, adapter_entrypoint="pathlib:Path"))


# --- Saved voices ----------------------------------------------------------------------------------------------------


@pytest.fixture
def voice(tmp_path):
    folder = tmp_path / "anna"
    folder.mkdir()
    (folder / "reference.wav").write_bytes(b"first recording")
    (folder / "reference.txt").write_text("hello", encoding="utf-8")
    return folder


async def build(reference, output):
    output.write_bytes(b"derived from " + reference.read_bytes())
    return {}


@pytest.mark.asyncio
async def test_derived_voice_is_cached_and_rebuilt_when_the_reference_changes(tmp_path, voice):
    profiles, descriptor = VoiceConversionProfiles(tmp_path), VoiceConversionCatalog().load().resolve("meanvc2")
    builds = []

    async def counted(reference, output):
        builds.append(reference)
        return await build(reference, output)

    first = await profiles.prepare("anna", descriptor, counted)
    assert first.path == voice / "vc" / "meanvc2" / "conditioning.wav"
    await profiles.prepare("anna", descriptor, counted)
    assert len(builds) == 1

    (voice / "reference.wav").write_bytes(b"other recording")
    assert profiles.prepared("anna", descriptor) is None
    second = await profiles.prepare("anna", descriptor, counted)
    assert len(builds) == 2 and second.fingerprint != first.fingerprint
    assert second.path.read_bytes() == b"derived from other recording"
    # The shared sources of the voice stay as they were.
    assert (voice / "reference.wav").read_bytes() == b"other recording"
    assert (voice / "reference.txt").read_text(encoding="utf-8") == "hello"


@pytest.mark.asyncio
async def test_a_new_recipe_and_another_provider_get_their_own_derived_voice(tmp_path, voice):
    from dataclasses import replace

    profiles, catalog = VoiceConversionProfiles(tmp_path), VoiceConversionCatalog().load()
    descriptor = catalog.resolve("meanvc2")
    await profiles.prepare("anna", descriptor, build)
    assert profiles.prepared("anna", replace(descriptor, voice_recipe=descriptor.voice_recipe + 1)) is None
    assert profiles.prepared("anna", catalog.resolve("seed-vc")) is None
    assert profiles.prepared("anna", descriptor) is not None


@pytest.mark.asyncio
async def test_a_failed_build_leaves_no_usable_voice(tmp_path, voice):
    profiles, descriptor = VoiceConversionProfiles(tmp_path), VoiceConversionCatalog().load().resolve("meanvc2")

    async def broken(_reference, output):
        output.write_bytes(b"half")
        raise ValueError("no clear speech")

    with pytest.raises(VoiceConversionError, match="no clear speech") as caught:
        await profiles.prepare("anna", descriptor, broken)
    assert caught.value.code is VoiceConversionErrorCode.PROFILE_FAILED
    assert profiles.prepared("anna", descriptor) is None
    assert not list((voice / "vc").rglob("*.wav"))


@pytest.mark.parametrize("name", ["", ".staging", "../anna", "..", "a/b", "a\\b", "C:anna", "missing"])
def test_a_voice_name_cannot_leave_the_profiles_folder(tmp_path, voice, name):
    with pytest.raises(VoiceConversionError) as caught:
        VoiceConversionProfiles(tmp_path).reference(name)
    assert caught.value.code is VoiceConversionErrorCode.PROFILE_FAILED


# --- Streams ---------------------------------------------------------------------------------------------------------


def make_stream(sessions, **options):
    """A stream whose converted frames and errors can be read from ``heard`` and ``errors``."""

    heard, errors, opened = [], [], []

    async def open_session(_rate):
        opened.append(sessions[len(opened)])
        return opened[-1]

    async def sink(converted):
        heard.append(converted)

    stream = VoiceConversionStream(
        open_session=open_session, sink=sink, on_error=errors.append, sample_rate_hz=48000,
        **{"capacity_ms": 480, **options},
    )
    return stream, heard, errors, opened


def test_frames_become_mono_16_bit_samples():
    stereo = array.array("h", [100, 300, -200, -400]).tobytes()
    assert values(mono_s16(frame(stereo, channels=2))) == [200, -300]
    floats = array.array("f", [0.5, -1.0, 2.0]).tobytes()
    assert values(mono_s16(frame(floats, fmt=SampleFormat.PCM_F32LE))) == [16384, -32767, 32767]
    with pytest.raises(VoiceConversionError):
        mono_s16(frame(b"\0\0\0"))


@pytest.mark.asyncio
async def test_small_frames_are_joined_into_blocks_in_order():
    stream, heard, errors, _ = make_stream([FakeSession(48000)])
    await stream.start()
    for index in range(16):
        stream.push(frame(pcm(index, 960)))
    await until(lambda: len(heard) == 2)
    assert values(heard[0].data) + values(heard[1].data) == [-index for index in range(16) for _ in range(960)]
    assert [item.sequence for item in heard] == [0, 1] and not errors
    status = stream.status_payload()
    assert status["state"] == "running" and status["blocks_converted"] == 2
    assert status["added_latency_ms"] >= 220 and status["realtime_factor"] < 1
    await stream.close()


@pytest.mark.asyncio
async def test_a_slow_model_drops_the_oldest_speech_and_stays_bounded():
    gate = asyncio.Event()
    stream, heard, _, _ = make_stream([FakeSession(48000, gate=gate)])
    await stream.start()
    stream.push(frame(pcm(1, BLOCK)))
    await until(lambda: stream._session.blocks)
    for value in range(2, 12):
        stream.push(frame(pcm(value, BLOCK)))
    status = stream.status_payload()
    assert (status["queued_blocks"], status["dropped_blocks"], status["state"]) == (3, 7, "behind")
    gate.set()
    await until(lambda: len(heard) == 4)
    assert [values(item.data)[0] for item in heard] == [-1, -9, -10, -11]
    await stream.close()


@pytest.mark.asyncio
async def test_an_interruption_drops_queued_sound_and_the_block_in_progress():
    gate = asyncio.Event()
    session = FakeSession(48000, gate=gate)
    stream, heard, _, _ = make_stream([session])
    await stream.start()
    for value in (1, 2):
        stream.push(frame(pcm(value, BLOCK)))
    stream.push(frame(pcm(3, 100)))
    await until(lambda: session.blocks)
    stream.interrupt()
    stream.push(frame(pcm(9, BLOCK)))
    gate.set()
    await until(lambda: heard)
    assert [values(item.data)[0] for item in heard] == [-9] and session.resets == 1
    assert set(values(session.blocks[-1])) == {9}
    await stream.close()


@pytest.mark.asyncio
async def test_a_pause_flushes_the_end_of_the_sentence_once():
    session = FakeSession(48000)
    stream, heard, _, _ = make_stream([session], idle_flush_ms=20)
    await stream.start()
    stream.push(frame(pcm(5, BLOCK + 100)))
    await until(lambda: len(heard) == 2)
    await asyncio.sleep(0.06)
    assert session.flushed == [pcm(5, 100)]
    assert values(heard[1].data) == [-5] * 100
    await stream.close()


@pytest.mark.asyncio
async def test_a_crash_before_any_sound_is_retried_once_with_the_same_speech():
    stream, heard, errors, opened = make_stream([FakeSession(48000, failures=[crash()]), FakeSession(48000)])
    await stream.start()
    stream.push(frame(pcm(4, BLOCK)))
    await until(lambda: heard)
    assert values(heard[0].data)[0] == -4 and len(opened) == 2 and opened[0].closed and not errors
    await stream.close()


@pytest.mark.asyncio
async def test_a_second_crash_before_any_sound_is_reported():
    stream, heard, errors, opened = make_stream([FakeSession(48000, failures=[crash()]) for _ in range(3)])
    await stream.start()
    stream.push(frame(pcm(4, BLOCK)))
    await until(lambda: errors)
    assert len(opened) == 2 and not heard and stream.status_payload()["state"] == "failed"
    await stream.close()


@pytest.mark.asyncio
async def test_a_crash_after_sound_is_reported_and_nothing_is_replayed():
    stream, heard, errors, opened = make_stream([FakeSession(48000, failures=[None, crash()]), FakeSession(48000)])
    await stream.start()
    stream.push(frame(pcm(1, BLOCK * 3)))
    await until(lambda: errors)
    stream.push(frame(pcm(7, BLOCK)))
    await asyncio.sleep(0.02)
    assert len(heard) == 1 and len(opened) == 1
    assert errors[0].code is VoiceConversionErrorCode.PROVIDER_CRASHED
    await stream.close()


@pytest.mark.asyncio
async def test_another_sample_rate_is_refused():
    stream, *_ = make_stream([FakeSession(48000)])
    await stream.start()
    with pytest.raises(VoiceConversionError) as caught:
        stream.push(frame(pcm(1, 10), rate=16000))
    assert caught.value.code is VoiceConversionErrorCode.INCOMPATIBLE_AUDIO
    await stream.close()
