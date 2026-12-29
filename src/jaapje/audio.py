"""PyAudio-based Hardware Abstraction Layer for audio I/O."""

import asyncio
import logging
import math
import sys
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pyaudio

from .audio_hifi import HiFiOutput
from .capture import CaptureBridge, CapturedAudio
from .config import CAPTURE_FRAME_MS, ConfigurationError, GateConfig
from .cues import CUE_HIGH_HZ, CUE_LOW_HZ, CuePlayer, closing_cue, opening_cue
from .domain import CapturePublishResult, PCMFormat, PlaybackRender
from .health import FAULT_RECOVERY_SECONDS, MAX_CAPTURE_AGE_MS
from .playback import InterruptiblePCMBuffer, PlaybackActivity

if TYPE_CHECKING:
    from .admin import ToneReport


logger = logging.getLogger(__name__)

CHANNELS = 1
XVF3800_HARDWARE_CHANNELS = 2
INPUT_SAMPLE_RATE = 16000  # Respeaker mic supports 16kHz (or 48kHz with alt firmware)
GEMINI_OUTPUT_RATE = 24000  # Gemini Live native output rate (always 24kHz)
PLAYBACK_HARDWARE_RATE = 16000  # Respeaker speaker output is 16kHz
SAMPLE_WIDTH = 2
# The sender passes one capture callback directly to the calibrated 40 ms gate.
FRAMES_PER_BUFFER = INPUT_SAMPLE_RATE * CAPTURE_FRAME_MS // 1000
FORMAT = pyaudio.paInt16

MAX_PLAYBACK_BYTES = 50_000_000
"""Fixed 50 MB playback ring-buffer payload, preallocated per AudioHAL.

Queued PCM is mono at the hardware playback rate. At 16 kHz PCM16 this holds
1,562.5 seconds; generation faster than playback can still fill it. Overflow
retains the newest frames and discards older queued audio; see issue #41.
"""

PLAY_IDLE_TIMEOUT_SECONDS = 0.5
"""How long the separate (non-full-duplex) output stream may sit empty
before self-terminating, matching jaapje's prior on-demand stream lifecycle."""

CAPTURE_STALL_SECONDS = 1.0
_STATUS_FLAGS = (
    (0x01, "input_underflow"),
    (0x02, "input_overflow"),
    (0x04, "output_underflow"),
    (0x08, "output_overflow"),
    (0x10, "priming_output"),
)


def apply_gain(data: bytes, gain: float) -> bytes:
    """Apply linear gain to 16-bit PCM data. Clips to [-32768, 32767]."""
    if not data or gain == 1.0:
        return data
    result = bytearray(len(data))
    for i in range(0, len(data), 2):
        s = data[i] | (data[i + 1] << 8)
        if s >= 0x8000:
            s -= 0x10000
        s = int(s * gain)
        if s > 32767:
            s = 32767
        elif s < -32768:
            s = -32768
        if s < 0:
            s += 0x10000
        result[i] = s & 0xFF
        result[i + 1] = (s >> 8) & 0xFF
    return bytes(result)


def select_pcm_channel(data: bytes, channel_index: int, channels: int) -> bytes:
    """Extract one channel from interleaved 16-bit PCM.

    Superseded by ``extract_asr_channel`` for the live full-duplex path (it
    also handles S32_LE capture); kept because scripts/aec_probe.py still
    uses it for its offline probes.
    """
    if channels == 1:
        return data
    frame_width = channels * SAMPLE_WIDTH
    offset = channel_index * SAMPLE_WIDTH
    result = bytearray(len(data) // channels)
    out = 0
    for i in range(0, len(data) - frame_width + 1, frame_width):
        result[out : out + SAMPLE_WIDTH] = data[i + offset : i + offset + SAMPLE_WIDTH]
        out += SAMPLE_WIDTH
    return bytes(result[:out])


def find_device_index(pa: pyaudio.PyAudio, name_fragment: str) -> int:
    """Index of the first device whose name contains ``name_fragment`` (case-insensitive).

    ALSA card numbers are not stable across a USB re-plug (observed moving 2 -> 1
    on the XVF3800), so device selection must go by name, never a hardcoded index.
    """
    for index in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(index)
        if name_fragment.lower() in str(info["name"]).lower():
            return index
    raise ValueError(f"No audio device matching {name_fragment!r}")


def mono_to_stereo(data: bytes) -> bytes:
    """Duplicate 16-bit mono PCM into stereo PCM for XVF3800 hardware playback.

    Superseded by ``mono_pcm16_to_stereo`` for the live full-duplex path;
    kept because scripts/aec_probe.py still uses it for its offline probes.
    """
    if not data:
        return data
    result = bytearray(len(data) * 2)
    out = 0
    for i in range(0, len(data), SAMPLE_WIDTH):
        sample = data[i : i + SAMPLE_WIDTH]
        result[out : out + SAMPLE_WIDTH] = sample
        result[out + SAMPLE_WIDTH : out + (SAMPLE_WIDTH * 2)] = sample
        out += SAMPLE_WIDTH * 2
    return bytes(result)


def _little_endian_array(typecode: str, data: bytes) -> array[int]:
    values: array[int] = array(typecode)
    values.frombytes(data)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _as_little_endian_bytes(values: array[int]) -> bytes:
    if sys.byteorder == "little":
        return values.tobytes()
    copy = array(values.typecode, values)
    copy.byteswap()
    return copy.tobytes()


def extract_asr_channel(
    interleaved: bytes,
    *,
    channels: int,
    sample_width: int,
    asr_channel: int = 1,
) -> bytes:
    """Extract XVF3800 channel 1 and return signed little-endian PCM16.

    The USB firmware exposes conference audio on channel 0 and the processed
    ASR/AEC beam on channel 1. Its native samples are commonly S32_LE, though
    ALSA/PortAudio may also expose an S16_LE conversion.
    """
    if channels < 2:
        raise ValueError("XVF3800 capture must expose at least two channels")
    if not 0 <= asr_channel < channels:
        raise ValueError("ASR channel is outside the interleaved stream")

    if sample_width == 2:
        source = _little_endian_array("h", interleaved)
        mono = array("h", source[asr_channel::channels])
    elif sample_width == 4:
        source = _little_endian_array("i", interleaved)
        mono = array(
            "h",
            (max(-32768, min(32767, value >> 16)) for value in source[asr_channel::channels]),
        )
    else:
        raise ValueError(f"unsupported sample width: {sample_width}")
    return _as_little_endian_bytes(mono)


def mono_pcm16_to_stereo(pcm: bytes, *, output_sample_width: int) -> bytes:
    """Duplicate Gemini mono PCM onto L and R for XVF3800 playback.

    The left playback channel is the hardware AEC reference. Duplicating is
    intentional: the user hears normal mono and the reference is never empty.
    """
    source = _little_endian_array("h", pcm)
    if output_sample_width == 2:
        stereo = array("h")
        for value in source:
            stereo.extend((value, value))
    elif output_sample_width == 4:
        stereo = array("i")
        for value in source:
            expanded = value << 16
            stereo.extend((expanded, expanded))
    else:
        raise ValueError(f"unsupported sample width: {output_sample_width}")
    return _as_little_endian_bytes(stereo)


def pcm16_rms_dbfs(pcm: bytes) -> float:
    samples = _little_endian_array("h", pcm)
    if not samples:
        return -120.0
    power = sum(value * value for value in samples) / len(samples)
    return 10 * math.log10(max(power, 1e-12) / (32768**2))


class CueNotchFilter:
    """Attenuate the two known cue frequencies, not whole frames of user speech.

    Two narrow IIR notches, with zeros on the unit circle and poles just
    inside it at the same angles. Keep state across callbacks, never wakes.
    This supplements the XVF hardware reference only during tagged overlap.
    """

    def __init__(self, sample_rate: int) -> None:
        self._coefficients = tuple(
            2 * math.cos(math.tau * hz / sample_rate) for hz in (CUE_LOW_HZ, CUE_HIGH_HZ)
        )
        self._history = [(0.0, 0.0, 0.0, 0.0)] * 2

    def process(self, pcm: bytes) -> bytes:
        samples = _little_endian_array("h", pcm)
        radius = 0.975  # ~128 Hz stop-band width at 16 kHz.
        for index, coefficient in enumerate(self._coefficients):
            x1, x2, y1, y2 = self._history[index]
            for i, x in enumerate(samples):
                y = radius * (x + coefficient * (y1 - x1) + x2 - radius * y2)
                x2, x1, y2, y1 = x1, x, y1, y
                samples[i] = max(-32768, min(32767, round(y)))
            self._history[index] = x1, x2, y1, y2
        return _as_little_endian_bytes(samples)


def _crossing_rate(pcm: bytes) -> float:
    """Sign changes per sample, from the high bytes of little-endian PCM16."""
    high = memoryview(pcm)[1::2]
    return sum((a ^ b) >> 7 for a, b in zip(high, high[1:], strict=False)) / (len(high) - 1)


class PlaybackSpeechGate:
    """Suppress short residual-echo bursts while retaining real barge-in.

    The gate is active only while physical playback is active. It keeps a
    pre-roll and opens on sustained energy or a short fricative-to-vowel
    transition. Before opening it emits equal-duration silence, keeping Gemini's
    realtime input stream continuous.
    """

    def __init__(
        self,
        config: GateConfig | None = None,
    ) -> None:
        gate_config = config or GateConfig()
        self.threshold_dbfs = gate_config.threshold_dbfs
        self.frame_ms = gate_config.frame_ms
        self.window_frames = gate_config.window_ms // gate_config.frame_ms
        self.required_frames = gate_config.min_active_ms // gate_config.frame_ms
        self.preroll_frames = gate_config.preroll_ms // gate_config.frame_ms
        self._activity: deque[bool] = deque(maxlen=self.window_frames)
        self._short: deque[tuple[float, float]] = deque(maxlen=min(8, self.window_frames))
        self._preroll: deque[bytes] = deque(maxlen=self.preroll_frames)
        self._open = False
        self._confirmation_latency_ms = 0.0

    def reset(self) -> None:
        self._activity.clear()
        self._short.clear()
        self._preroll.clear()
        self._open = False
        self._confirmation_latency_ms = 0.0

    def _short_speech(self, pcm: bytes, level: float) -> int:
        """Return the span of a brief syllable like 'stop', not a word classification.

        At 1 m the initial hiss and vowel each lasted about 80 ms. A loud
        burst alone also occurs in residual echo, so require two high-crossing
        frames, a separation, then two low-crossing frames within 320 ms.
        Never lower the peak requirement for a more sensitive calibration.
        """
        peak = max(-26.0, self.threshold_dbfs)
        recent = self._short
        recent.append((level, _crossing_rate(pcm) if level >= peak - 13 else 0.0))
        if len(recent) < 5:
            return 0
        (a, first), (b, second) = recent[-2], recent[-1]
        if min(a, b) < peak - 4 or max(a, b) < peak or max(first, second) > .16:
            return 0
        for i in range(len(recent) - 4):
            (a, first), (b, second) = recent[i], recent[i + 1]
            if min(first, second) >= .33 and max(a, b) >= peak - 10:
                return len(recent) - i
        return 0

    def process(self, pcm: bytes, *, playback_active: bool) -> list[bytes]:
        if len(pcm) != INPUT_SAMPLE_RATE * self.frame_ms // 1000 * SAMPLE_WIDTH:
            raise ValueError("speech gate requires one complete 40 ms mono PCM16 frame at 16 kHz")
        if not playback_active:
            self.reset()
            return [pcm]
        if self._open:
            return [pcm]

        self._preroll.append(pcm)
        level = pcm16_rms_dbfs(pcm)
        self._activity.append(level >= self.threshold_dbfs)
        if sum(self._activity) >= self.required_frames:
            span = len(self._activity) - self._activity.index(True)
        else:
            span = self._short_speech(pcm, level)
            if not span:
                return [bytes(len(pcm))]
            # Only this path localizes the onset to the last eight frames.
            # Keep two frames of margin instead of sending unrelated echo.
            while len(self._preroll) > 10:
                self._preroll.popleft()
        self._open = True
        self._confirmation_latency_ms = span * self.frame_ms
        buffered = list(self._preroll)
        self._preroll.clear()
        return buffered

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def confirmation_latency_ms(self) -> float:
        """PCM duration from first qualifying frame through opening, not audible-stop latency."""
        return self._confirmation_latency_ms


class StreamingLinearResampler:
    """Stateful mono PCM16 resampler suitable for Gemini's small chunks."""

    def __init__(self, input_rate: int, output_rate: int) -> None:
        if input_rate <= 0 or output_rate <= 0:
            raise ValueError("sample rates must be positive")
        self.input_rate = input_rate
        self.output_rate = output_rate
        self._step = input_rate / output_rate
        self._samples: list[int] = []
        self._position = 0.0

    def reset(self) -> None:
        self._samples.clear()
        self._position = 0.0

    def process(self, pcm: bytes) -> bytes:
        incoming = _little_endian_array("h", pcm)
        self._samples.extend(incoming)
        output = array("h")

        while self._position + 1 < len(self._samples):
            left_index = int(self._position)
            fraction = self._position - left_index
            left = self._samples[left_index]
            right = self._samples[left_index + 1]
            value = round(left + (right - left) * fraction)
            output.append(max(-32768, min(32767, value)))
            self._position += self._step

        # Retain one sample before the next interpolation point so adjacent
        # Gemini chunks remain phase-continuous.
        discard = min(int(self._position), max(0, len(self._samples) - 1))
        if discard:
            del self._samples[:discard]
            self._position -= discard
        return _as_little_endian_bytes(output)


@dataclass
class AudioConfig:
    channels: int = CHANNELS
    xvf3800_hardware_channels: int = XVF3800_HARDWARE_CHANNELS
    input_sample_rate: int = INPUT_SAMPLE_RATE
    output_sample_rate: int = GEMINI_OUTPUT_RATE
    playback_hardware_rate: int = PLAYBACK_HARDWARE_RATE
    sample_width: int = SAMPLE_WIDTH
    frames_per_buffer: int = FRAMES_PER_BUFFER
    format: int = FORMAT
    output_gain: float = 1.0
    playback_prebuffer_ms: int = 800

    def __post_init__(self) -> None:
        if (
            not isinstance(self.playback_prebuffer_ms, int)  # pyright: ignore[reportUnnecessaryIsInstance]
            or isinstance(self.playback_prebuffer_ms, bool)
            or self.playback_prebuffer_ms < 0
        ):
            raise ConfigurationError("--playback-prebuffer-ms must be a nonnegative integer")


def _close_stream(stream: pyaudio.Stream) -> None:
    """Attempt both operations without replacing the primary teardown error."""
    try:
        stream.stop_stream()
    except Exception:
        with suppress(Exception):
            stream.close()
        raise
    stream.close()


class AudioHAL:
    """Cross-platform audio capture and playback via PyAudio."""

    def __init__(self, config: AudioConfig | None = None) -> None:
        self.config = config or AudioConfig()
        self.baseline_speech_gain = self.config.output_gain
        self._speech_gain = self.baseline_speech_gain
        self._pa: pyaudio.PyAudio | None = None
        self._terminated = False
        self._input_stream: pyaudio.Stream | None = None
        self._output_stream: pyaudio.Stream | None = None
        self._hifi_outputs: list[HiFiOutput] = []
        # Capture owns the input stream; duplex output aliases that same stream.
        # A failed teardown leaves callback state intact and forbids reuse.
        self._teardown_failed = False
        self._unsafe_streams: list[pyaudio.Stream] = []
        self._teardown_error: Exception | None = None
        self._health_lock = threading.Lock()
        self._health_counts = {
            "capture_published": 0,
            "capture_dropped": 0,
            "capture_delivered": 0,
            "capture_queue_high_water": 0,
            "playback_muted_model_bytes": 0,
            "playback_overflows": 0,
            "playback_overflow_bytes": 0,
            "playback_underruns": 0,
            "callback_status_events": 0,
            "cleanup_failures": 0,
            "opening_cues": 0,
            "closing_cues": 0,
            "cue_capture_discarded": 0,
            "recording_observer_errors": 0,
        }
        self._status_counts = [0] * len(_STATUS_FLAGS)
        self._unknown_status_events = 0
        self._last_audio_fault_ns: int | None = None
        self._capture_started_ns: int | None = None
        self._last_capture_ns: int | None = None
        self._last_delivery_capture_ns: int | None = None
        self._delivery_age_ms: float | None = None
        self._max_delivery_age_ms = 0.0
        self._input_device_index: int | None = None
        self._output_device_index: int | None = None

        cfg = self.config
        self._playback_format = PCMFormat(
            sample_rate=cfg.playback_hardware_rate,
            channels=cfg.channels,
            sample_width=cfg.sample_width,
        )
        # Round up to complete hardware PCM frames, independent of capture/gate timing.
        prebuffer_frames = (
            cfg.playback_prebuffer_ms * self._playback_format.sample_rate + 999
        ) // 1000
        prebuffer_bytes = prebuffer_frames * self._playback_format.frame_bytes
        if prebuffer_bytes > MAX_PLAYBACK_BYTES:
            capacity_ms = (
                self._playback_format.duration_seconds_for_bytes(MAX_PLAYBACK_BYTES) * 1000
            )
            raise ConfigurationError(
                f"--playback-prebuffer-ms exceeds playback capacity ({capacity_ms:g} ms)"
            )
        self._playback = InterruptiblePCMBuffer(
            format=self._playback_format,
            capacity_bytes=MAX_PLAYBACK_BYTES,
            prebuffer_bytes=prebuffer_bytes,
        )
        self._local_playback = InterruptiblePCMBuffer(
            format=self._playback_format, capacity_bytes=1_048_576,
        )
        self._local_lock = threading.RLock()
        self._local_receipts: deque[tuple[int, Callable[[int], None] | None]] = deque()
        self._local_epoch = 0
        self._local_activity = PlaybackActivity()
        self._local_resampler = StreamingLinearResampler(
            cfg.playback_hardware_rate, cfg.playback_hardware_rate
        )
        self._physical_until_ns = 0
        self._model_until_ns = 0
        self._playback_activity = PlaybackActivity()
        self._cues = CuePlayer()
        self._opening_cue_pcm = opening_cue(cfg.playback_hardware_rate)
        self._closing_cue_pcm = closing_cue(cfg.playback_hardware_rate)
        self._model_audio_observer: Callable[[int, PCMFormat], None] | None = None
        self._conversation_capture: Callable[[bytes, int], None] | None = None
        self._conversation_playback: Callable[[bytes, int], None] | None = None
        self._conversation_loss: Callable[[str], None] | None = None
        self._playback_meta_lock = threading.Lock()
        self._playback_started_at: float | None = None
        self._play_last_enqueue: float = 0.0
        self._resampler = StreamingLinearResampler(GEMINI_OUTPUT_RATE, cfg.playback_hardware_rate)

        self._capture_format = PCMFormat(
            sample_rate=cfg.input_sample_rate,
            channels=1,
            sample_width=cfg.sample_width,
        )
        self._capture_bridge: CaptureBridge | None = None
    @property
    def speech_gain(self) -> float:
        return self._speech_gain

    def set_speech_gain(self, value: float) -> None:
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError("speech gain must be finite and between 0 and 1")
        self._speech_gain = value


    def set_model_audio_observer(self, observer: Callable[[int, PCMFormat], None] | None) -> None:
        """Configure emitted-model accounting before starting audio streams.

        Stream callbacks capture this observer at setup. It must stay bounded
        and must not perform control I/O.
        """
        self._model_audio_observer = observer

    def set_conversation_audio_observers(
        self,
        *,
        capture: Callable[[bytes, int], None] | None,
        playback: Callable[[bytes, int], None] | None,
        loss: Callable[[str], None] | None = None,
    ) -> None:
        """Attach bounded recording producers, never storage work, to the HAL.

        Input is processed ASR before speech gating; output is final post-gain
        mono handed to the speech device. Recording admission belongs to its
        owner, independently of capture, playback and convergence.
        """
        cfg = self.config
        if (capture is not None or playback is not None) and (
            cfg.input_sample_rate != 16000 or cfg.playback_hardware_rate != 16000
            or cfg.channels != 1 or cfg.sample_width != 2
        ):
            raise ValueError("conversation recording requires 16 kHz mono PCM16")
        self._conversation_capture = capture
        self._conversation_playback = playback
        self._conversation_loss = loss

    def _record_conversation_input(self, pcm: bytes, captured_at_ns: int) -> None:
        observer = self._conversation_capture
        if observer is None:
            return
        try:
            observer(pcm, captured_at_ns)
        except Exception:
            # A diagnostic failure cannot unwind the native audio callback.
            self._conversation_capture = None
            with self._health_lock:
                self._health_counts["recording_observer_errors"] += 1

    def _record_conversation_output(self, pcm: bytes, timing: Mapping[str, float]) -> None:
        observer = self._conversation_playback
        if observer is None:
            return
        queued = max(
            0.0, timing.get("output_buffer_dac_time", 0.0) - timing.get("current_time", 0.0)
        )
        rendered_at_ns = time.monotonic_ns() + int(queued * 1_000_000_000)
        try:
            observer(pcm, rendered_at_ns)
        except Exception:
            self._conversation_playback = None
            with self._health_lock:
                self._health_counts["recording_observer_errors"] += 1

    @property
    def model_output_loss_count(self) -> int:
        """Monotonic loss evidence for discarded or muted generated samples."""
        with self._health_lock:
            return (
                self._health_counts["playback_overflow_bytes"]
                + self._health_counts["playback_muted_model_bytes"]
            )

    def is_playing(self) -> bool:
        """Whether model audio remains queued; not physical/acoustic activity."""
        return (
            self._playback.snapshot().queued_bytes > 0
            or self._local_playback.snapshot().queued_bytes > 0
        )

    def seconds_since_playback_start(self) -> float | None:
        """Seconds since physically starting the latest burst, or None before emission."""
        with self._playback_meta_lock:
            started_at = self._playback_started_at
        if started_at is None:
            return None
        return time.time() - started_at

    def model_audio_drained(self) -> bool:
        """No queued model samples and its last scheduled DAC frame has elapsed."""
        if self._playback.snapshot().queued_bytes:
            return False
        with self._playback_meta_lock:
            return time.monotonic_ns() >= self._model_until_ns

    def output_silent_for(self) -> float:
        """Actual nonzero output silence across speech, cues and hi-fi routes."""
        with self._playback_meta_lock:
            return max(0.0, (time.monotonic_ns() - self._physical_until_ns) / 1_000_000_000)

    def _observe_output(
        self, pcm: bytes, frames: int, timing: Mapping[str, float], *, model: bool = False
    ) -> None:
        queued = max(0.0, timing.get("output_buffer_dac_time", 0.0) - timing.get("current_time", 0.0))
        until = time.monotonic_ns() + int(
            (queued + frames / self.config.playback_hardware_rate) * 1_000_000_000
        )
        audible = any(pcm)
        with self._playback_meta_lock:
            if audible:
                self._physical_until_ns = max(self._physical_until_ns, until)
            if model:
                self._model_until_ns = max(self._model_until_ns, until)

    def _observe_hifi_output(self, seconds_until_dac_drain: float) -> None:
        until = time.monotonic_ns() + int(seconds_until_dac_drain * 1_000_000_000)
        with self._playback_meta_lock:
            self._physical_until_ns = max(self._physical_until_ns, until)

    def create_hifi_output(self, device_name_fragment: str = "PCM2704") -> HiFiOutput:
        """HAL alone supplies/owns PyAudio; music never falls back to speech."""
        output = HiFiOutput(
            self._ensure_initialized(), device_name_fragment=device_name_fragment,
            on_activity=self._observe_hifi_output,
        )
        self._hifi_outputs.append(output)
        return output

    def _same_device(self) -> bool:
        """True when input and output share the same physical device (requires full-duplex)."""
        return (
            self._input_device_index is not None
            and self._output_device_index is not None
            and self._input_device_index == self._output_device_index
        )

    def speech_output_snapshot(self) -> Mapping[str, object]:
        """Inspect only the selected route; never open a stream/select fallback."""
        selected = self._output_device_index
        reason: str | None = None
        matched: str | None = None
        if self._teardown_failed:
            reason = "unsafe_teardown"
        elif self._terminated:
            reason = "closed"
        elif selected is None:
            reason = "not_configured"
        else:
            try:
                info = self._ensure_initialized().get_device_info_by_index(selected)
                required = self.config.xvf3800_hardware_channels if self._same_device() else 1
                channels = info["maxOutputChannels"]
                if isinstance(channels, (int, float)) and channels >= required:
                    matched = str(info["name"])
                else:
                    reason = "device_missing"
            except Exception:
                reason = "probe_failed"
        return {
            "device": None if selected is None else str(selected),
            "matched_device": matched, "available": matched is not None, "reason": reason,
        }

    def _ensure_initialized(self) -> pyaudio.PyAudio:
        if self._pa is None:
            self._pa = pyaudio.PyAudio()
            self._terminated = False
        return self._pa

    def shutdown(self) -> None:
        """Release independent resources; never terminate around unsafe callbacks."""
        error: Exception | None = None
        self._terminated = True
        try:
            self._stop_all()
        except Exception as exc:
            error = exc
        hifi_safe = not any(output.teardown_failed for output in self._hifi_outputs)
        if not self._unsafe_streams and hifi_safe and self._pa is not None:
            pa = self._pa
            self._pa = None
            try:
                pa.terminate()
            except Exception as exc:
                self._cleanup_failure(exc)
                if error is None:
                    error = exc
        if error is not None:
            raise error

    def _stop_all(self) -> None:
        error: Exception | None = None
        for output in self._hifi_outputs:
            try:
                output.close()
            except Exception as exc:
                self._cleanup_failure(exc)
                if error is None:
                    error = exc
        try:
            self.stop_input_stream()
        except Exception as exc:
            error = exc
        try:
            if self._output_stream is not self._input_stream:
                self.stop_output_stream()
        except Exception as exc:
            if error is None:
                error = exc
        if error is not None:
            raise error

    def _cleanup_failure(self, error: Exception) -> None:
        self._teardown_failed = True
        if self._teardown_error is None:
            self._teardown_error = error
        with self._health_lock:
            self._health_counts["cleanup_failures"] += 1
            self._last_audio_fault_ns = time.monotonic_ns()

    def _close_owned_stream(self, stream: pyaudio.Stream) -> None:
        if any(stream is unsafe for unsafe in self._unsafe_streams):
            assert self._teardown_error is not None
            raise self._teardown_error
        try:
            _close_stream(stream)
        except Exception as exc:
            self._unsafe_streams.append(stream)
            self._cleanup_failure(exc)
            raise

    def _observe_callback_status(self, status: int) -> None:
        if not status:
            return
        with self._health_lock:
            self._health_counts["callback_status_events"] += 1
            for index, (bit, _) in enumerate(_STATUS_FLAGS):
                if status & bit:
                    self._status_counts[index] += 1
            if status & ~0x1F:
                self._unknown_status_events += 1
            # PortAudio's priming flag describes initialization, not a fault.
            if status & ~0x10:
                self._last_audio_fault_ns = time.monotonic_ns()
        observer = self._conversation_loss
        if observer is not None:
            try:
                if status & pyaudio.paInputOverflow:
                    observer("input_overflow")
                if status & pyaudio.paOutputUnderflow:
                    observer("output_underflow")
            except Exception:
                self._conversation_loss = None
                with self._health_lock:
                    self._health_counts["recording_observer_errors"] += 1

    def _observe_capture_publish(self, result: CapturePublishResult, captured_at_ns: int) -> None:
        with self._health_lock:
            self._health_counts["capture_published"] += 1
            self._health_counts["capture_dropped"] += result.dropped_before
            self._health_counts["capture_queue_high_water"] = max(
                self._health_counts["capture_queue_high_water"], result.queued_chunks
            )
            self._last_capture_ns = captured_at_ns
            if result.dropped_before:
                self._last_audio_fault_ns = time.monotonic_ns()

    def _observe_cue_capture_discard(self, captured_at_ns: int) -> None:
        with self._health_lock:
            self._health_counts["cue_capture_discarded"] += 1
            self._last_capture_ns = captured_at_ns

    def _cue_completed(self, bridge: CaptureBridge | None, opening: bool) -> None:
        """Cue completion never erases retained command or overlap evidence."""
        with self._health_lock:
            self._health_counts["opening_cues" if opening else "closing_cues"] += 1

    def _playback_audible(self) -> bool:
        """Capture tag for the speech gate: model playback or the cue's tail."""
        return (
            self._playback_activity.is_active() or self._local_activity.is_active()
            or self._cues.tail_active()
        )

    def health_snapshot(self) -> dict[str, object]:
        """Poll native stream activity outside callbacks and retain lifetime totals."""
        now = time.monotonic_ns()
        states: dict[str, str] = {}
        for name, stream in (
            ("capture_stream", self._input_stream),
            ("playback_stream", self._output_stream),
        ):
            if stream is None:
                states[name] = "closed"
            elif any(stream is unsafe for unsafe in self._unsafe_streams):
                states[name] = "failed"
            else:
                try:
                    states[name] = "active" if stream.is_active() else "inactive"
                except Exception:
                    states[name] = "failed"
        bridge = self._capture_bridge
        queue_depth = bridge.snapshot().queued_chunks if bridge is not None else 0
        playback = self._playback.snapshot()
        local = self._local_playback.snapshot()
        cue_pending = self._cues.pending
        with self._health_lock:
            capture_origin = self._last_capture_ns
            if capture_origin is None:
                capture_origin = self._capture_started_ns
            delivery_origin = self._last_delivery_capture_ns
            if delivery_origin is None:
                delivery_origin = self._capture_started_ns
            capture_age_ms = (
                max(0.0, (now - capture_origin) / 1_000_000) if capture_origin is not None else None
            )
            delivery_age_ms = (
                max(0.0, (now - delivery_origin) / 1_000_000)
                if delivery_origin is not None
                else None
            )
            capture_expected = self._input_stream is not None
            capture_stalled = capture_expected and (
                states["capture_stream"] != "active"
                or (capture_age_ms is not None and capture_age_ms > CAPTURE_STALL_SECONDS * 1000)
            )
            # The sender intentionally receives nothing until the cue hands off.
            capture_stale = (
                capture_expected
                and not cue_pending
                and (delivery_age_ms is not None and delivery_age_ms > MAX_CAPTURE_AGE_MS)
            )
            recent_fault = self._last_audio_fault_ns is not None and (
                now - self._last_audio_fault_ns < FAULT_RECOVERY_SECONDS * 1_000_000_000
            )
            return {
                "state": (
                    "degraded"
                    if (
                        recent_fault
                        or capture_stalled
                        or capture_stale
                        or "failed" in states.values()
                    )
                    else "healthy"
                ),
                **states,
                **self._health_counts,
                "capture_queue_depth": queue_depth,
                "capture_age_ms": capture_age_ms,
                "capture_delivery_age_ms": self._delivery_age_ms,
                "capture_max_age_ms": self._max_delivery_age_ms,
                "capture_delivery_idle_ms": delivery_age_ms,
                "capture_stale": capture_stale,
                "capture_stalled": capture_stalled,
                "playback_queue_bytes": playback.queued_bytes + local.queued_bytes,
                "playback_queue_ms": (
                    playback.queued_duration_seconds + local.queued_duration_seconds
                ) * 1000,
                "cue_pending": cue_pending,
                "callback_status_flags": {
                    name: self._status_counts[index]
                    for index, (_, name) in enumerate(_STATUS_FLAGS)
                },
                "callback_unknown_status_events": self._unknown_status_events,
            }

    def set_input_device(self, device_index: int | None) -> None:
        """Set a specific input device by index. None = default."""
        self._input_device_index = device_index

    def set_output_device(self, device_index: int | None) -> None:
        """Set a specific output device by index. None = default."""
        self._output_device_index = device_index

    def find_device(self, name_fragment: str) -> int:
        """Resolve a device index by (fragment of) its name. See ``find_device_index``."""
        return find_device_index(self._ensure_initialized(), name_fragment)

    def list_devices(self) -> list[dict[str, Any]]:
        pa = self._ensure_initialized()
        devices: list[dict[str, Any]] = []
        for i in range(pa.get_device_count()):
            info = pa.get_device_info_by_index(i)
            devices.append(
                {
                    "index": i,
                    "name": info["name"],
                    "max_input_channels": info["maxInputChannels"],
                    "max_output_channels": info["maxOutputChannels"],
                    "default_sample_rate": info["defaultSampleRate"],
                }
            )
        return devices

    def get_default_input_device(self) -> dict[str, Any] | None:
        pa = self._ensure_initialized()
        info = pa.get_default_input_device_info()
        return {
            "index": info["index"],
            "name": info["name"],
            "max_input_channels": info["maxInputChannels"],
            "max_output_channels": info["maxOutputChannels"],
            "default_sample_rate": info["defaultSampleRate"],
        }

    def record(self, duration: float) -> bytes:
        """Capture a fixed duration, failing if the device stops delivering PCM."""
        cfg = self.config
        remaining = (
            max(0, math.ceil(duration * cfg.input_sample_rate)) * cfg.channels * cfg.sample_width
        )
        if not remaining:
            return b""
        pa = self._ensure_initialized()
        frames: list[bytes] = []
        complete = threading.Event()

        def capture(
            in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[None, int]:
            nonlocal remaining
            if in_data and remaining:
                chunk = in_data[:remaining]
                frames.append(chunk)
                remaining -= len(chunk)
            if not remaining:
                complete.set()
                return None, pyaudio.paComplete
            return None, pyaudio.paContinue

        stream = pa.open(
            format=cfg.format,
            channels=cfg.channels,
            rate=cfg.input_sample_rate,
            input=True,
            frames_per_buffer=cfg.frames_per_buffer,
            input_device_index=self._input_device_index,
            stream_callback=capture,
        )

        try:
            # A wall-clock deadline around Stream.read cannot bound a stalled
            # blocking read. Only the callback touches captured PCM.
            if not complete.wait(duration + CAPTURE_STALL_SECONDS):
                raise TimeoutError(
                    "Audio capture stalled before the requested duration was recorded; "
                    "check the input device and USB connection"
                )
        finally:
            self._close_owned_stream(stream)
        return b"".join(frames)

    def play(self, pcm_data: bytes) -> None:
        pa = self._ensure_initialized()
        cfg = self.config

        stream = pa.open(
            format=cfg.format,
            channels=cfg.channels,
            rate=cfg.playback_hardware_rate,
            output=True,
            frames_per_buffer=cfg.frames_per_buffer,
            output_device_index=self._output_device_index,
        )

        stream.write(pcm_data)
        stream.stop_stream()
        stream.close()

    def enqueue_audio(self, pcm_data: bytes, source_rate: int) -> None:
        """Resample model audio (at ``source_rate``) to the hardware playback
        rate and enqueue it."""
        if source_rate != self._resampler.input_rate:
            self._resampler = StreamingLinearResampler(
                source_rate, self.config.playback_hardware_rate
            )
        resampled = self._resampler.process(pcm_data)
        if not resampled:
            return
        result = self._playback.append(resampled)
        with self._health_lock:
            if result.discarded_bytes:
                self._health_counts["playback_overflows"] += 1
                self._health_counts["playback_overflow_bytes"] += result.discarded_bytes
            if result.underrun_confirmed:
                self._health_counts["playback_underruns"] += 1
            if result.discarded_bytes or result.underrun_confirmed:
                self._last_audio_fault_ns = time.monotonic_ns()
        with self._playback_meta_lock:
            self._play_last_enqueue = time.time()
        self._ensure_output_stream()

    def enqueue_local_audio(self, pcm_data: bytes, source_rate: int) -> None:
        """Bounded paced local route; never model/convergence/transcript audio."""
        if source_rate != self._local_resampler.input_rate:
            self._local_resampler = StreamingLinearResampler(
                source_rate, self.config.playback_hardware_rate
            )
        resampled = self._local_resampler.process(pcm_data)
        if not self._enqueue_local(resampled, None):
            raise BufferError("local speech queue capacity exceeded")
        with self._playback_meta_lock:
            self._play_last_enqueue = time.time()
        self._ensure_output_stream()

    def enqueue_local_reading(self, pcm: bytes, rendered: Callable[[int], None]) -> bool:
        """Accept direct mono16k PCM16, or report backpressure without dropping."""
        if self._playback_format != PCMFormat(sample_rate=16000, channels=1, sample_width=2):
            raise ValueError("reading requires 16 kHz mono PCM16 output")
        self._playback_format.validate_pcm(pcm)
        accepted = self._enqueue_local(pcm, rendered)
        if accepted:
            with self._playback_meta_lock:
                self._play_last_enqueue = time.time()
            self._ensure_output_stream()
        return accepted

    def _enqueue_local(self, pcm: bytes, rendered: Callable[[int], None] | None) -> bool:
        with self._local_lock:
            if len(pcm) + self._local_playback.snapshot().queued_bytes > 1_048_576:
                return False
            if pcm:
                self._local_playback.append(pcm)
                self._local_receipts.append((len(pcm), rendered))
                self._local_playback.release_prebuffer()
            return True

    @property
    def local_reading_pending_bytes(self) -> int:
        return self._local_playback.snapshot().queued_bytes

    def clear_local_reading(self) -> None:
        with self._local_lock:
            self._local_playback.interrupt()
            self._local_receipts.clear()
            self._local_resampler.reset()
            self._local_epoch += 1

    def _render_local(self, byte_count: int) -> PlaybackRender:
        receipts: list[tuple[Callable[[int], None], int]] = []
        with self._local_lock:
            render = self._local_playback.render(byte_count)
            remaining = render.emitted_model_bytes
            while remaining and self._local_receipts:
                count, callback = self._local_receipts.popleft()
                consumed = min(count, remaining)
                remaining -= consumed
                if consumed < count:
                    self._local_receipts.appendleft((count - consumed, callback))
                if callback is not None:
                    receipts.append((callback, consumed))
        for callback, consumed in receipts:
            callback(consumed)  # adapter must be bounded and must marshal to its loop
        return render

    async def render_diagnostic(self, pcm: bytes) -> ToneReport:
        """Render one host-owned speech signal; cancellation never clears model PCM.

        The caller must own the process activation/audio lock and have paused
        content. Receipts count callback consumption, not proof of user hearing.
        """
        from .admin import ToneReport

        if self.local_reading_pending_bytes:
            return ToneReport("failed", 0, "local_output_busy")
        loop = asyncio.get_running_loop()
        completed: asyncio.Future[None] = loop.create_future()
        rendered = 0
        expected = len(pcm)
        epoch = self._local_epoch

        def receipt(count: int) -> None:
            nonlocal rendered
            rendered += count
            if rendered >= expected:
                loop.call_soon_threadsafe(finish)

        def finish() -> None:
            if not completed.done():
                completed.set_result(None)

        try:
            if not self.enqueue_local_reading(pcm, receipt):
                return ToneReport("failed", 0, "local_output_capacity")
            async with asyncio.timeout(5.0):
                await completed
                while self.output_silent_for() <= 0:
                    await asyncio.sleep(0.01)
            return ToneReport("completed", rendered // 2)
        finally:
            if epoch == self._local_epoch:
                self.clear_local_reading()

    def clear_playback(self) -> None:
        self._playback.interrupt()
        self._resampler.reset()
        self.clear_local_reading()
        with self._playback_meta_lock:
            self._playback_started_at = None

    def finish_turn(self) -> None:
        self._playback.finish_turn()
        self._resampler.reset()
        self._local_playback.finish_turn()
        self._local_resampler.reset()

    def _observe_playback(self, render: PlaybackRender) -> None:
        if self._speech_gain <= 0:
            with self._health_lock:
                self._health_counts["playback_muted_model_bytes"] += render.emitted_model_bytes
            return
        if render.emitted_model_audio:
            active = self._playback_activity.is_active()
            with self._playback_meta_lock:
                if self._playback_started_at is None or not active:
                    self._playback_started_at = time.time()
        self._playback_activity.observe(render)

    def flush_audio(self, timeout: float = 2.0) -> None:
        """End production and drain queued PCM while callbacks still own the stream."""
        self.finish_turn()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.is_playing() and self.model_audio_drained() and self.output_silent_for() > 0:
                return
            time.sleep(0.05)

    def _ensure_output_stream(self) -> None:
        if self._teardown_failed:
            raise RuntimeError("Audio teardown failed; restart the process")
        if self._output_stream is not None:
            if self._output_stream is self._input_stream or self._output_stream.is_active():
                return
            # paComplete ends callbacks, not ownership of native resources.
            self.stop_output_stream()

        pa = self._ensure_initialized()
        cfg = self.config
        chunk_size = cfg.frames_per_buffer * cfg.sample_width * cfg.channels
        observer = self._model_audio_observer

        def _cue_completed(opening: bool) -> None:
            self._cue_completed(self._capture_bridge, opening)

        def _callback(
            _in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[bytes, int]:
            self._observe_callback_status(_status)
            # The cue bypasses the model ring: no prebuffer/underrun state,
            # no playback activity, and no convergence warm-up.
            cue = self._cues.render(chunk_size, _cue_completed)
            if cue.data is not None:
                data = apply_gain(cue.data, self._speech_gain)
                self._observe_output(data, _frame_count, _time_info)
                self._record_conversation_output(data, _time_info)
                return (data, pyaudio.paContinue)
            render = self._playback.render(chunk_size)
            self._observe_playback(render)
            if observer is not None and self._speech_gain > 0:
                observer(render.emitted_model_bytes, self._playback_format)
            data = apply_gain(render.data, self._speech_gain)
            self._observe_output(data, _frame_count, _time_info, model=render.emitted_model_audio)
            if not render.emitted_model_audio:
                local = self._render_local(chunk_size)
                if self._speech_gain > 0:
                    self._local_activity.observe(local)
                local_data = apply_gain(local.data, self._speech_gain)
                self._observe_output(local_data, _frame_count, _time_info)
                if local.emitted_model_audio:
                    self._record_conversation_output(local_data, _time_info)
                    return (local_data, pyaudio.paContinue)
            self._record_conversation_output(data, _time_info)
            if render.queued_bytes == 0:
                with self._playback_meta_lock:
                    last_enqueue = self._play_last_enqueue
                if time.time() - last_enqueue > PLAY_IDLE_TIMEOUT_SECONDS:
                    return (data, pyaudio.paComplete)
            return (data, pyaudio.paContinue)

        self._output_stream = pa.open(
            format=cfg.format,
            channels=cfg.channels,
            rate=cfg.playback_hardware_rate,
            output=True,
            frames_per_buffer=cfg.frames_per_buffer,
            output_device_index=self._output_device_index,
            stream_callback=_callback,
        )
        self._output_stream.start_stream()

    def _start_full_duplex(self, bridge: CaptureBridge) -> None:
        """Open a shared stream, owned by capture and aliased by output."""
        pa = self._ensure_initialized()
        cfg = self.config
        mono_chunk_size = cfg.frames_per_buffer * cfg.sample_width * cfg.channels
        observer = self._model_audio_observer

        def _cue_completed(opening: bool) -> None:
            self._cue_completed(bridge, opening)

        def _callback(
            in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[bytes, int]:
            # Reserve sequence/timestamp immediately on entry, before any
            # processing — see capture.py's CaptureBridge.reserve().
            reservation = bridge.reserve()
            self._observe_callback_status(_status)

            # Output: queued data is mono; hardware stream is stereo. The cue
            # takes the same mono -> L/R path, so it also feeds the AEC
            # reference, but bypasses the model ring and convergence warm-up.
            cue = self._cues.render(mono_chunk_size, _cue_completed)
            if cue.data is not None:
                mono = apply_gain(cue.data, self._speech_gain)
                self._observe_output(mono, _frame_count, _time_info)
            else:
                render = self._playback.render(mono_chunk_size)
                self._observe_playback(render)
                if observer is not None and self._speech_gain > 0:
                    observer(render.emitted_model_bytes, self._playback_format)
                mono = apply_gain(render.data, self._speech_gain)
                self._observe_output(
                    mono, _frame_count, _time_info, model=render.emitted_model_audio
                )
                if not render.emitted_model_audio:
                    local = self._render_local(mono_chunk_size)
                    if self._speech_gain > 0:
                        self._local_activity.observe(local)
                    mono = apply_gain(local.data, self._speech_gain)
                    self._observe_output(mono, _frame_count, _time_info)

            # The XVF3800 USB firmware exposes two processed input channels:
            # channel 0 = conference, channel 1 = ASR. Gemini should receive
            # ASR. No gating decision is made here — every captured frame is
            # published, tagged with whether playback is acoustically active;
            # PlaybackSpeechGate makes the forward/suppress decision
            # downstream, in the async consumer (agent.py's audio sender),
            # since it needs a sliding window of frames to decide, not a
            # single callback's worth.
            if in_data:
                near = extract_asr_channel(
                    in_data,
                    channels=cfg.xvf3800_hardware_channels,
                    sample_width=cfg.sample_width,
                )
                self._record_conversation_input(near, reservation.captured_at_ns)
                result = bridge.publish(
                    data=near,
                    format=self._capture_format,
                    reservation=reservation,
                    playback_active=self._playback_audible(),
                    cue_overlap=cue.discard_capture or self._cues.tail_active(),
                )
                self._observe_capture_publish(result, reservation.captured_at_ns)

            self._record_conversation_output(mono, _time_info)
            return (
                mono_pcm16_to_stereo(mono, output_sample_width=cfg.sample_width),
                pyaudio.paContinue,
            )

        self._input_stream = pa.open(
            format=cfg.format,
            channels=cfg.xvf3800_hardware_channels,
            rate=cfg.playback_hardware_rate,
            input=True,
            output=True,
            frames_per_buffer=cfg.frames_per_buffer,
            input_device_index=self._input_device_index,
            output_device_index=self._output_device_index,
            stream_callback=_callback,
            start=False,
        )
        self._output_stream = self._input_stream
        self._input_stream.start_stream()

    def play_async(self, pcm_data: bytes) -> threading.Thread:
        thread = threading.Thread(target=self.play, args=(pcm_data,), daemon=True)
        thread.start()
        return thread

    def start_input_stream(self) -> None:
        """Start mic capture. Delivered chunks are pulled via ``receive_capture``."""
        if self._teardown_failed:
            raise RuntimeError("Audio teardown failed; restart the process")
        if self._input_stream is not None:
            return
        if self._same_device():
            # Playback may have opened an output-only stream before capture.
            self.stop_output_stream()

        loop = asyncio.get_running_loop()

        def _schedule(callback: Callable[[], None]) -> None:
            loop.call_soon_threadsafe(callback)

        bridge = CaptureBridge(schedule=_schedule)
        self._capture_bridge = bridge
        with self._health_lock:
            self._capture_started_ns = time.monotonic_ns()
            self._last_capture_ns = None
            self._last_delivery_capture_ns = None

        if self._same_device():
            try:
                self._start_full_duplex(bridge)
            except Exception as primary:
                try:
                    self.stop_input_stream()
                except Exception as cleanup:
                    primary.add_note("Capture cleanup also failed")
                    raise primary from cleanup
                raise
            return

        pa = self._ensure_initialized()
        cfg = self.config

        def _callback(
            in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[None, int]:
            reservation = bridge.reserve()
            self._observe_callback_status(_status)
            if in_data:
                self._record_conversation_input(in_data, reservation.captured_at_ns)
                result = bridge.publish(
                    data=in_data,
                    format=self._capture_format,
                    reservation=reservation,
                    playback_active=self._playback_audible(),
                    cue_overlap=self._cues.pending or self._cues.tail_active(),
                )
                self._observe_capture_publish(result, reservation.captured_at_ns)
            return (None, pyaudio.paContinue)

        try:
            self._input_stream = pa.open(
                format=cfg.format,
                channels=cfg.channels,
                rate=cfg.input_sample_rate,
                input=True,
                frames_per_buffer=cfg.frames_per_buffer,
                input_device_index=self._input_device_index,
                stream_callback=_callback,
                start=False,
            )
            self._input_stream.start_stream()
        except Exception as primary:
            try:
                self.stop_input_stream()
            except Exception as cleanup:
                primary.add_note("Capture cleanup also failed")
                raise primary from cleanup
            raise

    async def receive_capture(self) -> CapturedAudio:
        """Receive the oldest retained capture chunk. Raises ``CaptureBridgeClosed``
        once a closed bridge has delivered every pending frame."""
        assert self._capture_bridge is not None
        captured = await self._capture_bridge.receive()
        age_ms = max(0.0, (time.monotonic_ns() - captured.chunk.captured_at_ns) / 1_000_000)
        with self._health_lock:
            self._health_counts["capture_delivered"] += 1
            self._last_delivery_capture_ns = captured.chunk.captured_at_ns
            self._delivery_age_ms = age_ms
            self._max_delivery_age_ms = max(self._max_delivery_age_ms, age_ms)
            if age_ms > MAX_CAPTURE_AGE_MS:
                self._last_audio_fault_ns = time.monotonic_ns()
        return captured

    async def play_opening_cue(self, *, timeout: float) -> None:
        """Acknowledge local wake; capture continues with overlap tagged for filtering."""
        await self._play_cue(self._opening_cue_pcm, opening=True, timeout=timeout)

    async def play_closing_cue(self, *, timeout: float) -> None:
        """Play the falling cue on the selected output while capture is still open."""
        await self._play_cue(self._closing_cue_pcm, opening=False, timeout=timeout)

    async def _play_cue(self, pcm: bytes, *, opening: bool, timeout: float) -> None:
        """Return when the output callback after the final cue sample runs.

        Requires started capture. Capture overlapping cue output is tagged.
        Cancellation and timeout leave no cue pending; stopping
        the stream fails the wait.
        """
        if self._input_stream is None or self._capture_bridge is None:
            raise RuntimeError("capture must be started before playing a listening cue")
        fmt = self._playback_format
        if fmt.channels != 1 or fmt.sample_width != 2:
            raise RuntimeError("listening cues require mono PCM16 playback")
        # A separate output stream self-completes when idle; keep a fresh one
        # alive until the armed cue's first callback.
        with self._playback_meta_lock:
            self._play_last_enqueue = time.time()
        self._ensure_output_stream()
        future = self._cues.start(pcm, asyncio.get_running_loop(), opening=opening)
        try:
            async with asyncio.timeout(timeout):
                await future
        except TimeoutError:
            self._cues.cancel()
            raise TimeoutError(f"listening cue was not rendered within {timeout:g}s") from None
        except BaseException:
            self._cues.cancel()
            raise

    def stop_input_stream(self) -> None:
        self._cues.abort(RuntimeError("capture stopped before the listening cue completed"))
        if self._input_stream is None and self._unsafe_streams:
            assert self._teardown_error is not None
            raise self._teardown_error
        if self._input_stream is not None:
            stream = self._input_stream
            self._close_owned_stream(stream)
            if self._output_stream is stream:
                self._output_stream = None
            self._input_stream = None
        if self._capture_bridge is not None:
            self._capture_bridge.close()
            self._capture_bridge = None

    def start_output_stream(self, callback: Callable[[], bytes | None]) -> None:
        if self._teardown_failed:
            raise RuntimeError("Audio teardown failed; restart the process")
        if self._output_stream is not None:
            return

        pa = self._ensure_initialized()
        cfg = self.config

        def _callback(
            _in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[bytes, int]:
            self._observe_callback_status(_status)
            data = callback()
            if data is None:
                return (b"", pyaudio.paComplete)
            self._record_conversation_output(data, _time_info)
            return (data, pyaudio.paContinue)

        self._output_stream = pa.open(
            format=cfg.format,
            channels=cfg.channels,
            rate=cfg.playback_hardware_rate,
            output=True,
            frames_per_buffer=cfg.frames_per_buffer,
            output_device_index=self._output_device_index,
            stream_callback=_callback,
        )
        self._output_stream.start_stream()

    def stop_output_stream(self) -> None:
        if self._output_stream is not None:
            if self._output_stream is self._input_stream:
                self.stop_input_stream()
            else:
                self._cues.abort(RuntimeError("output stopped before the listening cue completed"))
                self._close_owned_stream(self._output_stream)
                self._output_stream = None

    def __enter__(self) -> AudioHAL:
        self._ensure_initialized()
        return self

    def __exit__(self, *args: object) -> None:
        self.shutdown()
