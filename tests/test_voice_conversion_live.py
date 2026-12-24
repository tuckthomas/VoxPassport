import asyncio
import importlib
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from runtime.inference.live_translation_controller import (
    LiveTranslationController,
    LiveTranslationControllerError,
    LiveTranslationStartConfig,
)
from runtime.inference.protocol import LanguageCode, SampleFormat, TtsAudioChunk
from runtime.inference.server.client_http import register_client_contract_routes
from runtime.inference.server.voice_conversion_http import VoiceConversionServices
from runtime.inference.translation_provider_catalog import TranslationStrategyKind
from runtime.inference.translation_session import (
    SpeechTranslationEvent,
    SpeechTranslationEventType,
    SpeechTranslationSessionState,
    TranslatedAudioChunk,
)
from runtime.inference.voice_conversion import render
from runtime.inference.voice_conversion.contract import VoiceConversionError, VoiceConversionErrorCode
from runtime.inference.voice_conversion.live_controller import LiveVoiceConversionController
from runtime.inference.voice_conversion.synthesized import SynthesizedSpeechConverter
from tests.support.voice_conversion import crash, frame, make_world, pcm, until, values


class Capture:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.closed = False

    async def frames(self):
        while (item := await self.queue.get()) is not None:
            yield item

    async def close(self):
        self.closed = True
        self.queue.put_nowait(None)


class Bridge:
    """Records which device is opened, and what is played to it."""

    def __init__(self):
        self.microphones, self.loopbacks, self.captures, self.played, self.renders = [], [], [], [], []

    async def open_microphone_capture(self, config):
        self.microphones.append(config)
        self.captures.append(Capture())
        return self.captures[-1]

    async def open_loopback_capture(self, config):
        self.loopbacks.append(config)
        self.captures.append(Capture())
        return self.captures[-1]


@pytest.fixture
def bridge(monkeypatch):
    bridge = Bridge()

    class Render:
        def __init__(self, config):
            self.config, self.closed = config, False

        async def write_frame(self, item):
            assert not self.closed and item.sample_rate_hz == self.config.sample_rate_hz
            bridge.played.append((self.config.endpoint_id, item))

        async def close(self):
            self.closed = True

    async def open_render(_bridge, config):
        bridge.renders.append(Render(config))
        return bridge.renders[-1]

    monkeypatch.setattr(render.NativeAudioRender, "open", open_render)
    return bridge


def routing(**changes):
    payload = {
        "microphone_endpoint_id": "mic", "loopback_endpoint_id": "call", "monitor_render_endpoint_id": "headphones",
        "virtual_microphone_render_endpoint_id": "cable-in", "virtual_microphone_capture_endpoint_id": "cable-out",
        "virtual_microphone_ready": True,
        "selection_status": {"microphone": True, "loopback": True, "monitor": True},
        **changes,
    }

    async def read():
        return payload

    return SimpleNamespace(payload=read)


async def live(world, bridge, *, activate=True, store=None, **options):
    if activate:
        await world.manager.activate("meanvc2", "anna")
        world.sessions.clear()
    return LiveVoiceConversionController(
        manager=world.manager, audio_bridge=bridge, routing_store=store or routing(), **options
    )


# --- Standalone conversion -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_microphone_is_converted_to_the_virtual_microphone(tmp_path, bridge):
    world, order = make_world(tmp_path), []

    async def before():
        order.append("speech models freed")

    async def after():
        order.append("speech models back")

    subject = await live(world, bridge, before_start=before, after_stop=after)
    status = await subject.start()
    assert status["active"] and status["output_bus"] == "BUS_VIRTUAL_MIC" and order == ["speech models freed"]
    assert [item.endpoint_id for item in bridge.microphones] == ["mic"] and not bridge.loopbacks
    for _ in range(8):
        bridge.captures[0].queue.put_nowait(frame(pcm(5, 960)))
    await until(lambda: bridge.played)
    endpoint, item = bridge.played[0]
    assert endpoint == "cable-in" and values(item.data) == [-5] * 7680
    assert subject.status_payload()["estimated_latency_ms"] >= 240
    status = await subject.stop()
    assert not status["active"] and status["state"] == "stopped" and status["error"] is None
    assert bridge.captures[0].closed and bridge.renders[0].closed and world.sessions[0].closed
    assert order == ["speech models freed", "speech models back"]
    await world.manager.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("output, changes, reason", [
    ("virtual_microphone", {"microphone_endpoint_id": "cable-out"}, "loop"),
    ("monitor", {"microphone_endpoint_id": "cable-out"}, "loop"),
    ("monitor", {"monitor_render_endpoint_id": "cable-in"}, "virtual microphone"),
    ("virtual_microphone", {"virtual_microphone_ready": False}, "confirm the virtual microphone"),
    ("virtual_microphone", {"selection_status": {}}, "Choose your microphone"),
    ("monitor", {"selection_status": {"microphone": True}}, "headphones"),
])
async def test_routes_that_would_feed_back_or_are_not_set_up_are_refused(tmp_path, bridge, output, changes, reason):
    world = make_world(tmp_path)
    subject = await live(world, bridge, store=routing(**changes))
    with pytest.raises(VoiceConversionError, match=reason) as caught:
        await subject.start(output)
    assert caught.value.code is VoiceConversionErrorCode.DEVICE_FAILED
    assert not bridge.captures and not bridge.renders and not world.sessions


@pytest.mark.asyncio
async def test_a_crash_silences_the_output_and_never_sends_the_real_voice(tmp_path, bridge):
    world, stopped = make_world(tmp_path), []

    async def after():
        stopped.append(True)

    subject = await live(world, bridge, after_stop=after)
    world.failures.extend([None, crash()])
    await subject.start()
    for value in (1, 2, 3):
        bridge.captures[0].queue.put_nowait(frame(pcm(value, 7680)))
    await until(lambda: stopped)
    status = subject.status_payload()
    assert status["state"] == "failed" and status["error"]["code"] == "voice_conversion_provider_crashed"
    assert [values(item.data)[0] for _, item in bridge.played] == [-1]
    assert bridge.captures[0].closed and world.sessions[-1].closed
    # The user can start again without restarting the runtime.
    world.failures.clear()
    assert (await subject.start())["error"] is None
    await subject.stop()


@pytest.mark.asyncio
async def test_own_voice_is_sent_only_after_the_user_asks(tmp_path, bridge):
    subject = await live(make_world(tmp_path), bridge)
    with pytest.raises(VoiceConversionError, match="isn't running"):
        subject.set_bypass(True)
    await subject.start("monitor")
    subject.set_bypass(True)
    bridge.captures[0].queue.put_nowait(frame(pcm(7, 960)))
    await until(lambda: bridge.played)
    assert bridge.played[0][0] == "headphones" and values(bridge.played[0][1].data) == [7] * 960
    subject.set_bypass(False)
    bridge.captures[0].queue.put_nowait(frame(pcm(8, 7680)))
    await until(lambda: len(bridge.played) == 2)
    assert values(bridge.played[1][1].data)[0] == -8
    await subject.stop()
    assert (await subject.start())["bypass"] is False
    await subject.stop()


@pytest.mark.asyncio
async def test_live_modes_exclude_each_other_and_need_a_model(tmp_path, bridge):
    world = make_world(tmp_path)
    subject = await live(world, bridge, activate=False, conflict=lambda: "Stop live translation first.")
    with pytest.raises(VoiceConversionError, match="Stop live translation") as caught:
        await subject.start()
    assert caught.value.code is VoiceConversionErrorCode.BUSY
    subject = await live(world, bridge, activate=False)
    with pytest.raises(VoiceConversionError, match="Choose a voice conversion model"):
        await subject.start()
    assert subject.status_payload()["state"] == "failed" and not bridge.captures
    await world.manager.activate("meanvc2", "anna")
    await subject.start()
    with pytest.raises(VoiceConversionError, match="already running"):
        await subject.start()
    await subject.stop()


@pytest.mark.asyncio
async def test_a_lost_microphone_is_reported(tmp_path, bridge):
    subject = await live(make_world(tmp_path), bridge)
    await subject.start()
    bridge.captures[0].queue.put_nowait(None)
    await until(lambda: subject.status_payload()["state"] == "failed" and subject._stream is None)
    assert subject.status_payload()["error"]["code"] == "voice_conversion_device_failed"


# --- Direct speech translation ---------------------------------------------------------------------------------------


class Session:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.sequence = 0

    async def push_audio(self, _frame):
        return None

    async def events(self):
        while (item := await self.queue.get()) is not None:
            yield item

    def send(self, kind, **fields):
        self.sequence += 1
        self.queue.put_nowait(SpeechTranslationEvent(event_type=kind, sequence=self.sequence, **fields))

    def speak(self, value, samples, rate=24000):
        self.send(SpeechTranslationEventType.TRANSLATED_AUDIO, audio=TranslatedAudioChunk(
            sequence=self.sequence, data=pcm(value, samples), sample_rate_hz=rate, channels=1, sample_format=SampleFormat.PCM_S16LE,
        ))

    async def close(self):
        self.queue.put_nowait(None)


async def translate(world, bridge, *, mode="outbound", settings=None, **options):
    await world.manager.activate("meanvc2", "anna")
    if settings:
        await world.manager.configure(**settings)
    world.sessions.clear()
    sessions = []

    async def open_direct_session(_config):
        sessions.append(Session())
        return sessions[-1]

    controller = LiveTranslationController(
        strategy_manager=SimpleNamespace(
            state=SimpleNamespace(kind=TranslationStrategyKind.DIRECT_SPEECH_TRANSLATION, strategy_id="fake"),
            open_direct_session=open_direct_session,
        ),
        audio_bridge=bridge, routing_store=routing(), voice_conversion=world.manager, **options,
    )
    await controller.start(LiveTranslationStartConfig(LanguageCode.EN, LanguageCode.RO, mode))
    return controller, sessions


@pytest.mark.asyncio
async def test_translated_audio_is_untouched_until_conversion_is_turned_on(tmp_path, bridge):
    world = make_world(tmp_path)
    controller, (session,) = await translate(world, bridge)
    session.speak(6, 100)
    await until(lambda: bridge.played)
    assert values(bridge.played[0][1].data) == [6] * 100 and not world.sessions
    assert controller.status_payload()["voice_conversion"] == {"outbound": None}
    await controller.stop()


@pytest.mark.asyncio
async def test_translated_audio_can_be_converted_without_changing_captions(tmp_path, bridge):
    world = make_world(tmp_path)
    controller, (session,) = await translate(world, bridge, settings={"translated_outbound": True})
    session.send(SpeechTranslationEventType.SOURCE_FINAL, text="hello")
    session.send(SpeechTranslationEventType.TRANSLATION_FINAL, text="salut")
    session.speak(6, 3840 + 500)
    await until(lambda: len(bridge.played) == 2)
    assert [(endpoint, set(values(item.data)), len(item.data) // 2) for endpoint, item in bridge.played] == [
        ("cable-in", {-6}, 3840), ("cable-in", {-6}, 500),
    ]
    status = controller.status_payload()
    assert (status["source_caption"], status["translated_caption"]) == ("hello", "salut")
    assert status["voice_conversion"]["outbound"]["added_latency_ms"] >= 220
    await controller.stop()
    assert world.sessions[-1].closed


@pytest.mark.asyncio
async def test_each_direction_is_chosen_separately(tmp_path, bridge):
    world = make_world(tmp_path)
    controller, sessions = await translate(world, bridge, mode="full_duplex", settings={"translated_inbound": True})
    for session in sessions:
        session.speak(3, 3840)
    await until(lambda: len(bridge.played) == 2)
    assert {endpoint: values(item.data)[0] for endpoint, item in bridge.played} == {"cable-in": 3, "headphones": -3}
    await controller.stop()


@pytest.mark.asyncio
async def test_an_interruption_drops_converted_speech_that_was_not_played(tmp_path, bridge):
    world = make_world(tmp_path)
    controller, (session,) = await translate(world, bridge, settings={"translated_outbound": True})
    gate = world.sessions[-1].gate = asyncio.Event()
    session.speak(1, 3840 * 5)
    await until(lambda: world.sessions[-1].blocks)
    session.send(SpeechTranslationEventType.STATE, state=SpeechTranslationSessionState.LISTENING,
                 metadata={"flush_playback": True})
    session.speak(2, 3840)
    await until(lambda: controller._legs["outbound"].conversion.interruptions and session.queue.empty())
    gate.set()
    await until(lambda: bridge.played)
    assert [values(item.data)[0] for _, item in bridge.played] == [-2]
    await controller.stop()


@pytest.mark.asyncio
async def test_captions_go_on_when_conversion_fails_and_the_voice_does_not_change(tmp_path, bridge):
    world = make_world(tmp_path)
    controller, (session,) = await translate(world, bridge, settings={"translated_outbound": True})
    world.failures.extend([None, crash()])
    session.speak(1, 3840 * 3)
    await until(lambda: controller.status_payload()["error"])
    session.speak(1, 3840)
    session.send(SpeechTranslationEventType.TRANSLATION_FINAL, text="mai departe")
    await until(lambda: controller.status_payload()["translated_caption"] == "mai departe")
    status = controller.status_payload()
    assert status["error"] == "voice_conversion_provider_crashed" and status["state"] != "failed"
    assert [values(item.data)[0] for _, item in bridge.played] == [-1]
    await controller.stop()


@pytest.mark.asyncio
async def test_another_output_rate_opens_the_conversion_again(tmp_path, bridge):
    world = make_world(tmp_path)
    controller, (session,) = await translate(world, bridge, settings={"translated_outbound": True})
    session.speak(1, 2560, rate=16000)
    await until(lambda: bridge.played)
    assert bridge.played[0][1].sample_rate_hz == 16000 and world.sessions[-1].info.input_sample_rate_hz == 16000
    await controller.stop()
    await world.manager.release()


@pytest.mark.asyncio
async def test_live_translation_waits_for_live_voice_conversion(tmp_path, bridge):
    with pytest.raises(LiveTranslationControllerError, match="Stop live voice"):
        await translate(make_world(tmp_path), bridge, conflict=lambda: "Stop live voice conversion first.")
    assert not bridge.captures


# --- Text to speech --------------------------------------------------------------------------------------------------


async def spoken(*sizes, value=4, fail=False):
    for index, size in enumerate(sizes):
        yield TtsAudioChunk("u", "s", index, 24000, SampleFormat.PCM_S16LE, pcm(value, size))
    if fail:
        raise RuntimeError("speech stopped")


@pytest.mark.asyncio
async def test_synthesized_speech_is_converted_only_when_chosen(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    world.sessions.clear()
    convert = SynthesizedSpeechConverter(world.manager).convert
    plain = [chunk async for chunk in convert(spoken(1000, 3000))]
    assert [len(chunk.data) // 2 for chunk in plain] == [1000, 3000] and not world.sessions

    await world.manager.configure(synthesized=True)
    for _ in range(2):
        converted = [chunk async for chunk in convert(spoken(1000, 3000))]
        assert [(len(chunk.data) // 2, chunk.is_final_chunk) for chunk in converted] == [(3840, False), (160, True)]
        assert values(converted[0].data)[0] == -4
    # The model stays open between sentences, and gives way when the user changes it.
    assert len(world.sessions) == 1 and not world.sessions[0].closed
    await world.manager.activate("seed-vc", "anna")
    assert world.sessions[0].closed


@pytest.mark.asyncio
async def test_a_sentence_that_stops_early_does_not_reach_the_next_one(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    await world.manager.configure(synthesized=True)
    world.sessions.clear()
    convert = SynthesizedSpeechConverter(world.manager).convert
    with pytest.raises(RuntimeError, match="speech stopped"):
        [chunk async for chunk in convert(spoken(4000, fail=True))]
    assert world.sessions[0].closed
    assert [chunk async for chunk in convert(spoken(4000))] and len(world.sessions) == 2


@pytest.mark.parametrize("direction", ["outbound", "inbound"])
@pytest.mark.parametrize("cloned", [False, True])
def test_cloned_speech_never_gets_a_conversion_stage(direction, cloned):
    """Runs the real pipeline step with a converter present, as the integrated runtime always has one."""

    module = importlib.import_module(f"runtime.inference.pipeline.{direction}_pipeline")
    pipeline = object.__new__(getattr(module, f"{direction.capitalize()}TranslationPipeline"))
    played, used = [], []

    async def convert(chunks):
        used.append(True)
        async for chunk in chunks:
            yield chunk

    async def translated(*_args, **_kwargs):
        return SimpleNamespace(translated_text="salut")

    async def enqueue(chunk):
        played.append(chunk)

    vars(pipeline).update(
        translation_adapter=SimpleNamespace(translate=translated), source_language=LanguageCode.EN,
        target_language=LanguageCode.RO, _current_utterance_metrics=None, caption_callback=None, synthesize_audio=True,
        phrase_committer=SimpleNamespace(add_translation_to_context=lambda *_: None),
        voice_spec=SimpleNamespace(is_cloned=cloned, language=None), speech_converter=convert, _speaker_by_utterance={},
        tts_adapter=SimpleNamespace(synthesize_stream=lambda **_: spoken(10)),
        playback_engine=SimpleNamespace(enqueue_chunk=enqueue),
    )
    asyncio.run(pipeline._translate_and_synthesize(SimpleNamespace(text="hello", context=[], utterance_id="u")))
    assert len(played) == 1 and bool(used) is not cloned


# --- Client routes ---------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_routes_control_conversion_and_report_problems(tmp_path, bridge):
    world = make_world(tmp_path)
    controller = await live(world, bridge, activate=False)
    started = []

    def start_install(descriptor):
        started.append(descriptor.provider_id)

    installer = SimpleNamespace(
        engine_library=lambda: None, model_path=lambda _descriptor: None, can_install=lambda _descriptor: True,
        progress=lambda _provider: None, start=start_install,
    )

    async def update(_data):
        raise AssertionError("routing must not change while conversion runs")

    store = routing()
    store.update = update
    app = web.Application()
    register_client_contract_routes(
        app, capabilities_provider=[], audio_routing_store=store,
        voice_conversion=VoiceConversionServices(world.manager, controller, installer),
    )
    async with TestClient(TestServer(app)) as client:
        async def post(path, data=None, expected=200):
            response = await client.post(f"/api/voice-conversion{path}", json=data)
            assert response.status == expected, await response.text()
            return await response.json()

        body = await (await client.get("/api/voice-conversion")).json()
        assert not body["configured"] and body["live"]["state"] == "stopped" and len(body["providers"]) == 4
        assert body["providers"][0]["installable"] and not body["providers"][0]["installed"]

        assert (await post("/settings", {"synthesized": True}, 400))["code"] == "voice_conversion_not_configured"
        body = await post("/activate", {"provider_id": "meanvc2", "profile_id": "anna"})
        assert body["loaded"] and body["selection"]["profile_id"] == "anna"
        await post("/activate", {"provider_id": "meanvc2", "profile_id": "../anna"}, 400)
        assert (await post("/settings", {"translated_outbound": True}))["selection"]["translated_outbound"]
        await post("/settings", {"translated_outbound": "yes"}, 400)
        await post("/settings", {"provider_id": True}, 400)

        assert (await post("/live/start", {"output": "monitor"}))["live"]["active"]
        assert (await post("/live/bypass", {"enabled": True}))["live"]["bypass"]
        assert (await post("/live/start", {}, 409))["code"] == "voice_conversion_busy"
        await post("/activate", {"provider_id": "seed-vc", "profile_id": "anna"}, 409)
        assert (await client.put("/api/audio/routing", json={"microphone_endpoint_id": "x"})).status == 409
        assert not (await post("/live/stop"))["live"]["active"]
        assert not (await post("/release"))["loaded"]

        await post("/providers/seed-vc/install")
        assert started == ["seed-vc"]
        await post("/providers/unknown/install", expected=400)
        await post("/live/start", {"output": "speakers"}, 400)
