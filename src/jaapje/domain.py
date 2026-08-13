"""Validated provider-independent audio values and operation results."""

from __future__ import annotations

from dataclasses import dataclass


def _nonnegative_integer(value: int, name: str) -> int:
    if (
        not isinstance(value, int)  # pyright: ignore[reportUnnecessaryIsInstance]
        or isinstance(value, bool)
        or value < 0
    ):
        raise ValueError(f"{name} must be a nonnegative integer")
    return value


@dataclass(frozen=True)
class PCMFormat:
    """The complete interpretation needed for interleaved little-endian PCM."""

    sample_rate: int
    channels: int
    sample_width: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.sample_rate, int)  # pyright: ignore[reportUnnecessaryIsInstance]
            or isinstance(self.sample_rate, bool)
            or not 1 <= self.sample_rate <= 384_000
        ):
            raise ValueError("sample rate must be between 1 and 384000 Hz")
        if (
            not isinstance(self.channels, int)  # pyright: ignore[reportUnnecessaryIsInstance]
            or isinstance(self.channels, bool)
            or not 1 <= self.channels <= 64
        ):
            raise ValueError("channel count must be between 1 and 64")
        if (
            not isinstance(self.sample_width, int)  # pyright: ignore[reportUnnecessaryIsInstance]
            or isinstance(self.sample_width, bool)
            or self.sample_width not in (2, 4)
        ):
            raise ValueError("sample width must be 2 or 4 bytes")

    @property
    def frame_bytes(self) -> int:
        return self.channels * self.sample_width

    def validate_byte_count(self, byte_count: int, name: str = "PCM data") -> int:
        _nonnegative_integer(byte_count, f"{name} byte count")
        if byte_count % self.frame_bytes:
            raise ValueError(f"{name} must contain complete PCM frames")
        return byte_count

    def validate_pcm(self, data: bytes) -> bytes:
        if not isinstance(data, bytes):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("PCM data must be bytes")
        self.validate_byte_count(len(data))
        return data

    def frame_count(self, data: bytes) -> int:
        self.validate_pcm(data)
        return len(data) // self.frame_bytes

    def duration_seconds_for_bytes(self, byte_count: int) -> float:
        self.validate_byte_count(byte_count)
        return byte_count / (self.sample_rate * self.frame_bytes)

    def duration_seconds(self, data: bytes) -> float:
        self.validate_pcm(data)
        return self.duration_seconds_for_bytes(len(data))


@dataclass(frozen=True)
class AudioChunk:
    """Captured PCM plus its format and callback-time ordering metadata."""

    data: bytes
    format: PCMFormat
    captured_at_ns: int
    sequence: int
    dropped_before: int = 0

    def __post_init__(self) -> None:
        self.format.validate_pcm(self.data)
        _nonnegative_integer(self.captured_at_ns, "capture timestamp")
        _nonnegative_integer(self.sequence, "capture sequence")
        _nonnegative_integer(self.dropped_before, "dropped-before position")

    @property
    def frame_count(self) -> int:
        return self.format.frame_count(self.data)


@dataclass(frozen=True)
class PlaybackRender:
    """One physical playback render and its health-relevant outcome."""

    data: bytes
    format: PCMFormat
    emitted_model_bytes: int
    underrun_started: bool
    queued_bytes: int

    def __post_init__(self) -> None:
        self.format.validate_pcm(self.data)
        self.format.validate_byte_count(
            self.emitted_model_bytes, "emitted model audio"
        )
        self.format.validate_byte_count(self.queued_bytes, "queued audio")
        if self.emitted_model_bytes > len(self.data):
            raise ValueError("emitted model audio cannot exceed rendered audio")
        if not isinstance(self.underrun_started, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("underrun transition must be a boolean")

    @property
    def emitted_model_audio(self) -> bool:
        return self.emitted_model_bytes > 0

    @property
    def queued_frames(self) -> int:
        return self.queued_bytes // self.format.frame_bytes

    @property
    def queued_duration_seconds(self) -> float:
        return self.format.duration_seconds_for_bytes(self.queued_bytes)


@dataclass(frozen=True)
class PlaybackAppendResult:
    """Bounded playback insertion result for overflow health accounting."""

    format: PCMFormat
    accepted_bytes: int
    discarded_bytes: int
    queued_bytes: int
    underrun_confirmed: bool = False

    def __post_init__(self) -> None:
        self.format.validate_byte_count(self.accepted_bytes, "accepted audio")
        self.format.validate_byte_count(self.discarded_bytes, "discarded audio")
        self.format.validate_byte_count(self.queued_bytes, "queued audio")
        if not isinstance(self.underrun_confirmed, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("underrun confirmation must be a boolean")

    @property
    def discarded_duration_seconds(self) -> float:
        return self.format.duration_seconds_for_bytes(self.discarded_bytes)


@dataclass(frozen=True)
class PlaybackInterruptionResult:
    """The model audio removed atomically by an interruption."""

    format: PCMFormat
    discarded_bytes: int

    def __post_init__(self) -> None:
        self.format.validate_byte_count(self.discarded_bytes, "discarded audio")

    @property
    def discarded_duration_seconds(self) -> float:
        return self.format.duration_seconds_for_bytes(self.discarded_bytes)


@dataclass(frozen=True)
class PlaybackFailureResult:
    """Playback discarded by a failed turn, including deferred health outcome."""

    format: PCMFormat
    discarded_bytes: int
    underrun_confirmed: bool

    def __post_init__(self) -> None:
        self.format.validate_byte_count(self.discarded_bytes, "discarded audio")
        if not isinstance(self.underrun_confirmed, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("underrun confirmation must be a boolean")


@dataclass(frozen=True)
class PlaybackSnapshot:
    """Immutable playback state without exposing circular-store indices."""

    format: PCMFormat
    capacity_bytes: int
    prebuffer_bytes: int
    queued_bytes: int
    discarded_bytes: int
    producer_turn_open: bool
    prebuffering: bool
    physical_playback_started: bool
    starvation_pending: bool = False

    def __post_init__(self) -> None:
        self.format.validate_byte_count(self.capacity_bytes, "playback capacity")
        self.format.validate_byte_count(self.prebuffer_bytes, "playback prebuffer")
        self.format.validate_byte_count(self.queued_bytes, "queued audio")
        self.format.validate_byte_count(self.discarded_bytes, "discarded audio")
        if self.capacity_bytes <= 0:
            raise ValueError("playback capacity must be positive")
        if self.prebuffer_bytes > self.capacity_bytes:
            raise ValueError("playback prebuffer cannot exceed capacity")
        if self.queued_bytes > self.capacity_bytes:
            raise ValueError("queued audio cannot exceed capacity")
        for value, name in (
            (self.producer_turn_open, "producer-turn state"),
            (self.prebuffering, "prebuffer state"),
            (self.physical_playback_started, "physical playback state"),
            (self.starvation_pending, "pending starvation state"),
        ):
            if not isinstance(value, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise ValueError(f"{name} must be a boolean")

    @property
    def queued_frames(self) -> int:
        return self.queued_bytes // self.format.frame_bytes

    @property
    def queued_duration_seconds(self) -> float:
        return self.format.duration_seconds_for_bytes(self.queued_bytes)


@dataclass(frozen=True)
class CapturePublishResult:
    """Capture bridge insertion outcome used to report drop position and depth."""

    sequence: int
    dropped_before: int
    queued_chunks: int

    def __post_init__(self) -> None:
        _nonnegative_integer(self.sequence, "capture sequence")
        _nonnegative_integer(self.dropped_before, "dropped-before position")
        _nonnegative_integer(self.queued_chunks, "capture queue depth")
