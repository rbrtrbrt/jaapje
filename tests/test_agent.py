from jaapje.agent import JaapjeAgent
from jaapje.audio import AudioHAL
from jaapje.tools import create_registry


class CountingHal(AudioHAL):
    def __init__(self) -> None:
        super().__init__()
        self.stop_input_calls = 0
        self.flush_calls = 0
        self.shutdown_calls = 0

    def stop_input_stream(self) -> None:
        self.stop_input_calls += 1

    def flush_audio(self, timeout: float = 2.0) -> None:
        self.flush_calls += 1

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class TestAgentShutdown:
    def test_shutdown_is_idempotent(self) -> None:
        # Reproduces a live finding: __main__.py calls agent.shutdown() both
        # from the SIGINT handler and unconditionally from its finally
        # block. Without a guard, the second call repeats hal.shutdown()
        # against streams the first call may have only partially cleaned
        # up (PortAudio raised mid-teardown), producing an uncaught
        # exception in the SIGINT callback.
        hal = CountingHal()
        agent = JaapjeAgent(hal=hal, registry=create_registry(), api_key="test")

        agent.shutdown()
        agent.shutdown()

        assert hal.stop_input_calls == 1
        assert hal.flush_calls == 1
        assert hal.shutdown_calls == 1
