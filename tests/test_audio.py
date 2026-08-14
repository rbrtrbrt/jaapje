from typing import cast

import pyaudio

from jaapje.audio import _close_stream


class FakeStream:
    def __init__(self, *, raise_on_stop: bool = False) -> None:
        self.raise_on_stop = raise_on_stop
        self.stop_calls = 0
        self.close_calls = 0

    def stop_stream(self) -> None:
        self.stop_calls += 1
        if self.raise_on_stop:
            raise AssertionError("simulated PortAudio stop_stream failure")

    def close(self) -> None:
        self.close_calls += 1


class TestCloseStream:
    def test_stops_and_closes_a_healthy_stream(self) -> None:
        stream = FakeStream()

        _close_stream(cast(pyaudio.Stream, stream))

        assert stream.stop_calls == 1
        assert stream.close_calls == 1

    def test_swallows_an_exception_from_an_already_stopped_stream(self) -> None:
        # Reproduces a live finding: PortAudio can stop a callback-mode
        # stream on its own without updating PyAudio's _is_running flag, so
        # a later stop_stream() reaches the C layer and raises. Shutdown
        # only needs the stream released, not a clean stop.
        stream = FakeStream(raise_on_stop=True)

        _close_stream(cast(pyaudio.Stream, stream))  # must not raise

        assert stream.stop_calls == 1
