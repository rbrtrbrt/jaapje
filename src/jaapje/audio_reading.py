"""Reading-only adapter over the process-owned AudioHAL local speech route.

Never creates an audio instance. The HAL owns bounded acceptance, synchronous clear
and per-chunk rendered-byte receipts; model/convergence audio remains separate.
"""
from collections.abc import Callable
from typing import Protocol


class ReadingHAL(Protocol):
    @property
    def local_reading_pending_bytes(self) -> int: ...

    @property
    def speech_gain(self) -> float: ...

    def set_speech_gain(self, value: float, /) -> None: ...

    def enqueue_local_reading(self, pcm: bytes, rendered: Callable[[int], None]) -> bool: ...

    def clear_local_reading(self) -> None: ...


class HALReadingOutput:
    """SpeechOutput implemented by the existing process-owned HAL, not a fallback."""

    def __init__(self, hal: ReadingHAL) -> None:
        self._hal = hal

    @property
    def pending_bytes(self) -> int:
        return self._hal.local_reading_pending_bytes

    @property
    def volume(self) -> float:
        return self._hal.speech_gain

    def set_volume(self, volume: float) -> None:
        self._hal.set_speech_gain(volume)

    def enqueue(self, pcm: bytes, rendered: Callable[[int], None]) -> bool:
        return self._hal.enqueue_local_reading(pcm, rendered)

    def clear(self) -> None:
        self._hal.clear_local_reading()
