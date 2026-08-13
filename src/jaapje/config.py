"""Immutable, side-effect-free configuration value objects.

Ported from aec-jaapje's ``aec_poc/config.py`` — only the two dataclasses
the transplanted core modules (``xvf.py``, ``audio.py``'s ``PlaybackSpeechGate``)
depend on, not the whole app-config-assembly module (jaapje keeps its own
argparse wiring in ``__main__.py`` rather than porting ``config_from_namespace``
and its CLI-values Protocol). ``xvf_host_path``'s default is jaapje-specific:
jaapje's binary lives at a flat ``tools/xvf3800/xvf_host``, not aec-jaapje's
nested ``tools/xvf3800/host_control/rpi_64bit/xvf_host``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

CAPTURE_FRAME_MS = 40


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
