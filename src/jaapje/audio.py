"""PyAudio-based Hardware Abstraction Layer for audio I/O."""

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import pyaudio

CHANNELS = 1
INPUT_SAMPLE_RATE = 48000  # Mic input rate
OUTPUT_SAMPLE_RATE = 24000  # Gemini audio output rate
SAMPLE_WIDTH = 2
FRAMES_PER_BUFFER = 1024
FORMAT = pyaudio.paInt16


@dataclass
class AudioConfig:
    channels: int = CHANNELS
    input_sample_rate: int = INPUT_SAMPLE_RATE
    output_sample_rate: int = OUTPUT_SAMPLE_RATE
    sample_width: int = SAMPLE_WIDTH
    frames_per_buffer: int = FRAMES_PER_BUFFER
    format: int = FORMAT


class AudioHAL:
    """Cross-platform audio capture and playback via PyAudio."""

    def __init__(self, config: AudioConfig | None = None) -> None:
        self.config = config or AudioConfig()
        self._pa: pyaudio.PyAudio | None = None
        self._input_stream: pyaudio.Stream | None = None
        self._output_stream: pyaudio.Stream | None = None
        self._play_buffer: bytearray = bytearray()
        self._play_buffer_lock = threading.Lock()
        self._play_idle_timeout: float = 0.5
        self._play_last_enqueue: float = 0.0
        self._input_device_index: int | None = None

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
        if self._input_stream is not None:
            self._input_stream.stop_stream()
            self._input_stream.close()
            self._input_stream = None
        if self._output_stream is not None:
            self._output_stream.stop_stream()
            self._output_stream.close()
            self._output_stream = None

    def set_input_device(self, device_index: int | None) -> None:
        """Set a specific input device by index. None = default."""
        self._input_device_index = device_index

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
            rate=cfg.output_sample_rate,
            output=True,
            frames_per_buffer=cfg.frames_per_buffer,
        )

        stream.write(pcm_data)
        stream.stop_stream()
        stream.close()

    def enqueue_audio(self, pcm_data: bytes) -> None:
        with self._play_buffer_lock:
            self._play_buffer.extend(pcm_data)
            self._play_last_enqueue = time.time()
        self._ensure_output_stream()

    def clear_playback(self) -> None:
        with self._play_buffer_lock:
            self._play_buffer.clear()

    def flush_audio(self, timeout: float = 2.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._play_buffer_lock:
                if len(self._play_buffer) == 0 and self._output_stream is None:
                    return
            time.sleep(0.05)
        self.stop_output_stream()

    def _ensure_output_stream(self) -> None:
        if self._output_stream is not None:
            return

        pa = self._ensure_initialized()
        cfg = self.config
        chunk_size = cfg.frames_per_buffer * cfg.sample_width * cfg.channels
        silence = b"\x00" * chunk_size

        def _callback(
            _in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[bytes, int]:
            nonlocal chunk_size, silence
            with self._play_buffer_lock:
                if len(self._play_buffer) >= chunk_size:
                    data = bytes(self._play_buffer[:chunk_size])
                    del self._play_buffer[:chunk_size]
                    return (data, pyaudio.paContinue)

                if len(self._play_buffer) > 0:
                    padded = bytes(self._play_buffer) + silence[len(self._play_buffer) :]
                    self._play_buffer.clear()
                    return (padded, pyaudio.paContinue)

                elapsed = time.time() - self._play_last_enqueue
                if elapsed > self._play_idle_timeout:
                    self._output_stream = None
                    return (silence, pyaudio.paComplete)

            return (silence, pyaudio.paContinue)

        self._output_stream = pa.open(
            format=cfg.format,
            channels=cfg.channels,
            rate=cfg.output_sample_rate,
            output=True,
            frames_per_buffer=cfg.frames_per_buffer,
            stream_callback=_callback,
        )
        self._output_stream.start_stream()

    def play_async(self, pcm_data: bytes) -> threading.Thread:
        thread = threading.Thread(target=self.play, args=(pcm_data,), daemon=True)
        thread.start()
        return thread

    def start_input_stream(self, callback: Callable[[bytes], None]) -> None:
        if self._input_stream is not None:
            return

        pa = self._ensure_initialized()
        cfg = self.config

        def _callback(
            in_data: bytes | None,
            _frame_count: int,
            _time_info: Mapping[str, float],
            _status: int,
        ) -> tuple[None, int]:
            if in_data:
                callback(in_data)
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

    def stop_input_stream(self) -> None:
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
            rate=cfg.output_sample_rate,
            output=True,
            frames_per_buffer=cfg.frames_per_buffer,
            stream_callback=_callback,
        )
        self._output_stream.start_stream()

    def stop_output_stream(self) -> None:
        if self._output_stream is not None:
            self._output_stream.stop_stream()
            self._output_stream.close()
            self._output_stream = None

    def __enter__(self) -> "AudioHAL":
        self._ensure_initialized()
        return self

    def __exit__(self, *args: object) -> None:
        self.shutdown()
