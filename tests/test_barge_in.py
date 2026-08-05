"""Spike #22 Phase E — the barge-in policy that decides when mic audio reaches Gemini.

See docs/spike-22-aec-plan.md §8 (E1 policy object, E2 blanking window, E4
turn_complete guard) and §9 (the fallback rung ladder). §1.1's asymmetry drives
every case here: a false self-interrupt is unacceptable, a missed barge-in is
merely today's behaviour — so ambiguous states must bias toward gating.
"""

from __future__ import annotations

from jaapje.barge_in import BargeInPolicy, BargeInRung


class TestTurnGatedIsTodaysBehaviour:
    """Rung 4 — the existing gate in audio.py, preserved exactly as a fallback."""

    def test_gates_while_playing(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.TURN_GATED)
        assert (
            policy.should_forward_mic_audio(
                is_playing=True, model_speaking=False, seconds_since_playback_start=1.0
            )
            is False
        )

    def test_gates_while_model_speaking_even_if_not_playing(self) -> None:
        """The two conditions in the original audio.py gate are independent."""
        policy = BargeInPolicy(rung=BargeInRung.TURN_GATED)
        assert (
            policy.should_forward_mic_audio(
                is_playing=False, model_speaking=True, seconds_since_playback_start=None
            )
            is False
        )

    def test_forwards_when_neither_playing_nor_speaking(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.TURN_GATED)
        assert (
            policy.should_forward_mic_audio(
                is_playing=False, model_speaking=False, seconds_since_playback_start=None
            )
            is True
        )


class TestFullBargeIn:
    """Rung 1 — the mic is live regardless of playback state (needs C1+C2+C3)."""

    def test_forwards_even_while_playing_and_model_speaking(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.FULL)
        assert (
            policy.should_forward_mic_audio(
                is_playing=True, model_speaking=True, seconds_since_playback_start=0.0
            )
            is True
        )


class TestBlankedBargeIn:
    """Rung 2 — full barge-in except a short blanking window at the start of
    each playback burst (§8 E2). This is §1.1's asymmetry expressed in code:
    the opening of Jaapje's own speech is the highest-risk false-interrupt
    window, so it is gated even though the rest of playback is not.
    """

    def test_forwards_when_not_playing_or_speaking(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.BLANKED, blanking_window_seconds=0.2)
        assert (
            policy.should_forward_mic_audio(
                is_playing=False, model_speaking=False, seconds_since_playback_start=None
            )
            is True
        )

    def test_gates_within_the_blanking_window(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.BLANKED, blanking_window_seconds=0.2)
        assert (
            policy.should_forward_mic_audio(
                is_playing=True, model_speaking=True, seconds_since_playback_start=0.1
            )
            is False
        )

    def test_forwards_once_the_blanking_window_has_elapsed(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.BLANKED, blanking_window_seconds=0.2)
        assert (
            policy.should_forward_mic_audio(
                is_playing=True, model_speaking=True, seconds_since_playback_start=0.3
            )
            is True
        )

    def test_unknown_burst_age_while_playing_biases_toward_gating(self) -> None:
        """§1.1 — when in doubt, don't interrupt. An unknown age must not be
        treated as "window already elapsed"."""
        policy = BargeInPolicy(rung=BargeInRung.BLANKED, blanking_window_seconds=0.2)
        assert (
            policy.should_forward_mic_audio(
                is_playing=True, model_speaking=False, seconds_since_playback_start=None
            )
            is False
        )


class TestTurnCompleteGuard:
    """§8 E4 — the 0.5s sleep at agent.py's ``if sc.turn_complete`` handler,
    covering speaker decay. Redundant latency once AEC handles it; protection
    until then. Removed only once C1 passes with it already at 0.
    """

    def test_turn_gated_keeps_the_existing_half_second_guard(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.TURN_GATED)
        assert policy.turn_complete_guard_seconds() == 0.5

    def test_full_barge_in_has_no_guard(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.FULL)
        assert policy.turn_complete_guard_seconds() == 0.0

    def test_blanked_barge_in_has_no_guard(self) -> None:
        policy = BargeInPolicy(rung=BargeInRung.BLANKED)
        assert policy.turn_complete_guard_seconds() == 0.0
