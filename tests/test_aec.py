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
    StreamingEchoCanceller,
    apply_software_aec,
    classify_echo_floor,
    evaluate_gate_threshold,
    frame_levels_dbfs,
    measure_echo_floor,
    percentile,
    rms_dbfs,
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


class FakeCanceller:
    """Records each (near, far) frame it's given and echoes ``near`` back.

    A real speexdsp.EchoCanceller does real cancellation; this only exists to
    verify apply_software_aec's and StreamingEchoCanceller's framing/
    delegation, independent of whether the algorithm behind it works.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[bytes, bytes]] = []

    def process(self, near: bytes, far: bytes) -> bytes:
        self.calls.append((near, far))
        return near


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


class TestApplySoftwareAec:
    """The frame-by-frame delegation to a speexdsp-shaped echo canceller.

    speexdsp.EchoCanceller.process requires fixed-size frames, so this is
    where a probe's arbitrarily-long capture has to be sliced correctly.
    """

    def test_exact_multiple_length_is_split_into_equal_frames(self) -> None:
        canceller = FakeCanceller()
        near = square_wave(100, samples=8)  # 16 bytes
        far = square_wave(200, samples=8)
        out = apply_software_aec(near, far, canceller, frame_bytes=8)

        assert len(canceller.calls) == 2
        assert canceller.calls[0] == (near[:8], far[:8])
        assert canceller.calls[1] == (near[8:], far[8:])
        assert out == near  # FakeCanceller echoes near verbatim

    def test_trailing_partial_frame_is_dropped(self) -> None:
        """A real echo canceller can't process a short final frame, and
        padding it would process something the live caller never would."""
        canceller = FakeCanceller()
        near = square_wave(100, samples=10)  # 20 bytes
        far = square_wave(200, samples=10)
        apply_software_aec(near, far, canceller, frame_bytes=8)

        assert len(canceller.calls) == 2  # the trailing 4 bytes never get processed

    def test_near_and_far_must_be_the_same_length(self) -> None:
        canceller = FakeCanceller()
        near = square_wave(100, samples=8)
        far = square_wave(200, samples=4)
        with pytest.raises(ValueError):
            apply_software_aec(near, far, canceller, frame_bytes=8)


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


class TestStreamingEchoCanceller:
    """The production wrapper around a persistent EchoCanceller.

    ``apply_software_aec`` needs the whole near/far recording up front, but
    ``AudioHAL._start_full_duplex``'s PyAudio callback delivers near/far PCM
    one small, fixed-size-but-arbitrary chunk at a time and must hold a
    single canceller instance (and any partial-frame remainder) across many
    calls. See docs/spike-22-aec-plan.md, "Where this session left off."
    """

    def test_a_chunk_smaller_than_one_frame_is_buffered_not_processed(self) -> None:
        canceller = FakeCanceller()
        streaming = StreamingEchoCanceller(canceller, frame_bytes=8)
        near = square_wave(100, samples=2)  # 4 bytes
        far = square_wave(200, samples=2)

        out = streaming.process(near, far)

        assert canceller.calls == []
        assert out == b""

    def test_a_second_chunk_completing_a_frame_processes_the_buffered_remainder(
        self,
    ) -> None:
        canceller = FakeCanceller()
        streaming = StreamingEchoCanceller(canceller, frame_bytes=8)
        near1, far1 = square_wave(100, samples=2), square_wave(200, samples=2)
        near2, far2 = square_wave(150, samples=2), square_wave(250, samples=2)
        streaming.process(near1, far1)

        out = streaming.process(near2, far2)

        assert len(canceller.calls) == 1
        assert canceller.calls[0] == (near1 + near2, far1 + far2)
        assert out == near1 + near2  # FakeCanceller echoes near verbatim

    def test_multiple_whole_frames_in_one_chunk_are_all_processed(self) -> None:
        canceller = FakeCanceller()
        streaming = StreamingEchoCanceller(canceller, frame_bytes=8)
        near = square_wave(100, samples=8)  # 16 bytes = 2 frames
        far = square_wave(200, samples=8)

        out = streaming.process(near, far)

        assert len(canceller.calls) == 2
        assert out == near

    def test_a_leftover_partial_frame_stays_buffered_for_the_next_call(self) -> None:
        canceller = FakeCanceller()
        streaming = StreamingEchoCanceller(canceller, frame_bytes=8)
        near = square_wave(100, samples=10)  # 20 bytes = 2 frames + 4 leftover
        far = square_wave(200, samples=10)

        out = streaming.process(near, far)

        assert len(canceller.calls) == 2
        assert out == near[:16]  # the trailing 4 bytes are buffered, not lost

        near2, far2 = square_wave(300, samples=2), square_wave(400, samples=2)
        out2 = streaming.process(near2, far2)

        assert len(canceller.calls) == 3
        assert canceller.calls[2] == (near[16:] + near2, far[16:] + far2)
        assert out2 == near[16:] + near2

    def test_near_and_far_chunks_must_be_the_same_length(self) -> None:
        canceller = FakeCanceller()
        streaming = StreamingEchoCanceller(canceller, frame_bytes=8)
        near = square_wave(100, samples=4)
        far = square_wave(200, samples=2)
        with pytest.raises(ValueError):
            streaming.process(near, far)

    def test_arbitrary_chunking_matches_the_batch_result(self) -> None:
        """Feeding the same near/far PCM through many small, odd-sized
        streaming calls must land on the same frame boundaries — and so the
        same result — as running it through ``apply_software_aec`` once."""
        canceller_batch = FakeCanceller()
        canceller_stream = FakeCanceller()
        near = square_wave(321, samples=40)  # 80 bytes = 5 frames of 16
        far = square_wave(654, samples=40)

        batch_out = apply_software_aec(near, far, canceller_batch, frame_bytes=16)

        streaming = StreamingEchoCanceller(canceller_stream, frame_bytes=16)
        stream_out = bytearray()
        chunk = 6  # deliberately does not divide the frame size
        for start in range(0, len(near), chunk):
            stream_out += streaming.process(near[start : start + chunk], far[start : start + chunk])

        assert bytes(stream_out) == batch_out
        assert canceller_stream.calls == canceller_batch.calls
