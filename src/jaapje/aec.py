"""Spike #22 — measuring software echo cancellation.

This whole module is diagnostic only, existing so that ``scripts/aec_probe.py``
can turn "does AEC work?" into a number and a verdict. Nothing in it runs in
the live voice path — that path is hardware-AEC-only, gated by
``PlaybackSpeechGate`` (see ``src/jaapje/audio.py``).
"""

from __future__ import annotations

import math
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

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


def frame_levels_dbfs(pcm: bytes, *, frame_bytes: int) -> tuple[float, ...]:
    """dBFS RMS of each fixed-size frame in ``pcm``, in capture order.

    ``measure_echo_floor`` only reports one aggregate RMS over the whole
    capture, which hides peaks — spike #22's C1 measurements found ASR
    occasionally transcribing recognisable fragments of the residual (§0.5)
    and false barge-in triggers clustering in the first second of playback
    (§0.6/§0.7), neither visible in an aggregate number. This is the
    finer-grained ruler a noise-gate threshold needs. A trailing partial
    frame is dropped.
    """
    return tuple(
        rms_dbfs(pcm[start : start + frame_bytes])
        for start in range(0, len(pcm) - frame_bytes + 1, frame_bytes)
    )


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile of ``values`` (``pct`` in ``[0, 100]``)."""
    if not values:
        raise ValueError("percentile of an empty sequence")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo, hi = math.floor(rank), math.ceil(rank)
    if lo == hi:
        return ordered[int(rank)]
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


@dataclass(frozen=True)
class GateThresholdReport:
    """How cleanly one candidate noise-gate threshold splits echo residual
    from real speech, given frame-level dBFS samples of each."""

    threshold_dbfs: float
    echo_leak_rate: float
    """Fraction of echo-residual frames AT/ABOVE the threshold — echo that a
    gate at this level would still pass through to Gemini."""
    speech_pass_rate: float
    """Fraction of real-speech frames AT/ABOVE the threshold — genuine
    speech a gate at this level would still let through."""


def evaluate_gate_threshold(
    *,
    echo_frames_dbfs: Sequence[float],
    speech_frames_dbfs: Sequence[float],
    threshold_dbfs: float,
) -> GateThresholdReport:
    """Score one candidate threshold against measured echo and speech frames.

    A perfect gate scores ``echo_leak_rate == 0`` and ``speech_pass_rate ==
    1``; real data will trade one against the other, which is why this
    reports both rather than collapsing them into a single pass/fail verdict
    (see §0.2's finding that there may be no clean separation at all).
    """
    echo_leak = sum(1 for v in echo_frames_dbfs if v >= threshold_dbfs) / len(echo_frames_dbfs)
    speech_pass = sum(1 for v in speech_frames_dbfs if v >= threshold_dbfs) / len(
        speech_frames_dbfs
    )
    return GateThresholdReport(
        threshold_dbfs=threshold_dbfs, echo_leak_rate=echo_leak, speech_pass_rate=speech_pass
    )


def sweep_gate_thresholds(
    *,
    echo_frames_dbfs: Sequence[float],
    speech_frames_dbfs: Sequence[float],
    min_speech_pass_rate: float = 0.95,
    step_db: float = 1.0,
) -> GateThresholdReport | None:
    """Sweep candidate thresholds (1dB steps, by default) between the two
    frame sets' extremes and pick the one with the lowest echo leak among
    those keeping ``speech_pass_rate >= min_speech_pass_rate``.

    Returns ``None`` if no threshold clears that bar — real data may have no
    clean separation at all (see ``evaluate_gate_threshold``), and this
    refuses to recommend a threshold that would cut real speech rather than
    silently picking the least-bad option.
    """
    lo = math.floor(min(echo_frames_dbfs))
    hi = math.ceil(max(speech_frames_dbfs))
    best: GateThresholdReport | None = None
    threshold = float(lo)
    while threshold <= hi:
        report = evaluate_gate_threshold(
            echo_frames_dbfs=echo_frames_dbfs,
            speech_frames_dbfs=speech_frames_dbfs,
            threshold_dbfs=threshold,
        )
        if report.speech_pass_rate >= min_speech_pass_rate and (
            best is None or report.echo_leak_rate < best.echo_leak_rate
        ):
            best = report
        threshold += step_db
    return best
