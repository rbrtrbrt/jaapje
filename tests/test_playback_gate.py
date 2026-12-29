import sys
from array import array

from jaapje.audio import (
    PlaybackSpeechGate,
    StreamingLinearResampler,
    extract_asr_channel,
    mono_pcm16_to_stereo,
)
from jaapje.config import GateConfig


def little_bytes(typecode: str, values: list[int]) -> bytes:
    result = array(typecode, values)
    if sys.byteorder != "little":
        result.byteswap()
    return result.tobytes()


class TestPcmHelpers:
    def test_extracts_channel_one_from_s16_stereo(self) -> None:
        source = little_bytes("h", [10, 101, 20, 202, 30, 303])
        assert extract_asr_channel(source, channels=2, sample_width=2) == little_bytes(
            "h", [101, 202, 303]
        )

    def test_extracts_and_downconverts_channel_one_from_s32(self) -> None:
        source = little_bytes("i", [10 << 16, -101 << 16, 20 << 16, 202 << 16])
        assert extract_asr_channel(source, channels=2, sample_width=4) == little_bytes(
            "h", [-101, 202]
        )

    def test_extracts_channel_one_from_six_channels(self) -> None:
        source = little_bytes("h", [0, 11, 2, 3, 4, 5, 6, 77, 8, 9, 10, 11])
        assert extract_asr_channel(source, channels=6, sample_width=2) == little_bytes(
            "h", [11, 77]
        )

    def test_duplicates_mono_to_s32_stereo(self) -> None:
        source = little_bytes("h", [-2, 3])
        assert mono_pcm16_to_stereo(source, output_sample_width=4) == little_bytes(
            "i", [-2 << 16, -2 << 16, 3 << 16, 3 << 16]
        )

    def test_streaming_resampler_preserves_chunk_continuity(self) -> None:
        samples = list(range(480))
        one_pass = StreamingLinearResampler(24_000, 16_000).process(little_bytes("h", samples))
        chunked = StreamingLinearResampler(24_000, 16_000)
        many_passes = b"".join(
            chunked.process(little_bytes("h", samples[start : start + 73]))
            for start in range(0, len(samples), 73)
        )
        assert many_passes == one_pass
        assert len(one_pass) // 2 == 320


def level_frame(dbfs: float, samples: int = 640) -> bytes:
    amplitude = round(32768 * (10 ** (dbfs / 20)))
    return little_bytes("h", [amplitude] * samples)


class TestPlaybackSpeechGate:
    def setup_method(self) -> None:
        self.gate = PlaybackSpeechGate()

    def test_does_not_gate_when_model_is_not_playing(self) -> None:
        speech = level_frame(-15)
        assert self.gate.process(speech, playback_active=False) == [speech]

    def test_consumes_one_validated_gate_configuration(self) -> None:
        gate = PlaybackSpeechGate(
            GateConfig(
                threshold_dbfs=-20,
                min_active_ms=40,
                window_ms=40,
                preroll_ms=80,
            )
        )
        speech = level_frame(-10)

        assert gate.process(speech, playback_active=True) == [speech]
        assert gate.is_open
        assert gate.confirmation_latency_ms == 40.0

    def test_rejects_recorded_400ms_false_resume_burst(self) -> None:
        # 40 ms ASR levels from the separated-20cm/100% session at 71.40s.
        false_levels = [
            -28.2, -22.5, -17.9, -17.7, -22.4, -30.7,
            -32.9, -32.8, -26.4, -25.0, -24.6, -30.0,
        ]
        output = []
        for level in false_levels:
            output.extend(self.gate.process(level_frame(level), playback_active=True))
        assert not self.gate.is_open
        assert not any(any(frame) for frame in output)

    def test_opens_for_recorded_real_barge_in_and_releases_preroll(self) -> None:
        # First 680 ms of the real barge-in beginning at 31.60s.
        real_levels = [
            -20.5, -13.7, -23.4, -28.4, -27.9, -20.1,
            -15.8, -17.1, -26.1, -29.5, -24.3, -28.2,
            -31.2, -26.8, -13.8, -12.4, -14.8,
        ]
        output = []
        for level in real_levels:
            output.extend(self.gate.process(level_frame(level), playback_active=True))
        assert self.gate.is_open
        assert any(any(frame) for frame in output)
        assert self.gate.confirmation_latency_ms == 440.0

    def test_short_fricative_then_voiced_speech_opens_without_a_following_phrase(self):
        # 40-ms frames, two bright consonant frames, a gap and a brief vowel.
        hiss = little_bytes("h", [800, 800, -800, -800] * 160)
        vowel = little_bytes("h", ([2600] * 20 + [-2600] * 20) * 16)
        gap = level_frame(-48)
        syllable = [hiss, hiss, gap, gap, vowel, vowel]
        for pcm in [gap] * 20 + syllable[:-1]:
            assert self.gate.process(pcm, playback_active=True) == [bytes(1280)]
        released = self.gate.process(vowel, playback_active=True)
        assert released == [gap] * 4 + syllable
        assert self.gate.confirmation_latency_ms == 240
        assert self.gate.process(gap, playback_active=True) == [gap]

    def test_short_speech_needs_both_sounds_in_the_same_playback_window(self):
        hiss = little_bytes("h", [800, 800, -800, -800] * 160)
        gap = level_frame(-48)
        loud = level_frame(-21)
        for prefix in ([hiss], [hiss, hiss] + [gap] * 6, [gap, gap]):
            self.gate.reset()
            for pcm in [*prefix, gap, loud, loud]:
                assert self.gate.process(pcm, playback_active=True) == [bytes(1280)]
        self.gate.reset()
        for pcm in [hiss, hiss]:
            self.gate.process(pcm, playback_active=True)
        self.gate.process(gap, playback_active=False)
        for pcm in [gap, loud, loud]:
            assert self.gate.process(pcm, playback_active=True) == [bytes(1280)]

    def test_rejects_recorded_quiet_false_resume_burst(self) -> None:
        false_levels = [-33.7, -37.1, -29.7, -30.2, -27.4, -28.9, -29.3]
        for level in false_levels:
            output = self.gate.process(level_frame(level), playback_active=True)
            assert not any(any(frame) for frame in output)
        assert not self.gate.is_open
