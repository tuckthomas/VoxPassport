import json

import pytest

from runtime.inference.voice_conversion.contract import VoiceConversionError, VoiceConversionErrorCode
from tests.support.voice_conversion import make_world


async def ignore(_item):
    return None


def open_stream(manager):
    return manager.open_stream(sample_rate_hz=48000, sink=ignore, on_error=lambda _error: None, capacity_ms=480)


@pytest.mark.asyncio
async def test_activation_checks_the_provider_with_the_voice_and_then_saves_it(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    assert world.events == [("load", "meanvc2"), ("prepare", "meanvc2")]
    assert world.sessions[0].closed and world.sessions[0].voice.profile_id == "anna"
    status = await world.manager.status_payload()
    assert status["loaded"] and status["voice_prepared"] and status["error"] is None
    # Choosing a model never turns conversion of other speech on.
    assert status["selection"] == {
        "provider_id": "meanvc2", "profile_id": "anna",
        "translated_outbound": False, "translated_inbound": False, "synthesized": False,
    }
    restored = world.new_manager()
    assert restored.selection == world.manager.selection and not (await restored.status_payload())["loaded"]


@pytest.mark.asyncio
async def test_switching_frees_the_old_model_before_loading_the_new_one(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    world.events.clear()
    await world.manager.activate("seed-vc", "anna")
    assert world.events == [("unload", "meanvc2"), ("load", "seed-vc"), ("prepare", "seed-vc")]


@pytest.mark.asyncio
async def test_choosing_another_voice_keeps_the_model_loaded(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    world.events.clear()
    await world.manager.activate("meanvc2", "ben")
    assert world.events == [("prepare", "meanvc2")] and world.manager.selection.profile_id == "ben"


@pytest.mark.asyncio
async def test_a_failed_switch_returns_to_the_previous_provider(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    world.broken.add("seed-vc")
    saved = world.state_path.read_text(encoding="utf-8")
    with pytest.raises(VoiceConversionError, match="out of memory"):
        await world.manager.activate("seed-vc", "ben")
    assert world.events[-1] == ("load", "meanvc2")
    assert (world.manager.selection.provider_id, world.manager.selection.profile_id) == ("meanvc2", "anna")
    assert world.state_path.read_text(encoding="utf-8") == saved
    status = await world.manager.status_payload()
    assert status["loaded"] and status["error"]["code"] == VoiceConversionErrorCode.LOAD_FAILED.value
    stream = await open_stream(world.manager)
    await stream.close()


@pytest.mark.asyncio
async def test_missing_files_and_voices_are_reported_before_anything_is_unloaded(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    world.events.clear()
    world.missing["seed-vc"] = ["the Seed-VC model"]
    with pytest.raises(VoiceConversionError, match="needs the Seed-VC model"):
        await world.manager.activate("seed-vc", "anna")
    with pytest.raises(VoiceConversionError, match="no reference recording"):
        await world.manager.activate("meanvc2", "nobody")
    with pytest.raises(VoiceConversionError, match="Unknown"):
        await world.manager.activate("nothing", "anna")
    assert not world.events


@pytest.mark.asyncio
async def test_a_failed_save_does_not_commit(tmp_path, monkeypatch):
    world = make_world(tmp_path)

    def full_disk():
        raise OSError("disk full")

    monkeypatch.setattr(world.manager, "_save_state", full_disk)
    with pytest.raises(VoiceConversionError, match="disk full"):
        await world.manager.activate("meanvc2", "anna")
    assert not world.manager.configured and world.events[-1] == ("unload", "meanvc2")


@pytest.mark.asyncio
async def test_changes_wait_for_live_streams(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    stream = await open_stream(world.manager)
    for change in (world.manager.activate("seed-vc", "anna"), world.manager.release()):
        with pytest.raises(VoiceConversionError) as caught:
            await change
        assert caught.value.code is VoiceConversionErrorCode.BUSY
    await stream.close()
    await world.manager.release()
    assert not (await world.manager.status_payload())["loaded"]


@pytest.mark.asyncio
async def test_on_demand_residency_frees_the_model_after_the_last_stream(tmp_path):
    world = make_world(tmp_path, keep_loaded=False)
    await world.manager.activate("meanvc2", "anna")
    assert world.events[-1] == ("unload", "meanvc2")
    first, second = await open_stream(world.manager), await open_stream(world.manager)
    await first.close()
    assert (await world.manager.status_payload())["loaded"]
    await second.close()
    assert not (await world.manager.status_payload())["loaded"]


@pytest.mark.asyncio
async def test_a_stream_uses_the_new_recording_of_a_changed_voice(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    (world.profiles_dir / "anna" / "reference.wav").write_bytes(b"new recording")
    stream = await open_stream(world.manager)
    assert world.sessions[-1].voice.path.read_bytes() == b"derived:new recording"
    await stream.close()


@pytest.mark.asyncio
async def test_a_dead_provider_is_loaded_again_for_the_next_stream(tmp_path):
    world = make_world(tmp_path)
    await world.manager.activate("meanvc2", "anna")
    world.manager._provider.loaded = False
    stream = await open_stream(world.manager)
    assert [event for event in world.events if event[0] == "load"] == [("load", "meanvc2")] * 2
    await stream.close()


@pytest.mark.asyncio
async def test_settings_need_a_chosen_model_and_survive_a_restart(tmp_path):
    world = make_world(tmp_path)
    with pytest.raises(VoiceConversionError) as caught:
        await world.manager.configure(translated_outbound=True)
    assert caught.value.code is VoiceConversionErrorCode.NOT_CONFIGURED
    await world.manager.activate("meanvc2", "anna")
    await world.manager.configure(translated_outbound=True)
    with pytest.raises(ValueError, match="unknown"):
        await world.manager.configure(provider_id=True)
    selection = world.new_manager().selection
    assert (selection.translated_outbound, selection.translated_inbound, selection.synthesized) == (True, False, False)


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"schema_version": 9}', '{"schema_version": 1, "other": 2}'])
def test_unreadable_state_means_nothing_is_chosen(tmp_path, text):
    world = make_world(tmp_path)
    world.state_path.write_text(text, encoding="utf-8")
    assert not world.new_manager().configured


def test_state_file_holds_no_voice_material(tmp_path):
    import asyncio

    world = make_world(tmp_path)
    asyncio.run(world.manager.activate("meanvc2", "anna"))
    assert set(json.loads(world.state_path.read_text(encoding="utf-8"))) == {
        "schema_version", "provider_id", "profile_id", "translated_outbound", "translated_inbound", "synthesized",
    }
