import asyncio
from types import SimpleNamespace

from jaapje.__main__ import _run_monitored_session


def test_local_content_and_recovery_stop_before_final_audio_release():
    events = []
    state = {"content_playing": True, "recovery_running": True}

    class Agent:
        hal = SimpleNamespace(set_model_audio_observer=lambda _: None)
        health = SimpleNamespace(aec_convergence=lambda *_a, **_kw: None)

        async def run_session(self):
            return

        def request_shutdown(self):
            events.append("shutdown_requested")

        async def shutdown(self):
            assert not state["content_playing"]
            assert not state["recovery_running"]
            events.append("audio_released")

    class Convergence:
        emitted_seconds = 0.0

        def observe(self, *_):
            pass

        async def run(self):
            await asyncio.Event().wait()

    async def close_local_services():
        state["content_playing"] = False
        state["recovery_running"] = False
        events.append("local_services_stopped")

    async def scenario():
        await _run_monitored_session(Agent(), Convergence(), before_audio=close_local_services)

    asyncio.run(scenario())
    assert events.index("local_services_stopped") < events.index("audio_released")
