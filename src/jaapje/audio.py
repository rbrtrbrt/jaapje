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
from dataclasses import dataclass
from typing import Any

import pyaudio

from .capture import CaptureBridge, CapturedAudio
from .config import GateConfig
from .domain import PCMFormat
from .playback import InterruptiblePCMBuffer, PlaybackActivity

logger = logging.getLogger(__name__)

CHANNELS = 1
XVF3800_HARDWARE_CHANNELS = 2
INPUT_SAMPLE_RATE = 16000  # Respeaker mic supports 16kHz (or 48kHz with alt firmware)
GEMINI_OUTPUT_RATE = 24000  # Gemini Live native output rate (always 24kHz)
PLAYBACK_HARDWARE_RATE = 16000  # Respeaker speaker output is 16kHz
SAMPLE_WIDTH = 2
FRAMES_PER_BUFFER = 1024
FORMAT = pyaudio.paInt16

MAX_PLAYBACK_SECONDS = 30
"""Playback ring-buffer bound (matches aec-jaapje's default --max-playback-ms).

Not exposed via CLI — jaapje's prior ad hoc bytearray buffer had no bound at
all, so this is generous on purpose: large enough that a real Gemini
response never truncates against it, just finite so InterruptiblePCMBuffer
has a capacity to enforce.
"""

PLAY_IDLE_TIMEOUT_SECONDS = 0.5
"""How long the separate (non-full-duplex) output stream may sit empty
before self-terminating, matching jaapje's prior on-demand stream lifecycle."""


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


class PlaybackSpeechGate:
    """Suppress short residual-echo bursts while retaining real barge-in.

    The gate is active only while physical playback is active. It keeps a
    pre-roll and opens after enough energetic 40 ms frames occur in a sliding
    window. Before opening it emits equal-duration silence, keeping Gemini's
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
        self._preroll: deque[bytes] = deque(maxlen=self.preroll_frames)
        self._open = False
        self._confirmation_latency_ms = 0.0

    def reset(self) -> None:
        self._activity.clear()
        self._preroll.clear()
        self._open = False
        self._confirmation_latency_ms = 0.0

    def process(self, pcm: bytes, *, playback_active: bool) -> list[bytes]:
        if not playback_active:
            self.reset()
            return [pcm]
        if self._open:
            return [pcm]

        self._preroll.append(pcm)
        active = pcm16_rms_dbfs(pcm) >= self.threshold_dbfs
        self._activity.append(active)
        if sum(self._activity) >= self.required_frames:
            self._open = True
            first_active = next(
                index for index, frame_active in enumerate(self._activity) if frame_active
            )
            self._confirmation_latency_ms = (
                len(self._activity) - first_active
            ) * self.frame_ms
            buffered = list(self._preroll)
            self._preroll.clear()
            return buffered
        return [bytes(len(pcm))]

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def confirmation_latency_ms(self) -> float:
        """Callback-frame time from first qualifying frame through opening."""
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


def _close_stream(stream: pyaudio.Stream) -> None:
    """Stop and close a PyAudio stream, tolerating errors from an already-stopped one.

    PortAudio/ALSA can stop a callback-mode stream on its own (e.g. after
    the callback returns ``paComplete``) without updating PyAudio's own
    ``_is_running`` flag, so a subsequent ``stop_stream()`` can still reach
    the C layer and raise there (seen live as an ``AssertionError`` from
    ``pa.stop_stream()`` during shutdown). Shutdown only needs the stream
    released, not a clean stop, so this logs and moves on instead of
    propagating.
    """
    try:
        stream.stop_stream()
        stream.close()
    except Exception:
        logger.warning("Fout bij sluiten audiostream tijdens shutdown", exc_info=True)


class AudioHAL:
    """Cross-platform audio capture and playback via PyAudio."""

    def __init__(self, config: AudioConfig | None = None) -> None:
        self.config = config or AudioConfig()
        self._pa: pyaudio.PyAudio | None = None
        self._input_stream: pyaudio.Stream | None = None
        self._output_stream: pyaudio.Stream | None = None
        self._input_device_index: int | None = None
        self._output_device_index: int | None = None

        cfg = self.config
        self._playback_format = PCMFormat(
            sample_rate=cfg.playback_hardware_rate,
            channels=cfg.channels,
            sample_width=cfg.sample_width,
        )
        self._playback = InterruptiblePCMBuffer(
            format=self._playback_format,
            capacity_bytes=self._playback_format.sample_rate
            * self._playback_format.frame_bytes
            * MAX_PLAYBACK_SECONDS,
        )
        self._playback_activity = PlaybackActivity()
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

    def is_playing(self) -> bool:
        return self._playback.snapshot().queued_bytes > 0

    def seconds_since_playback_start(self) -> float | None:
        """Seconds since the current (or most recently ended) playback burst
        began, or None if nothing has played yet. See ``_playback_state``."""
        _, elapsed = self._playback_state()
        return elapsed

    def _playback_state(self) -> tuple[bool, float | None]:
        """Atomic snapshot of (is_playing, seconds since the current burst started).

        A single locked read of the burst-start timestamp, composed with a
        buffer snapshot, so the two stay coherent with each other.
        """
        playing = self._playback.snapshot().queued_bytes > 0
        with self._playback_meta_lock:
            started_at = self._playback_started_at
        if started_at is None:
            return playing, None
        return playing, time.time() - started_at

    def _same_device(self) -> bool:
        """True when input and output share the same physical device (requires full-duplex)."""
        return (
            self._input_device_index is not None
            and self._output_device_index is not None
            and self._input_device_index == self._output_device_index
        )

    def _ensure_initialized(self) -> pyaudio.PyAudio:
        if self._pa is None:
            self._pa = pyaudio.PyAudio()
        return self._pa

    def shutdown(self) -> None:
        self._stop_all()
        if self._pa is not None:
            self._pa.terminate()
            self._pa = None

    def _stop_all(self) -> None:
        if self._output_stream is not None:
            _close_stream(self._output_stream)
            self._output_stream = None
        if self._input_stream is not None:
            _close_stream(self._input_stream)
            self._input_stream = None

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
        pa = self._ensure_initialized()
        cfg = self.config

        stream = pa.open(
            format=cfg.format,
            channels=cfg.channels,
            rate=cfg.input_sample_rate,
            input=True,
            frames_per_buffer=cfg.frames_per_buffer,
            input_device_index=self._input_device_index,
        )

        frames: list[bytes] = []
        deadline = time.time() + duration

        while time.time() < deadline:
            data = stream.read(cfg.frames_per_buffer, exception_on_overflow=False)
            frames.append(data)

        stream.stop_stream()
        stream.close()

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
        if self._playback.snapshot().queued_bytes == 0:
            # §8 E2 — the buffer was empty, so this is the start of a new
            # playback burst (silence -> audio), the moment the blanking
            # window measures from.
            with self._playback_meta_lock:
                self._playback_started_at = time.time()
        self._playback.append(resampled)
        with self._playback_meta_lock:
            self._play_last_enqueue = time.time()
        self._ensure_output_stream()

    def clear_playback(self) -> None:
        self._playback.interrupt()
        self._resampler.reset()
        with self._playback_meta_lock:
            self._playback_started_at = None

    def finish_turn(self) -> None:
        self._playback.finish_turn()
        self._resampler.reset()

    def flush_audio(self, timeout: float = 2.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._playback.snapshot().queued_bytes == 0:
                return
            time.sleep(0.05)

    def _ensure_output_stream(self) -> None:
        if self._output_stream is not None:
            return

        pa = self._ensure_initialized()
        cfg = self.config
        chunk_size = cfg.frames_per_buffer * cfg.sample_width * cfg.channels

        def _callback(
            _in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[bytes, int]:
            render = self._playback.render(chunk_size)
            self._playback_activity.observe(render)
            if self._playback.snapshot().queued_bytes == 0:
                with self._playback_meta_lock:
                    last_enqueue = self._play_last_enqueue
                if time.time() - last_enqueue > PLAY_IDLE_TIMEOUT_SECONDS:
                    self._output_stream = None
                    return (render.data, pyaudio.paComplete)
            return (render.data, pyaudio.paContinue)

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

    def _start_full_duplex(self) -> None:
        """Open a single full-duplex stream when input and output share the same device."""
        pa = self._ensure_initialized()
        cfg = self.config
        mono_chunk_size = cfg.frames_per_buffer * cfg.sample_width * cfg.channels

        def _callback(
            in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[bytes, int]:
            assert self._capture_bridge is not None
            # Reserve sequence/timestamp immediately on entry, before any
            # processing — see capture.py's CaptureBridge.reserve().
            reservation = self._capture_bridge.reserve()

            # Output: queued data is mono; hardware stream is stereo.
            render = self._playback.render(mono_chunk_size)
            self._playback_activity.observe(render)
            mono = render.data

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
                self._capture_bridge.publish(
                    data=near,
                    format=self._capture_format,
                    reservation=reservation,
                    playback_active=self._playback_activity.is_active(),
                )

            return (
                mono_pcm16_to_stereo(mono, output_sample_width=cfg.sample_width),
                pyaudio.paContinue,
            )

        self._output_stream = pa.open(
            format=cfg.format,
            channels=cfg.xvf3800_hardware_channels,
            rate=cfg.playback_hardware_rate,
            input=True,
            output=True,
            frames_per_buffer=cfg.frames_per_buffer,
            input_device_index=self._input_device_index,
            output_device_index=self._output_device_index,
            stream_callback=_callback,
        )
        self._output_stream.start_stream()

    def play_async(self, pcm_data: bytes) -> threading.Thread:
        thread = threading.Thread(target=self.play, args=(pcm_data,), daemon=True)
        thread.start()
        return thread

    def start_input_stream(self) -> None:
        """Start mic capture. Delivered chunks are pulled via ``receive_capture``."""
        if self._input_stream is not None or self._output_stream is not None:
            return

        loop = asyncio.get_running_loop()

        def _schedule(callback: Callable[[], None]) -> None:
            loop.call_soon_threadsafe(callback)

        self._capture_bridge = CaptureBridge(schedule=_schedule)

        if self._same_device():
            self._start_full_duplex()
            return

        pa = self._ensure_initialized()
        cfg = self.config

        def _callback(
            in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[None, int]:
            assert self._capture_bridge is not None
            reservation = self._capture_bridge.reserve()
            if in_data:
                # Separate input/output devices can't self-echo, so there's
                # nothing to gate here — always publish, unlike the
                # full-duplex callback.
                self._capture_bridge.publish(
                    data=in_data,
                    format=self._capture_format,
                    reservation=reservation,
                    playback_active=self.is_playing(),
                )
            return (None, pyaudio.paContinue)

        self._input_stream = pa.open(
            format=cfg.format,
            channels=cfg.channels,
            rate=cfg.input_sample_rate,
            input=True,
            frames_per_buffer=cfg.frames_per_buffer,
            input_device_index=self._input_device_index,
            stream_callback=_callback,
        )
        self._input_stream.start_stream()

    async def receive_capture(self) -> CapturedAudio:
        """Receive the oldest retained capture chunk. Raises ``CaptureBridgeClosed``
        once a closed bridge has delivered every pending frame."""
        assert self._capture_bridge is not None
        return await self._capture_bridge.receive()

    def stop_input_stream(self) -> None:
        if self._capture_bridge is not None:
            self._capture_bridge.close()
            self._capture_bridge = None
        if self._same_device():
            return  # Full-duplex stream stops via stop_output_stream
        if self._input_stream is not None:
            self._input_stream.stop_stream()
            self._input_stream.close()
            self._input_stream = None

    def start_output_stream(self, callback: Callable[[], bytes | None]) -> None:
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
            data = callback()
            if data is None:
                return (b"", pyaudio.paComplete)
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
            self._output_stream.stop_stream()
            self._output_stream.close()
            self._output_stream = None

    def __enter__(self) -> AudioHAL:
        self._ensure_initialized()
        return self

    def __exit__(self, *args: object) -> None:
        self.shutdown()
