"""PyAudio-based Hardware Abstraction Layer for audio I/O."""

import asyncio
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import pyaudio

from .aec import StreamingEchoCanceller
from .barge_in import BargeInPolicy, BargeInRung
from .capture import CaptureBridge, CapturedAudio
from .domain import PCMFormat
from .playback import InterruptiblePCMBuffer, PlaybackActivity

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


def downsample_24k_to_16k(data: bytes) -> bytes:
    """Downsample 16-bit mono PCM from 24kHz to 16kHz (3:2 ratio).

    For every 3 input samples, produces 2 output samples using linear interpolation.
    Output[0] = Input[0], Output[1] = (Input[1] + Input[2]) / 2.
    """
    if not data:
        return data
    result = bytearray()
    # Process 3 samples (6 bytes) at a time, producing 2 samples (4 bytes)
    for i in range(0, len(data) - 4, 6):
        lo0 = data[i]
        hi0 = data[i + 1]
        lo1 = data[i + 2]
        hi1 = data[i + 3]
        lo2 = data[i + 4]
        hi2 = data[i + 5]
        # Output sample 0 = input sample 0
        result.append(lo0)
        result.append(hi0)
        # Output sample 1 = (input1 + input2) / 2
        s1 = hi1 << 8 | lo1
        if s1 >= 0x8000:
            s1 -= 0x10000
        s2 = hi2 << 8 | lo2
        if s2 >= 0x8000:
            s2 -= 0x10000
        avg = (s1 + s2) >> 1
        if avg < 0:
            avg += 0x10000
        result.append(avg & 0xFF)
        result.append((avg >> 8) & 0xFF)
    return bytes(result)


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
    """Extract one channel from interleaved 16-bit PCM."""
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
    """Duplicate 16-bit mono PCM into stereo PCM for XVF3800 hardware playback."""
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


class AudioHAL:
    """Cross-platform audio capture and playback via PyAudio."""

    def __init__(
        self,
        config: AudioConfig | None = None,
        barge_in_policy: BargeInPolicy | None = None,
        software_aec: StreamingEchoCanceller | None = None,
    ) -> None:
        self.config = config or AudioConfig()
        # TURN_GATED (today's behaviour) is the default so that constructing an
        # AudioHAL without an explicit policy can never silently start allowing
        # self-interrupts — see spike-22-aec-plan.md §1.3.
        self.barge_in_policy = barge_in_policy or BargeInPolicy(rung=BargeInRung.TURN_GATED)
        # None (the default) leaves the full-duplex callback's forwarded mic
        # audio untouched — software AEC is opt-in via --software-aec.
        self.software_aec = software_aec
        self._pa: pyaudio.PyAudio | None = None
        self._input_stream: pyaudio.Stream | None = None
        self._output_stream: pyaudio.Stream | None = None
        self._input_device_index: int | None = None
        self._output_device_index: int | None = None
        self._model_speaking: bool = False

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

        self._capture_format = PCMFormat(
            sample_rate=cfg.input_sample_rate,
            channels=1,
            sample_width=cfg.sample_width,
        )
        self._capture_bridge: CaptureBridge | None = None

    def set_model_speaking(self, speaking: bool) -> None:
        self._model_speaking = speaking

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
            self._output_stream.stop_stream()
            self._output_stream.close()
            self._output_stream = None
        if self._input_stream is not None:
            self._input_stream.stop_stream()
            self._input_stream.close()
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

    def enqueue_audio(self, pcm_data: bytes) -> None:
        if self._playback.snapshot().queued_bytes == 0:
            # §8 E2 — the buffer was empty, so this is the start of a new
            # playback burst (silence -> audio), the moment the blanking
            # window measures from.
            with self._playback_meta_lock:
                self._playback_started_at = time.time()
        self._playback.append(pcm_data)
        with self._playback_meta_lock:
            self._play_last_enqueue = time.time()
        self._ensure_output_stream()

    def clear_playback(self) -> None:
        self._playback.interrupt()
        with self._playback_meta_lock:
            self._playback_started_at = None

    def finish_turn(self) -> None:
        self._playback.finish_turn()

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

            playing, seconds_since_playback_start = self._playback_state()

            # Output: queued data is mono; hardware stream is stereo. Render
            # here (rather than at return time) because software AEC's "far"
            # reference is this exact mono chunk — the PCM about to hit the
            # speaker this callback, before mono_to_stereo.
            render = self._playback.render(mono_chunk_size)
            self._playback_activity.observe(render)
            mono = render.data

            # The XVF3800 USB firmware exposes two processed input channels:
            # channel 0 = conference, channel 1 = ASR. Gemini should receive ASR.
            if in_data and self.barge_in_policy.should_forward_mic_audio(
                is_playing=playing,
                model_speaking=self._model_speaking,
                seconds_since_playback_start=seconds_since_playback_start,
            ):
                near = select_pcm_channel(
                    in_data, channel_index=1, channels=cfg.xvf3800_hardware_channels
                )
                if self.software_aec is not None:
                    near = self.software_aec.process(near, mono)
                self._capture_bridge.publish(
                    data=near,
                    format=self._capture_format,
                    reservation=reservation,
                    playback_active=playing,
                )

            return (mono_to_stereo(mono), pyaudio.paContinue)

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
