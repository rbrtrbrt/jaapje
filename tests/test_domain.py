from dataclasses import FrozenInstanceError

import pytest

from jaapje.domain import (
    AudioChunk,
    CapturePublishResult,
    PCMFormat,
    PlaybackAppendResult,
    PlaybackInterruptionResult,
    PlaybackRender,
    PlaybackSnapshot,
)


class TestPCMFormat:
    def test_valid_format_measures_aligned_pcm(self) -> None:
        pcm_format = PCMFormat(sample_rate=16_000, channels=2, sample_width=4)

        assert pcm_format.frame_bytes == 8
        assert pcm_format.frame_count(bytes(16)) == 2
        assert pcm_format.duration_seconds(bytes(16)) == 2 / 16_000
        with pytest.raises(FrozenInstanceError):
            pcm_format.channels = 1  # type: ignore[misc]

    def test_rejects_invalid_rates_channels_and_widths(self) -> None:
        invalid_fields = (
            {"sample_rate": 0, "channels": 1, "sample_width": 2},
            {"sample_rate": -1, "channels": 1, "sample_width": 2},
            {"sample_rate": 384_001, "channels": 1, "sample_width": 2},
            {"sample_rate": 16_000, "channels": 0, "sample_width": 2},
            {"sample_rate": 16_000, "channels": 65, "sample_width": 2},
            {"sample_rate": 16_000, "channels": 1, "sample_width": 0},
            {"sample_rate": 16_000, "channels": 1, "sample_width": 3},
        )
        for fields in invalid_fields:
            with pytest.raises(ValueError):
                PCMFormat(**fields)

    def test_rejects_misaligned_pcm(self) -> None:
        pcm_format = PCMFormat(sample_rate=16_000, channels=2, sample_width=2)

        with pytest.raises(ValueError, match="complete PCM frames"):
            pcm_format.validate_pcm(b"123")


class TestAudioChunk:
    def test_preserves_format_timestamp_sequence_and_drop_position(self) -> None:
        pcm_format = PCMFormat(sample_rate=16_000, channels=1, sample_width=2)
        chunk = AudioChunk(
            data=b"\x01\x02\x03\x04",
            format=pcm_format,
            captured_at_ns=123_456,
            sequence=19,
            dropped_before=3,
        )

        assert chunk.format == pcm_format
        assert chunk.captured_at_ns == 123_456
        assert chunk.sequence == 19
        assert chunk.dropped_before == 3
        assert chunk.frame_count == 2

    def test_rejects_misalignment_and_invalid_capture_metadata(self) -> None:
        pcm_format = PCMFormat(sample_rate=16_000, channels=1, sample_width=2)
        invalid = (
            {"data": b"1", "captured_at_ns": 1, "sequence": 0, "dropped_before": 0},
            {"data": b"12", "captured_at_ns": -1, "sequence": 0, "dropped_before": 0},
            {"data": b"12", "captured_at_ns": 1, "sequence": -1, "dropped_before": 0},
            {"data": b"12", "captured_at_ns": 1, "sequence": 0, "dropped_before": -1},
        )
        for values in invalid:
            with pytest.raises(ValueError):
                AudioChunk(format=pcm_format, **values)


class TestAudioResult:
    def setup_method(self) -> None:
        self.format = PCMFormat(sample_rate=16_000, channels=2, sample_width=2)

    def test_playback_render_derives_truthful_audio_and_queue_state(self) -> None:
        render = PlaybackRender(
            data=bytes(16),
            format=self.format,
            emitted_model_bytes=8,
            underrun_started=True,
            queued_bytes=32,
        )

        assert render.emitted_model_audio
        assert render.queued_frames == 8
        assert render.queued_duration_seconds == pytest.approx(8 / 16_000)

    def test_playback_render_rejects_inconsistent_counts(self) -> None:
        invalid = (
            {"data": b"1", "emitted_model_bytes": 0, "queued_bytes": 0},
            {"data": bytes(8), "emitted_model_bytes": 12, "queued_bytes": 0},
            {"data": bytes(8), "emitted_model_bytes": 2, "queued_bytes": 0},
            {"data": bytes(8), "emitted_model_bytes": 0, "queued_bytes": 2},
        )
        for values in invalid:
            with pytest.raises(ValueError):
                PlaybackRender(
                    format=self.format,
                    underrun_started=False,
                    **values,
                )

    def test_interruption_capture_and_append_results_are_validated(self) -> None:
        append = PlaybackAppendResult(
            format=self.format,
            accepted_bytes=16,
            discarded_bytes=8,
            queued_bytes=32,
            underrun_confirmed=True,
        )
        interrupted = PlaybackInterruptionResult(
            format=self.format,
            discarded_bytes=16,
        )
        published = CapturePublishResult(
            sequence=7,
            dropped_before=2,
            queued_chunks=8,
        )
        snapshot = PlaybackSnapshot(
            format=self.format,
            capacity_bytes=64,
            prebuffer_bytes=32,
            queued_bytes=16,
            discarded_bytes=8,
            producer_turn_open=True,
            prebuffering=False,
            physical_playback_started=True,
            starvation_pending=True,
        )

        assert append.discarded_duration_seconds == 2 / 16_000
        assert append.underrun_confirmed
        assert interrupted.discarded_duration_seconds == 4 / 16_000
        assert published.dropped_before == 2
        assert snapshot.queued_duration_seconds == 4 / 16_000
        assert snapshot.starvation_pending
        for constructor, kwargs in (
            (
                PlaybackAppendResult,
                {
                    "format": self.format,
                    "accepted_bytes": -4,
                    "discarded_bytes": 0,
                    "queued_bytes": 0,
                },
            ),
            (
                PlaybackAppendResult,
                {
                    "format": self.format,
                    "accepted_bytes": 0,
                    "discarded_bytes": 0,
                    "queued_bytes": 0,
                    "underrun_confirmed": 1,
                },
            ),
            (
                PlaybackInterruptionResult,
                {"format": self.format, "discarded_bytes": 2},
            ),
            (
                CapturePublishResult,
                {"sequence": 0, "dropped_before": -1, "queued_chunks": 0},
            ),
        ):
            with pytest.raises(ValueError):
                constructor(**kwargs)
