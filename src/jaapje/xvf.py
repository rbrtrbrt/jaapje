"""Read-only, fail-closed control-plane validation for the XVF3800."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .config import HardwareConfig
from .domain import PCMFormat

PINNED_XVF_HOST_REVISION = "e4c2073e1470180746580a6ba5468c9bf45026e1"
PINNED_XVF_HOST_SHA256 = (
    "63f89c6672c0d89bc82d8182cb36013ac3619288780f315a2e0373fb3ed771f2"
)
SUPPORTED_FIRMWARE = (2, 0, 9)
MINIMUM_COMMAND_INTERVAL_SECONDS = 0.2
COMMAND_TIMEOUT_SECONDS = 5.0
CONVERGENCE_WARMUP_SECONDS = 5.0
CONVERGENCE_DEADLINE_SECONDS = 15.0


class XVFPreflightError(RuntimeError):
    """The device cannot safely enter normal operation."""


@dataclass(frozen=True)
class CommandResult:
    stdout: str
    stderr: str
    returncode: int


class CommandRunner(Protocol):
    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float,
    ) -> CommandResult: ...


class ConvergenceControl(Protocol):
    executable: Path

    def read_convergence(self) -> bool: ...

    def remediation_command(
        self, command: str, values: tuple[int, ...]
    ) -> str: ...


def run_command(
    argv: Sequence[str], *, cwd: Path, timeout: float
) -> CommandResult:
    completed = subprocess.run(
        list(argv),
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return CommandResult(
        stdout=completed.stdout,
        stderr=completed.stderr,
        returncode=completed.returncode,
    )


@dataclass(frozen=True)
class SettingReport:
    command: str
    values: tuple[int, ...]


@dataclass(frozen=True)
class HardwareReport:
    executable: Path
    host_tool_revision: str
    host_tool_sha256: str
    firmware: tuple[int, int, int]
    settings: tuple[SettingReport, ...]
    diagnostics: tuple[SettingReport, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "executable": str(self.executable),
            "host_tool_revision": self.host_tool_revision,
            "host_tool_sha256": self.host_tool_sha256,
            "firmware": ".".join(str(value) for value in self.firmware),
            "validated_settings": {
                setting.command: list(setting.values) for setting in self.settings
            },
            "diagnostic_settings": {
                setting.command: list(setting.values)
                for setting in self.diagnostics
            },
        }


@dataclass(frozen=True)
class AudioEndpointReport:
    capture_device_index: int
    capture_device_name: str
    capture_device_channels: int
    capture_format: PCMFormat
    capture_source_channel: int
    playback_device_index: int
    playback_device_name: str
    playback_device_channels: int
    playback_format: PCMFormat
    playback_reference_channel: int

    def as_dict(self) -> dict[str, object]:
        return {
            "capture": {
                "device_index": self.capture_device_index,
                "device_name": self.capture_device_name,
                "device_channels": self.capture_device_channels,
                "sample_rate": self.capture_format.sample_rate,
                "channels_sent": self.capture_format.channels,
                "sample_width_bytes": self.capture_format.sample_width,
                "source_channel": self.capture_source_channel,
            },
            "playback": {
                "device_index": self.playback_device_index,
                "device_name": self.playback_device_name,
                "device_channels": self.playback_device_channels,
                "sample_rate": self.playback_format.sample_rate,
                "channels_sent": self.playback_format.channels,
                "sample_width_bytes": self.playback_format.sample_width,
                "aec_reference_channel": self.playback_reference_channel,
            },
        }


@dataclass(frozen=True)
class _RequiredSetting:
    command: str
    expected: tuple[int, ...]


_REQUIRED_SETTINGS = (
    _RequiredSetting("I2S_DAC_DSP_ENABLE", (0,)),
    _RequiredSetting("SHF_BYPASS", (0,)),
    _RequiredSetting("PP_ECHOONOFF", (1,)),
    _RequiredSetting("AEC_ASROUTONOFF", (1,)),
    _RequiredSetting("AUDIO_MGR_OP_R", (7, 3)),
)
_DIAGNOSTIC_SETTINGS = (
    "AUDIO_MGR_SYS_DELAY",
    "PP_DTSENSITIVE",
    "AUDIO_MGR_MIC_GAIN",
    "AUDIO_MGR_REF_GAIN",
    "USB_BIT_DEPTH",
)
_WRITE_COMMANDS = frozenset(
    {
        "SAVE_CONFIGURATION",
        "CLEAR_CONFIGURATION",
        "REBOOT",
        "AEC_RESET_MIN_IDLE_TIME",
        "AUDIO_MGR_RESET_MIN_IDLE_TIME",
    }
)


def parse_values(command: str, stdout: str) -> tuple[int, ...]:
    """Parse one successful real host-tool read, ignoring its device banner."""
    matching: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped and stripped.split(maxsplit=1)[0] == command:
            matching.append(stripped)
    if len(matching) != 1:
        raise ValueError(f"expected exactly one {command} result line")
    fields = matching[0].split()[1:]
    if not fields:
        raise ValueError(f"{command} result contains no values")
    values: list[int] = []
    for field in fields:
        symbolic = re.fullmatch(r"[^\[\]\s]+\[(-?\d+)\]", field)
        if symbolic is not None:
            values.append(int(symbolic.group(1)))
            continue
        try:
            values.append(int(field))
        except ValueError as exc:
            raise ValueError(f"{command} contains non-integer value {field!r}") from exc
    return tuple(values)


class XVFHostAdapter:
    """Serialized access to the qualified host tool; this adapter only reads."""

    def __init__(
        self,
        executable: Path,
        *,
        runner: CommandRunner = run_command,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        timeout_seconds: float = COMMAND_TIMEOUT_SECONDS,
        expected_sha256: str = PINNED_XVF_HOST_SHA256,
    ) -> None:
        self.executable = executable.resolve(strict=False)
        self._runner = runner
        self._monotonic = monotonic
        self._sleep = sleep
        self._timeout_seconds = timeout_seconds
        self._expected_sha256 = expected_sha256
        self._last_command_started: float | None = None
        self._lock = threading.Lock()

    def remediation_command(
        self, command: str, values: tuple[int, ...]
    ) -> str:
        executable = f"./{self.executable.name}"
        return (
            f"cd {shlex.quote(str(self.executable.parent))} && "
            + shlex.join([executable, command, *(str(value) for value in values)])
        )

    def _read_command(self, command: str) -> CommandResult:
        if command in _WRITE_COMMANDS:
            raise AssertionError(f"write command forbidden in preflight: {command}")
        with self._lock:
            if self._last_command_started is not None:
                remaining = (
                    MINIMUM_COMMAND_INTERVAL_SECONDS
                    - (self._monotonic() - self._last_command_started)
                )
                if remaining > 0:
                    self._sleep(remaining)
            self._last_command_started = self._monotonic()
            try:
                return self._runner(
                    (str(self.executable), command),
                    cwd=self.executable.parent,
                    timeout=self._timeout_seconds,
                )
            except subprocess.TimeoutExpired as exc:
                raise self._failure(
                    command,
                    actual="timeout",
                    expected="a successful read",
                    remediation=self.remediation_command(command, ()),
                ) from exc
            except PermissionError as exc:
                raise self._failure(
                    command,
                    actual="permission denied",
                    expected="a successful read",
                    remediation=(
                        "grant the service user access to the XVF3800 USB control "
                        f"interface, then run {self.remediation_command(command, ())}"
                    ),
                ) from exc
            except OSError as exc:
                raise self._failure(
                    command,
                    actual=f"OS error: {exc}",
                    expected="a successful read",
                    remediation=self.remediation_command(command, ()),
                ) from exc

    def _failure(
        self,
        setting: str,
        *,
        actual: str,
        expected: str,
        remediation: str,
    ) -> XVFPreflightError:
        return XVFPreflightError(
            f"XVF preflight failed: setting={setting}; actual={actual}; "
            f"expected={expected}; executable={self.executable}; "
            f"remediation={remediation}; no configuration write was attempted"
        )

    def _read_values(
        self,
        command: str,
        *,
        expected_description: str,
        remediation: str,
    ) -> tuple[int, ...]:
        result = self._read_command(command)
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            raise self._failure(
                command,
                actual=f"exit {result.returncode}: {detail}",
                expected=expected_description,
                remediation=remediation,
            )
        try:
            return parse_values(command, result.stdout)
        except ValueError as exc:
            raise self._failure(
                command,
                actual=f"malformed output: {exc}",
                expected=expected_description,
                remediation=remediation,
            ) from exc

    def validate_static(self) -> HardwareReport:
        if not self.executable.exists():
            raise self._failure(
                "xvf_host",
                actual="missing executable",
                expected=f"SHA-256 {self._expected_sha256}",
                remediation=(
                    "install the pinned host-control checkout at revision "
                    f"{PINNED_XVF_HOST_REVISION}"
                ),
            )
        if not self.executable.is_file() or not os.access(self.executable, os.X_OK):
            raise self._failure(
                "xvf_host",
                actual="not an executable file",
                expected=f"executable SHA-256 {self._expected_sha256}",
                remediation=f"chmod +x {shlex.quote(str(self.executable))}",
            )
        try:
            digest = hashlib.sha256(self.executable.read_bytes()).hexdigest()
        except PermissionError as exc:
            raise self._failure(
                "xvf_host",
                actual="permission denied while checksumming",
                expected=f"SHA-256 {self._expected_sha256}",
                remediation=f"grant read/execute access to {self.executable}",
            ) from exc
        if digest != self._expected_sha256:
            raise self._failure(
                "xvf_host",
                actual=f"SHA-256 {digest}",
                expected=f"SHA-256 {self._expected_sha256}",
                remediation=(
                    "install the pinned host-control checkout at revision "
                    f"{PINNED_XVF_HOST_REVISION}"
                ),
            )

        version_remediation = (
            "sudo dfu-util -R -e -a 1 -D "
            "tools/xvf3800/xmos_firmwares/usb/"
            "respeaker_xvf3800_usb_dfu_firmware_v2.0.9.bin"
        )
        raw_firmware = self._read_values(
            "VERSION",
            expected_description="firmware 2.0.9",
            remediation=version_remediation,
        )
        if len(raw_firmware) != 3:
            raise self._failure(
                "VERSION",
                actual=" ".join(str(value) for value in raw_firmware),
                expected="firmware 2.0.9",
                remediation=version_remediation,
            )
        firmware = (raw_firmware[0], raw_firmware[1], raw_firmware[2])
        if firmware != SUPPORTED_FIRMWARE:
            raise self._failure(
                "VERSION",
                actual=".".join(str(value) for value in firmware),
                expected="firmware 2.0.9",
                remediation=version_remediation,
            )

        settings: list[SettingReport] = []
        for specification in _REQUIRED_SETTINGS:
            remediation = self.remediation_command(
                specification.command, specification.expected
            )
            values = self._read_values(
                specification.command,
                expected_description=" ".join(
                    str(value) for value in specification.expected
                ),
                remediation=remediation,
            )
            if values != specification.expected:
                raise self._failure(
                    specification.command,
                    actual=" ".join(str(value) for value in values),
                    expected=" ".join(
                        str(value) for value in specification.expected
                    ),
                    remediation=remediation,
                )
            settings.append(SettingReport(specification.command, values))

        diagnostics: list[SettingReport] = []
        for command in _DIAGNOSTIC_SETTINGS:
            values = self._read_values(
                command,
                expected_description="a readable diagnostic value",
                remediation=self.remediation_command(command, ()),
            )
            diagnostics.append(SettingReport(command, values))
        return HardwareReport(
            executable=self.executable,
            host_tool_revision=PINNED_XVF_HOST_REVISION,
            host_tool_sha256=digest,
            firmware=firmware,
            settings=tuple(settings),
            diagnostics=tuple(diagnostics),
        )

    def read_convergence(self) -> bool:
        command = "AEC_AECCONVERGED"
        values = self._read_values(
            command,
            expected_description="0 or 1 after far-end warm-up",
            remediation=self.remediation_command(command, ()),
        )
        if values not in ((0,), (1,)):
            raise self._failure(
                command,
                actual=" ".join(str(value) for value in values),
                expected="0 or 1 after far-end warm-up",
                remediation=self.remediation_command(command, ()),
            )
        return values == (1,)


class AECConvergenceMonitor:
    """Require convergence based on cumulative physically emitted far-end audio."""

    def __init__(
        self,
        adapter: ConvergenceControl,
        *,
        poll_interval_seconds: float = 0.05,
        read_convergence: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._adapter = adapter
        self._poll_interval_seconds = poll_interval_seconds
        self._read_convergence = read_convergence or self._read_in_worker
        self._emitted_frames = 0
        self._sample_rate: int | None = None
        self._last_query_second = 4
        self._lock = threading.Lock()

    async def _read_in_worker(self) -> bool:
        return await asyncio.to_thread(self._adapter.read_convergence)

    def observe(self, emitted_bytes: int, format: PCMFormat) -> None:
        if emitted_bytes <= 0:
            return
        format.validate_byte_count(emitted_bytes, "emitted far-end audio")
        emitted_frames = emitted_bytes // format.frame_bytes
        with self._lock:
            if self._sample_rate is None:
                self._sample_rate = format.sample_rate
            elif self._sample_rate != format.sample_rate:
                raise ValueError("AEC convergence audio sample rate changed")
            self._emitted_frames += emitted_frames

    @property
    def emitted_seconds(self) -> float:
        with self._lock:
            if self._sample_rate is None:
                return 0.0
            return self._emitted_frames / self._sample_rate

    def next_query_second(self) -> int | None:
        with self._lock:
            if self._sample_rate is None:
                return None
            available = min(
                self._emitted_frames // self._sample_rate,
                int(CONVERGENCE_DEADLINE_SECONDS),
            )
            if available < int(CONVERGENCE_WARMUP_SECONDS):
                return None
            if available <= self._last_query_second:
                return None
            self._last_query_second += 1
            return self._last_query_second

    async def run(self) -> float:
        while True:
            query_second = self.next_query_second()
            if query_second is None:
                await asyncio.sleep(self._poll_interval_seconds)
                continue
            converged = await self._read_convergence()
            if converged:
                return self.emitted_seconds
            if query_second >= int(CONVERGENCE_DEADLINE_SECONDS):
                raise XVFPreflightError(
                    "XVF preflight failed: setting=AEC_AECCONVERGED; actual=0; "
                    "expected=1 by 15 cumulative seconds of emitted far-end audio; "
                    f"executable={self._adapter.executable}; remediation="
                    f"{self._adapter.remediation_command('AEC_AECCONVERGED', ())}; "
                    "inspect the AEC reference path and reset the device manually; "
                    "no configuration write was attempted"
                )


@dataclass(frozen=True)
class XVFPreflight:
    report: HardwareReport
    convergence: AECConvergenceMonitor


def preflight_hardware(config: HardwareConfig) -> XVFPreflight:
    adapter = XVFHostAdapter(config.xvf_host_path)
    report = adapter.validate_static()
    return XVFPreflight(report, AECConvergenceMonitor(adapter))
