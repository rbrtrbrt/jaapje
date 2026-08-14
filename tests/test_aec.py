"""Spike #22 Phase A — echo-floor classification.

The measurement these tests describe: play audio, record what the XVF3800's ASR
channel delivers, and compare it against the silent-room noise floor. The gap
between the two is the ``echo margin``.

The central hazard is that a working AEC and a dead speaker produce the *same*
near-zero margin. See ``docs/spike-22-aec-plan.md`` §4 and §6 C3.
"""

from __future__ import annotations

import struct

import pytest

from jaapje.aec import (
    EchoFloorReport,
    EchoVerdict,
    OutputCheck,
    classify_echo_floor,
    evaluate_gate_threshold,
    frame_levels_dbfs,
    measure_echo_floor,
    percentile,
    rms_dbfs,
    sweep_gate_thresholds,
)


def square_wave(amplitude: int, samples: int = 4000) -> bytes:
    """16-bit PCM alternating ±amplitude, whose RMS is exactly ``amplitude``."""
    values = [amplitude if i % 2 == 0 else -amplitude for i in range(samples)]
    return struct.pack(f"<{samples}h", *values)


class TestDeadOutputIsNotPerfectCancellation:
    """§6 C3 / §12 — a muted speaker path must never read as a great AEC result.

    The earlier spike session reached a state where AGC settings silenced the
    speaker entirely. On the ASR channel that is indistinguishable from flawless
    echo cancellation, so the operator's ear is the only ground truth available.
    """

    def test_near_silent_channel_with_nothing_audible_is_a_dead_output(self) -> None:
        verdict = classify_echo_floor(
            echo_margin_db=0.4,
            output_check=OutputCheck.NOT_AUDIBLE,
        )
        assert verdict is EchoVerdict.NO_OUTPUT

    def test_same_margin_with_audible_sound_is_working_cancellation(self) -> None:
        """The identical measurement, opposite meaning — only the ear separates them."""
        verdict = classify_echo_floor(
            echo_margin_db=0.4,
            output_check=OutputCheck.CONFIRMED_AUDIBLE,
        )
        assert verdict is EchoVerdict.CANCELLING

    def test_unchecked_silence_is_inconclusive_rather_than_a_pass(self) -> None:
        """C1 is the gate, so an unverified quiet channel must not score as success."""
        verdict = classify_echo_floor(
            echo_margin_db=0.4,
            output_check=OutputCheck.UNKNOWN,
        )
        assert verdict is EchoVerdict.INCONCLUSIVE


class TestAudibleEchoNeedsNoConfirmation:
    """Echo well above the noise floor is its own proof that the speaker works.

    Only the quiet end of the scale is ambiguous, so the operator is asked to
    confirm audibility there and nowhere else.
    """

    def test_partial_cancellation_stands_without_a_human_check(self) -> None:
        verdict = classify_echo_floor(echo_margin_db=14.0, output_check=OutputCheck.UNKNOWN)
        assert verdict is EchoVerdict.PARTIAL

    def test_echo_far_above_the_noise_floor_is_no_cancellation_at_all(self) -> None:
        """§4 — beyond 20 dB the AEC is not removing anything worth counting."""
        verdict = classify_echo_floor(echo_margin_db=31.0, output_check=OutputCheck.UNKNOWN)
        assert verdict is EchoVerdict.NOT_CANCELLING


class TestLevelMeasurement:
    """dBFS of a signal, relative to a full-scale 16-bit sample (32768).

    Expected values come from the definition ``20*log10(rms/32768)``, worked out
    independently of the implementation.
    """

    def test_half_scale_signal_sits_about_six_db_down(self) -> None:
        # 20*log10(16384/32768) = -6.0206
        assert rms_dbfs(square_wave(16384)) == pytest.approx(-6.0206, abs=0.001)


class TestEchoFloorReport:
    """The whole Phase A measurement: two recordings in, a verdict out."""

    def test_loud_echo_over_a_quiet_room_reports_the_margin_and_fails(self) -> None:
        # noise 20*log10(328/32768) = -39.99 dBFS; echo -6.02 dBFS; margin 33.97 dB
        report = measure_echo_floor(
            noise_pcm=square_wave(328, samples=16000),
            echo_pcm=square_wave(16384, samples=16000),
            output_check=OutputCheck.UNKNOWN,
            sample_rate=16000,
        )
        assert report.echo_margin_db == pytest.approx(33.97, abs=0.01)
        assert report.verdict is EchoVerdict.NOT_CANCELLING


class TestFrameLevelsDbfs:
    """The finer-grained ruler §0.11 needs: can an amplitude threshold
    separate the AEC residual from real speech, given that
    measure_echo_floor's one aggregate number hides the peaks §0.5/§0.6
    found?"""

    def test_each_frame_is_scored_independently(self) -> None:
        loud = square_wave(16384, samples=8)  # -6.02 dBFS
        quiet = square_wave(328, samples=8)  # -39.99 dBFS
        pcm = loud + quiet

        levels = frame_levels_dbfs(pcm, frame_bytes=16)

        assert levels == pytest.approx((-6.0206, -39.99), abs=0.01)

    def test_trailing_partial_frame_is_dropped(self) -> None:
        pcm = square_wave(16384, samples=8) + b"\x00\x00\x00"  # 3 stray bytes

        levels = frame_levels_dbfs(pcm, frame_bytes=16)

        assert len(levels) == 1

    def test_empty_pcm_yields_no_frames(self) -> None:
        assert frame_levels_dbfs(b"", frame_bytes=16) == ()


class TestPercentile:
    def test_p50_of_an_odd_length_list_is_the_middle_value(self) -> None:
        assert percentile([1.0, 3.0, 2.0], 50) == pytest.approx(2.0)

    def test_p0_and_p100_are_the_min_and_max(self) -> None:
        values = [5.0, 1.0, 9.0, 3.0]
        assert percentile(values, 0) == pytest.approx(1.0)
        assert percentile(values, 100) == pytest.approx(9.0)

    def test_interpolates_between_ranks(self) -> None:
        # 4 values, ranks 0..3; p50 -> rank 1.5 -> halfway between index 1 and 2
        assert percentile([0.0, 10.0, 20.0, 30.0], 50) == pytest.approx(15.0)

    def test_single_value_is_returned_regardless_of_percentile(self) -> None:
        assert percentile([42.0], 90) == pytest.approx(42.0)

    def test_empty_sequence_raises(self) -> None:
        with pytest.raises(ValueError):
            percentile([], 50)


class TestEvaluateGateThreshold:
    """§0.2 found no proven amplitude gap between residual and quiet speech —
    this reports the leak/pass trade-off for a candidate threshold instead of
    asserting a verdict, so a real measurement can show which is true."""

    def test_threshold_between_two_clusters_separates_them_cleanly(self) -> None:
        echo = [-40.0, -38.0, -41.0]
        speech = [-20.0, -18.0, -22.0]

        report = evaluate_gate_threshold(
            echo_frames_dbfs=echo, speech_frames_dbfs=speech, threshold_dbfs=-30.0
        )

        assert report.echo_leak_rate == pytest.approx(0.0)
        assert report.speech_pass_rate == pytest.approx(1.0)

    def test_overlapping_distributions_show_up_as_nonzero_leak(self) -> None:
        echo = [-40.0, -25.0, -41.0]  # one frame spikes into the speech range
        speech = [-20.0, -18.0, -22.0]

        report = evaluate_gate_threshold(
            echo_frames_dbfs=echo, speech_frames_dbfs=speech, threshold_dbfs=-30.0
        )

        assert report.echo_leak_rate == pytest.approx(1 / 3)
        assert report.speech_pass_rate == pytest.approx(1.0)

    def test_threshold_is_inclusive_at_the_boundary(self) -> None:
        report = evaluate_gate_threshold(
            echo_frames_dbfs=[-30.0], speech_frames_dbfs=[-30.0], threshold_dbfs=-30.0
        )

        assert report.echo_leak_rate == pytest.approx(1.0)
        assert report.speech_pass_rate == pytest.approx(1.0)


class TestSweepGateThresholds:
    """The threshold-picking half of ``task aec-probe -- gate-compare``,
    factored out so scripts/calibrate.py can reuse it without going through
    argparse/printing."""

    def test_picks_lowest_leak_among_thresholds_meeting_the_pass_bar(self) -> None:
        echo = [-40.0, -38.0, -41.0]
        speech = [-20.0, -18.0, -22.0]

        best = sweep_gate_thresholds(echo_frames_dbfs=echo, speech_frames_dbfs=speech)

        assert best is not None
        assert best.echo_leak_rate == pytest.approx(0.0)
        assert best.speech_pass_rate == pytest.approx(1.0)

    def test_returns_none_when_no_threshold_clears_the_pass_bar(self) -> None:
        # speech_pass_rate can never exceed 1.0, so a bar above that is
        # never met by any candidate — the "nothing works" path.
        best = sweep_gate_thresholds(
            echo_frames_dbfs=[-40.0, -38.0],
            speech_frames_dbfs=[-20.0, -18.0],
            min_speech_pass_rate=1.5,
        )

        assert best is None

    def test_matches_the_inline_sweep_cmd_gate_compare_used_to_do(self) -> None:
        # Regression check for the scripts/aec_probe.py extraction: same
        # bounds (floor(min(echo))..ceil(max(speech))), same step, same
        # tie-break (first-seen lowest leak among candidates clearing the bar).
        echo = [-45.0, -44.0, -30.0]
        speech = [-25.0, -20.0, -15.0]

        best = sweep_gate_thresholds(
            echo_frames_dbfs=echo, speech_frames_dbfs=speech, min_speech_pass_rate=0.95
        )

        assert best is not None
        assert best.threshold_dbfs == pytest.approx(-29.0)

    def test_step_db_controls_the_sweep_granularity(self) -> None:
        echo = [-40.0]
        speech = [-20.0]

        best = sweep_gate_thresholds(echo_frames_dbfs=echo, speech_frames_dbfs=speech, step_db=5.0)

        assert best is not None
        # floor(-40) = -40, stepping by 5.0: -40, -35, -30, -25, -20. At -40
        # the single echo frame is still >= threshold (leak 1.0); from -35
        # up it drops below (leak 0.0) and stays there, so -35 is the first
        # (and thus tie-broken) threshold reaching the minimum leak.
        assert best.threshold_dbfs == pytest.approx(-35.0)


class TestConvergenceIsNotFailure:
    """§4 / xvf3800-notes — the AEC over-suppresses until it converges.

    A loud first few seconds that then decays is the filter settling, not a
    broken canceller, and must not be reported as one.
    """

    def make_report(self, per_second: tuple[float, ...]) -> EchoFloorReport:
        return EchoFloorReport(
            noise_floor_dbfs=-60.0,
            echo_floor_dbfs=-30.0,
            per_second_dbfs=per_second,
            output_check=OutputCheck.CONFIRMED_AUDIBLE,
        )

    def test_loud_start_that_decays_is_recognised_as_convergence(self) -> None:
        report = self.make_report((-10.0, -12.0, -15.0, -30.0, -31.0, -30.0, -30.0))
        assert report.looks_like_convergence is True

    def test_a_steady_echo_is_not_convergence(self) -> None:
        report = self.make_report((-12.0, -12.0, -13.0, -12.0, -12.0, -13.0, -12.0))
        assert report.looks_like_convergence is False
