"""Spike #22 Phase E — the barge-in policy.

Pure, hardware-free logic deciding when mic audio should reach Gemini during
full-duplex playback. See ``docs/spike-22-aec-plan.md`` §8 (E1/E2/E4) and §9
(the fallback rung ladder) — the whole reason this is its own object is that
switching rungs should be a config change, not a code rewrite.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class BargeInRung(StrEnum):
    """§9's fallback ladder, minus rung 3 (wake-word-only): wake_word.py isn't
    wired into the live audio callback yet, so there is no signal this policy
    could consume for it."""

    FULL = "full"
    BLANKED = "blanked"
    TURN_GATED = "turn_gated"


@dataclass(frozen=True)
class BargeInPolicy:
    rung: BargeInRung
    blanking_window_seconds: float = 0.2
    """§8 E2 — the plan's 150-250ms range; not sent for the start of a playback
    burst, since that's the highest-risk false-interrupt window."""

    def should_forward_mic_audio(
        self,
        *,
        is_playing: bool,
        model_speaking: bool,
        seconds_since_playback_start: float | None,
    ) -> bool:
        if self.rung is BargeInRung.FULL:
            return True
        if self.rung is BargeInRung.TURN_GATED:
            return not is_playing and not model_speaking
        if self.rung is BargeInRung.BLANKED:
            if not is_playing and not model_speaking:
                return True
            if seconds_since_playback_start is None:
                return False
            return seconds_since_playback_start >= self.blanking_window_seconds
        raise AssertionError(f"unhandled rung: {self.rung}")

    def turn_complete_guard_seconds(self) -> float:
        if self.rung is BargeInRung.TURN_GATED:
            return 0.5
        return 0.0
