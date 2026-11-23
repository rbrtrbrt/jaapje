import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_content_preferences import SilentHAL

from jaapje.config import ContentConfig
from jaapje.content_host import ContentHost
from jaapje.content_runtime import open_content
from jaapje.memory import MemoryStore, MemoryWorker, SetPreference
from jaapje.provenance import CallContext


def context(host, call_id):
    activation = host.activation or host.begin_activation()
    return CallContext(input_at=datetime(2026, 11, 16, tzinfo=UTC), run_id="run",
                       session_id=activation.id, turn_id="turn", call_id=call_id,
                       activation_id=activation.id, actor="agent")


@asynccontextmanager
async def content(tmp_path, monkeypatch, *, environ=None):
    monkeypatch.setattr(Path, "is_mount", lambda _: True)
    library = tmp_path / "library"
    library.mkdir(exist_ok=True)
    memory = MemoryWorker(MemoryStore(tmp_path / "memory"))
    await memory.initialize()
    host = ContentHost()
    hal = SilentHAL()
    runtime = None
    try:
        for key, value in (("speech_volume", "0.4"), ("book_speed", "1.2")):
            assert (await memory.apply(SetPreference(key=key, value=value), context(host, key))).status == "ok"
        runtime = await open_content(
            ContentConfig(data_dir=tmp_path / "content", storage_mount=tmp_path, music_root=library),
            hal=hal, host=host, memory=memory, api_key="unused",
            environ=({"PASSEND_LEZEN_EMAIL": "reader@example.invalid", "PASSEND_LEZEN_PASSWORD": "test-only"}
                     if environ is None else environ),
        )
        yield runtime, memory, hal, host
    finally:
        if runtime is not None:
            await runtime.close()
        await memory.close()


@pytest.mark.parametrize(("arguments", "key", "expected"), [
    ({"command": "settings", "volume_delta": 0.1}, "speech_volume", 0.5),
    ({"command": "settings", "scope": "book_default", "speed_delta": 0.25}, "book_speed", 1.45),
])
def test_relative_reading_settings_persist_effective_values_and_survive_refresh(tmp_path, monkeypatch, arguments, key, expected):
    async def scenario():
        async with content(tmp_path, monkeypatch) as (runtime, memory, hal, host):
            result = await runtime._provider_handler("pl_control")(arguments, context(host, "adjust"))
            assert result["status"] == "ready", result
            preference = await memory.effective_preference(key)
            assert preference.status == "explicit"
            assert preference.value == pytest.approx(expected)
            await runtime.refresh_preferences()
            if key == "speech_volume":
                assert hal.speech_gain == pytest.approx(expected)
                assert runtime.reading.snapshot()["volume"] == pytest.approx(expected)
            else:
                preview = runtime.provider.preview_settings({"command": "settings", "scope": "book_default", "speed_delta": 0})
                assert preview["settings"]["values"]["speed"] == pytest.approx(expected)
            assert hal.hifi.level == 50
            assert not runtime.music.is_playing()
    asyncio.run(scenario())


def test_protected_shared_level_is_refused_before_any_output_gain_change(tmp_path, monkeypatch):
    async def scenario():
        async with content(tmp_path, monkeypatch) as (runtime, memory, hal, host):
            path = tmp_path / "memory" / "preferences" / "_bediening.md"
            path.write_text(path.read_text().replace("- speech_volume:", "- !!! speech_volume:"))
            hal.gain_changes.clear()
            result = await runtime._provider_handler("pl_control")(
                {"command": "settings", "volume": 0.8}, context(host, "forbidden-level"))
            assert result["status"] != "ready", result
            assert result["reason"] == "preference_protected"
            assert hal.speech_gain == 0.4
            assert all(gain == 0.4 for gain in hal.gain_changes)
            assert (await memory.effective_preference("speech_volume")).value == 0.4
            assert runtime.reading.snapshot()["volume"] == 0.4
    asyncio.run(scenario())


def test_status_to_guarded_control_keeps_current_revision_when_preferences_do_not_change(tmp_path, monkeypatch):
    async def scenario():
        async with content(tmp_path, monkeypatch) as (runtime, _memory, _hal, host):
            status = await runtime._provider_handler("pl_status")({}, context(host, "status"))
            revision = status["revisions"]["playback"]
            result = await runtime._provider_handler("pl_control")(
                {"command": "settings", "scope": "item", "speed": 1.5,
                 "expected_playback_revision": revision}, context(host, "guarded-speed"))
            assert result["status"] == "ready", result
            assert runtime.reading.snapshot()["speed"] == 1.5
    asyncio.run(scenario())


def test_reused_call_id_does_not_deliver_previous_activations_job_to_new_conversation(tmp_path, monkeypatch):
    class Conversation:
        def __init__(self):
            self.delivered = []
            self.first_delivery = asyncio.Event()

        async def deliver_content_completion(self, event, *, activation_id):
            self.delivered.append((activation_id, event["job_id"]))
            self.first_delivery.set()
            return True

        def request_end(self):
            raise AssertionError("inspection completion must not end the conversation")

        def request_shutdown(self):
            raise AssertionError("completion delivery must not fail the process")

    async def scenario():
        async with content(tmp_path, monkeypatch) as (runtime, _memory, _hal, host):
            monkeypatch.setattr(runtime.provider, "call", AsyncMock(side_effect=[
                {"status": "accepted", "job_id": "job-a", "operation_id": "op-a"},
                {"status": "accepted", "job_id": "job-b", "operation_id": "op-b"},
            ]))
            handler = runtime._provider_handler("pl_browse")
            await handler({"action": "show"}, context(host, "reused-id"))
            host.end_activation(host.activation, lost=True)
            second = context(host, "reused-id")
            await handler({"action": "show"}, second)
            for name in ("a", "b"):
                runtime.provider.events.put_nowait({"kind": "pl_job_completed", "job_id": f"job-{name}",
                    "operation_id": f"op-{name}", "origin_function_call_id": "reused-id",
                    "result": {"status": "ready"}})
            agent = Conversation()
            runner = asyncio.create_task(runtime.serve(agent))
            try:
                await asyncio.wait_for(agent.first_delivery.wait(), timeout=1)
                assert agent.delivered == [(second.activation_id, "job-b")]
                assert any(event["job_id"] == "job-a" for event in runtime.snapshot()["background"])
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
    asyncio.run(scenario())


def test_missing_source_credentials_leave_local_status_and_music_inspection_available(tmp_path, monkeypatch):
    async def scenario():
        async with content(tmp_path, monkeypatch, environ={}) as (runtime, _memory, _hal, host):
            result = await runtime._provider_handler("pl_status")({}, context(host, "local-status"))
            assert result["status"] == "ready"
            assert not runtime.music.is_playing()
            music = runtime.snapshot()["music"]
            assert music["state"] == "paused"
            assert music["track_id"] is None
            assert music["level"] == 50
    asyncio.run(scenario())


def test_redelivery_of_relative_setting_does_not_adjust_the_level_twice(tmp_path, monkeypatch):
    async def scenario():
        async with content(tmp_path, monkeypatch) as (runtime, memory, hal, host):
            call = context(host, "one-relative-adjustment")
            handler = runtime._provider_handler("pl_control")
            first = await handler({"command": "settings", "volume_delta": 0.1}, call)
            second = await handler({"command": "settings", "volume_delta": 0.1}, call)
            assert first["status"] == "ready", first
            assert second == first
            assert (await memory.effective_preference("speech_volume")).value == 0.5
            assert hal.speech_gain == 0.5
    asyncio.run(scenario())


def test_invocation_reuse_from_another_tool_is_refused_before_preference_or_output_effects(tmp_path, monkeypatch):
    async def scenario():
        async with content(tmp_path, monkeypatch) as (runtime, memory, hal, host):
            call = context(host, "shared-tool-identity")
            status = await runtime._provider_handler("pl_status")({}, call)
            assert status["status"] == "ready"
            hal.gain_changes.clear()
            result = await runtime._provider_handler("pl_control")(
                {"command": "settings", "volume": 0.8}, call)
            assert result["error"]["code"] == "invalid_arguments"
            assert (await memory.effective_preference("speech_volume")).value == 0.4
            assert hal.speech_gain == 0.4
            assert all(gain == 0.4 for gain in hal.gain_changes)
    asyncio.run(scenario())


def test_revision_change_during_preference_refresh_preserves_the_other_item_setting(tmp_path, monkeypatch):
    async def scenario():
        async with content(tmp_path, monkeypatch) as (runtime, memory, hal, host):
            original_read = memory.effective_preference
            reads = 0

            async def read(key):
                nonlocal reads
                reads += 1
                if reads == 4:
                    # A real independent control lands during the second refresh,
                    # after canonical persistence but before output application.
                    changed = await runtime.provider.call("pl_control", {"command": "settings", "speed": 1.7})
                    assert changed["status"] == "ready"
                return await original_read(key)

            monkeypatch.setattr(memory, "effective_preference", read)
            revision = runtime.provider.reader.revision
            result = await runtime._provider_handler("pl_control")({
                "command": "settings", "scope": "item", "volume": 0.8, "speed": 1.5,
                "expected_playback_revision": revision,
            }, context(host, "stale-item-settings"))
            assert result["status"] == "partial", result
            assert result["reason"] == "playback_changed_after_preference_write"
            assert runtime.reading.snapshot()["speed"] == 1.7
            assert hal.speech_gain == 0.4
            assert (await original_read("speech_volume")).value == 0.8
    asyncio.run(scenario())
