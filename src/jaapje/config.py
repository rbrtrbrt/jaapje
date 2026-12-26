"""Immutable, side-effect-free configuration value objects.

Audio configuration retains the measured frame/gate and pinned-hardware defaults.
Content configuration keeps private instance state on an explicitly configured SSD
and separate from the administrator's read-only music library. CLI/environment
composition belongs to ``__main__.py``; these objects perform no filesystem I/O.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

CAPTURE_FRAME_MS = 40
JAAPJE_VOICE = "en-us-tova"
TROUW_VOICE = "Kore"
NRC_VOICE = "Sulafat"


class ConfigurationError(ValueError):
    """A user-correctable configuration error."""


def _nonempty(value: str, option: str) -> str:
    if not value.strip():
        raise ConfigurationError(f"{option} must not be empty")
    return value


def _positive(value: int, option: str) -> int:
    if (
        not isinstance(value, int)  # pyright: ignore[reportUnnecessaryIsInstance]
        or isinstance(value, bool)
        or value <= 0
    ):
        raise ConfigurationError(f"{option} must be positive")
    return value


def _aligned(value: int, option: str) -> int:
    _positive(value, option)
    if value % CAPTURE_FRAME_MS:
        raise ConfigurationError(
            f"{option} must be an exact multiple of {CAPTURE_FRAME_MS} ms"
        )
    return value


@dataclass(frozen=True)
class GateConfig:
    enabled: bool = True
    threshold_dbfs: float = -26.0
    window_ms: int = 600
    min_active_ms: int = 280
    preroll_ms: int = 800
    frame_ms: int = CAPTURE_FRAME_MS

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError("--barge-in-gate must be a boolean")
        if self.frame_ms != CAPTURE_FRAME_MS:
            raise ConfigurationError(
                f"gate frame duration must remain {CAPTURE_FRAME_MS} ms"
            )
        if isinstance(self.threshold_dbfs, bool) or not isinstance(
            self.threshold_dbfs,
            (int, float),  # pyright: ignore[reportUnnecessaryIsInstance]
        ):
            raise ConfigurationError("--gate-threshold-dbfs must be a number")
        if not math.isfinite(self.threshold_dbfs):
            raise ConfigurationError("--gate-threshold-dbfs must be finite")
        if not -120.0 <= self.threshold_dbfs <= 0.0:
            raise ConfigurationError(
                "--gate-threshold-dbfs must be between -120 and 0 dBFS"
            )
        _aligned(self.min_active_ms, "--gate-min-active-ms")
        _aligned(self.window_ms, "--gate-window-ms")
        _aligned(self.preroll_ms, "--gate-preroll-ms")
        if not self.min_active_ms <= self.window_ms <= self.preroll_ms:
            raise ConfigurationError(
                "gate timing must satisfy active <= window <= preroll"
            )


@dataclass(frozen=True)
class HardwareConfig:
    device_name: str = "XVF3800"
    list_devices: bool = False
    xvf_host_path: Path = Path("tools/xvf3800/xvf_host")

    def __post_init__(self) -> None:
        _nonempty(self.device_name, "--device-name")
        if not isinstance(self.list_devices, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError("--list-devices must be a boolean")
        if not str(self.xvf_host_path):
            raise ConfigurationError("--xvf-host-path must not be empty")


@dataclass(frozen=True)
class ContentConfig:
    data_dir: Path
    storage_mount: Path
    music_root: Path
    pl_data_dir: Path | None = None
    music_state_dir: Path | None = None
    music_device_name: str = "USB Composite Device"
    tts_authorized: bool = False
    cache_cap_percent: float = 80.0

    def __post_init__(self) -> None:
        provider = self.pl_data_dir or self.data_dir / "passend-lezen"
        music_state = self.music_state_dir or self.data_dir / "music"
        paths = (self.storage_mount, self.data_dir, self.music_root, provider, music_state)
        for path in paths:
            if not path.is_absolute() or ".." in path.parts:
                raise ConfigurationError("content paths must be absolute without '..'")
        if self.data_dir == self.storage_mount or not self.data_dir.is_relative_to(
            self.storage_mount
        ):
            raise ConfigurationError("content data directory must be inside the SSD mount")
        for path in (provider, music_state):
            if path == self.data_dir or not path.is_relative_to(self.data_dir):
                raise ConfigurationError("private content state must stay inside its instance")
        if self.music_root.is_relative_to(self.data_dir) or self.data_dir.is_relative_to(
            self.music_root
        ):
            raise ConfigurationError("music library must not overlap writable instance state")
        if (
            isinstance(self.cache_cap_percent, bool)
            or not math.isfinite(self.cache_cap_percent)
            or not 0 < self.cache_cap_percent <= 100
        ):
            raise ConfigurationError("content cache percentage must be finite and in (0, 100]")
        if not isinstance(self.tts_authorized, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError("external TTS authorization must be a boolean")
        _nonempty(self.music_device_name, "--music-device")
        object.__setattr__(self, "pl_data_dir", provider)
        object.__setattr__(self, "music_state_dir", music_state)
