import asyncio
from datetime import UTC, datetime
from pathlib import Path

from jaapje.config import ContentConfig
from jaapje.content_host import ContentHost
from jaapje.content_runtime import open_content
from jaapje.memory import MemoryStore, MemoryWorker, SetPreference
from jaapje.provenance import CallContext


class SilentHiFi:
    def __init__(self):
        self.level = 50

    def set_level(self, level):
        self.level = level

    def stop(self):
        pass

    def start(self, *_args, **_kwargs):
        raise AssertionError("preference initialization must not start output")


class SilentHAL:
    baseline_speech_gain = 0.7

    def __init__(self):
        self.speech_gain = self.baseline_speech_gain
        self.hifi = SilentHiFi()
        self.gain_changes = []

    def set_speech_gain(self, value):
        self.speech_gain = value
        self.gain_changes.append(value)

    def create_hifi_output(self, _device):
        return self.hifi

    @property
    def local_reading_pending_bytes(self):
        return 0

    def clear_local_reading(self):
        pass

    def enqueue_local_reading(self, *_args):
        raise AssertionError("initialization must not enqueue speech")


def test_explicit_shared_level_reaches_real_reading_consumer_once_without_changing_music(tmp_path, monkeypatch):
    # Simulate the required mount in a hermetic directory; no actual device is opened.
    monkeypatch.setattr(Path, "is_mount", lambda _: True)
    library = tmp_path / "library"
    library.mkdir()

    async def scenario():
        memory = MemoryWorker(MemoryStore(tmp_path / "memory"))
        await memory.initialize()
        context = CallContext(input_at=datetime(2026, 11, 16, tzinfo=UTC), run_id="run",
                              session_id="session", turn_id="turn", call_id="set-level", actor="agent")
        stored = await memory.apply(SetPreference(key="speech_volume", value="40%"), context)
        assert stored.status == "ok"
        hal = SilentHAL()
        runtime = None
        try:
            runtime = await open_content(
                ContentConfig(data_dir=tmp_path / "content", storage_mount=tmp_path, music_root=library),
                hal=hal, host=ContentHost(), memory=memory, api_key="unused",
                environ={"PASSEND_LEZEN_EMAIL": "reader@example.invalid", "PASSEND_LEZEN_PASSWORD": "test-only"},
            )
            assert hal.speech_gain == 0.4
            assert runtime.reading.snapshot()["volume"] == 0.4
            assert hal.hifi.level == 50
            assert not runtime.music.is_playing()
        finally:
            if runtime is not None:
                await runtime.close()
            await memory.close()

    asyncio.run(scenario())
