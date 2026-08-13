"""Dependency-free acoustic measurements for the XVF3800 echo probe."""

from __future__ import annotations

import math
import sys
from array import array
from dataclasses import dataclass


@dataclass(frozen=True)
class EchoMetrics:
    duration_seconds: float
    playback_start_seconds: float
    active_playback_seconds: float
    baseline_dbfs: float
    active_capture_dbfs: float
    steady_capture_dbfs: float
    active_playback_dbfs: float
    echo_margin_db: float
    steady_echo_margin_db: float
    capture_peak_dbfs: float
    envelope_correlation: float
    envelope_lag_ms: int


def _samples(pcm16: bytes) -> array[int]:
    result = array("h")
    result.frombytes(pcm16)
    if sys.byteorder != "little":
        result.byteswap()
    return result


def _dbfs(values: array[int]) -> float:
    if not values:
        return -120.0
    power = sum(value * value for value in values) / len(values)
    return 10 * math.log10(max(power, 1e-12) / (32768**2))


def _peak_dbfs(values: array[int]) -> float:
    peak = max((abs(value) for value in values), default=0)
    return 20 * math.log10(max(peak, 1e-12) / 32768)


def analyze_echo(
    capture_pcm16: bytes,
    playback_pcm16: bytes,
    *,
    sample_rate: int = 16_000,
    block_ms: int = 20,
) -> EchoMetrics:
    capture = _samples(capture_pcm16)
    playback = _samples(playback_pcm16)
    length = min(len(capture), len(playback))
    capture = capture[:length]
    playback = playback[:length]
    block = sample_rate * block_ms // 1000

    playback_envelope: list[float] = []
    capture_envelope: list[float] = []
    for offset in range(0, length - block + 1, block):
        playback_envelope.append(10 ** (_dbfs(playback[offset : offset + block]) / 20))
        capture_envelope.append(10 ** (_dbfs(capture[offset : offset + block]) / 20))

    active = [
        index
        for index, level in enumerate(playback_envelope)
        if level > 10 ** (-55 / 20)
    ]
    if not active:
        raise ValueError("probe playback contains no active audio")

    first_block = active[0]
    last_block = active[-1]
    start = first_block * block
    end = min(length, (last_block + 1) * block)
    baseline = capture[: max(1, start)]
    # AEC onset can legitimately be worse. Also report a steady-state window
    # beginning two seconds after playback starts.
    steady_start = min(end, start + 2 * sample_rate)

    best_correlation = -2.0
    best_lag = 0
    # Compare 20 ms energy envelopes from -0.5 through +1.0 seconds.
    for lag in range(-500 // block_ms, 1000 // block_ms + 1):
        xs: list[float] = []
        ys: list[float] = []
        for index in range(first_block, last_block + 1):
            capture_index = index + lag
            if 0 <= capture_index < len(capture_envelope):
                xs.append(playback_envelope[index])
                ys.append(capture_envelope[capture_index])
        if len(xs) < 10:
            continue
        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)
        numerator = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))  # noqa: B905
        denominator = (
            sum((x - mean_x) ** 2 for x in xs)
            * sum((y - mean_y) ** 2 for y in ys)
        ) ** 0.5
        correlation = numerator / denominator if denominator else 0.0
        if correlation > best_correlation:
            best_correlation = correlation
            best_lag = lag

    baseline_dbfs = _dbfs(baseline)
    active_capture_dbfs = _dbfs(capture[start:end])
    steady_capture_dbfs = _dbfs(capture[steady_start:end])
    return EchoMetrics(
        duration_seconds=length / sample_rate,
        playback_start_seconds=start / sample_rate,
        active_playback_seconds=len(active) * block_ms / 1000,
        baseline_dbfs=baseline_dbfs,
        active_capture_dbfs=active_capture_dbfs,
        steady_capture_dbfs=steady_capture_dbfs,
        active_playback_dbfs=_dbfs(playback[start:end]),
        echo_margin_db=active_capture_dbfs - baseline_dbfs,
        steady_echo_margin_db=steady_capture_dbfs - baseline_dbfs,
        capture_peak_dbfs=_peak_dbfs(capture[start:end]),
        envelope_correlation=best_correlation,
        envelope_lag_ms=best_lag * block_ms,
    )
