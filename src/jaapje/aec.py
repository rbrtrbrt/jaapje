"""Spike #22 — measuring, and now also running, software echo cancellation.

Most of this module (``rms_dbfs`` through ``apply_software_aec``) is
diagnostic only, existing so that ``scripts/aec_probe.py`` can turn "does AEC
work?" into a number and a verdict; nothing there runs in the voice path.
``StreamingEchoCanceller`` is the exception: it *does* run live, wired into
``AudioHAL._start_full_duplex`` behind ``--software-aec`` (see
``docs/spike-22-aec-plan.md``, "Where this session left off").
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

FULL_SCALE = 32768
"""Magnitude of a full-scale 16-bit sample — the 0 dBFS reference."""

SILENCE_DBFS = -120.0
"""Floor reported for digital silence, so downstream arithmetic stays finite."""


def rms_dbfs(pcm: bytes) -> float:
    """RMS level of 16-bit mono PCM, in dBFS."""
    sample_count = len(pcm) // 2
    if sample_count == 0:
        return SILENCE_DBFS
    samples = struct.unpack(f"<{sample_count}h", pcm[: sample_count * 2])
    mean_square = sum(s * s for s in samples) / sample_count
    if mean_square == 0:
        return SILENCE_DBFS
    return 20.0 * math.log10(math.sqrt(mean_square) / FULL_SCALE)


class OutputCheck(StrEnum):
    """Whether sound was independently confirmed to leave the speaker.

    The ASR channel alone cannot distinguish a working echo canceller from a
    dead output path — both deliver near-silence during playback. This is the
    second, independent observation that tells them apart.
    """

    CONFIRMED_AUDIBLE = "confirmed_audible"
    NOT_AUDIBLE = "not_audible"
    UNKNOWN = "unknown"


class EchoVerdict(StrEnum):
    NO_OUTPUT = "no_output"
    CANCELLING = "cancelling"
    INCONCLUSIVE = "inconclusive"
    PARTIAL = "partial"
    NOT_CANCELLING = "not_cancelling"


CANCELLING_MARGIN_DB = 6.0
"""§2 C2 — residual echo at or below noise floor + 6 dB counts as cancelled."""

NOT_CANCELLING_MARGIN_DB = 20.0
"""§4 — above this the AEC is removing nothing worth measuring."""

CONVERGENCE_SECONDS = 3
"""§4 — the opening seconds during which the filter is still settling."""

CONVERGENCE_DECAY_DB = 6.0
"""Drop from the opening seconds to the rest that reads as a settling filter."""


def classify_echo_floor(*, echo_margin_db: float, output_check: OutputCheck) -> EchoVerdict:
    """Judge an echo-floor measurement, refusing to confuse silence with success."""
    if output_check is OutputCheck.NOT_AUDIBLE:
        return EchoVerdict.NO_OUTPUT
    if echo_margin_db <= CANCELLING_MARGIN_DB:
        if output_check is OutputCheck.UNKNOWN:
            return EchoVerdict.INCONCLUSIVE
        return EchoVerdict.CANCELLING
    if echo_margin_db <= NOT_CANCELLING_MARGIN_DB:
        return EchoVerdict.PARTIAL
    return EchoVerdict.NOT_CANCELLING


@dataclass(frozen=True)
class EchoFloorReport:
    """A complete Phase A measurement and the verdict that follows from it."""

    noise_floor_dbfs: float
    echo_floor_dbfs: float
    per_second_dbfs: tuple[float, ...]
    output_check: OutputCheck

    @property
    def echo_margin_db(self) -> float:
        """How far playback lifts the ASR channel above the silent-room floor."""
        return self.echo_floor_dbfs - self.noise_floor_dbfs

    @property
    def verdict(self) -> EchoVerdict:
        return classify_echo_floor(
            echo_margin_db=self.echo_margin_db,
            output_check=self.output_check,
        )

    @property
    def looks_like_convergence(self) -> bool:
        """True when the echo decays over the recording, as a settling filter does."""
        if len(self.per_second_dbfs) <= CONVERGENCE_SECONDS:
            return False
        early = self.per_second_dbfs[:CONVERGENCE_SECONDS]
        late = self.per_second_dbfs[CONVERGENCE_SECONDS:]
        decay_db = (sum(early) / len(early)) - (sum(late) / len(late))
        return decay_db >= CONVERGENCE_DECAY_DB


def measure_echo_floor(
    *,
    noise_pcm: bytes,
    echo_pcm: bytes,
    output_check: OutputCheck,
    sample_rate: int,
) -> EchoFloorReport:
    """Build a report from a silent-room recording and a during-playback recording."""
    bytes_per_second = sample_rate * 2
    per_second = tuple(
        rms_dbfs(echo_pcm[start : start + bytes_per_second])
        for start in range(0, len(echo_pcm), bytes_per_second)
    )
    return EchoFloorReport(
        noise_floor_dbfs=rms_dbfs(noise_pcm),
        echo_floor_dbfs=rms_dbfs(echo_pcm),
        per_second_dbfs=per_second,
        output_check=output_check,
    )


class EchoCanceller(Protocol):
    """The subset of speexdsp.EchoCanceller's interface this module depends on."""

    def process(self, near: bytes, far: bytes) -> bytes: ...


def apply_software_aec(
    near_pcm: bytes,
    far_pcm: bytes,
    canceller: EchoCanceller,
    *,
    frame_bytes: int,
) -> bytes:
    """Run near/far PCM through a frame-based echo canceller.

    ``near_pcm`` and ``far_pcm`` must be the same length. A trailing partial
    frame is dropped rather than padded — a real streaming caller never
    produces a short final frame, so processing one here would test
    something a live pipeline never sees.
    """
    if len(near_pcm) != len(far_pcm):
        raise ValueError(
            f"near_pcm ({len(near_pcm)} bytes) and far_pcm ({len(far_pcm)} bytes) "
            "must be the same length"
        )
    chunks: list[bytes] = []
    for start in range(0, len(near_pcm) - frame_bytes + 1, frame_bytes):
        end = start + frame_bytes
        chunks.append(canceller.process(near_pcm[start:end], far_pcm[start:end]))
    return b"".join(chunks)


class StreamingEchoCanceller:
    """Runs near/far PCM through a persistent canceller, one arbitrary-sized
    chunk at a time.

    ``apply_software_aec`` needs the whole recording up front; a live
    ``stream_callback`` (``AudioHAL._start_full_duplex``) delivers PCM one
    small chunk per callback and needs the same ``EchoCanceller`` instance —
    and any partial-frame remainder — held across calls instead of restarted
    each time.
    """

    def __init__(self, canceller: EchoCanceller, *, frame_bytes: int) -> None:
        self._canceller = canceller
        self._frame_bytes = frame_bytes
        self._near_pending = bytearray()
        self._far_pending = bytearray()

    def process(self, near_chunk: bytes, far_chunk: bytes) -> bytes:
        """Cancel echo from one chunk.

        Returns cleaned PCM for however many whole frames are now available
        (zero or more); any trailing partial frame is buffered for the next
        call rather than dropped.
        """
        if len(near_chunk) != len(far_chunk):
            raise ValueError(
                f"near_chunk ({len(near_chunk)} bytes) and far_chunk ({len(far_chunk)} bytes) "
                "must be the same length"
            )
        self._near_pending.extend(near_chunk)
        self._far_pending.extend(far_chunk)

        frame_bytes = self._frame_bytes
        out = bytearray()
        while len(self._near_pending) >= frame_bytes:
            near_frame = bytes(self._near_pending[:frame_bytes])
            far_frame = bytes(self._far_pending[:frame_bytes])
            del self._near_pending[:frame_bytes]
            del self._far_pending[:frame_bytes]
            out.extend(self._canceller.process(near_frame, far_frame))
        return bytes(out)
