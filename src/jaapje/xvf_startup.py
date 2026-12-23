"""Exclusive startup readiness: clocked capture, then one conditional DSP reboot.

The caller must hold the shared audio lock with every other audio owner stopped.
Static preflight stays read-only. Recovery snapshots live tuning before rebooting,
restores and verifies it without saving flash, then rechecks actual capture.
"""

from __future__ import annotations

import argparse
import logging
import re
import subprocess
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .usb_watchdog import CaptureHealthError, find_alsa_capture_device, probe_capture_health
from .xvf import (
    COMMAND_TIMEOUT_SECONDS,
    MINIMUM_COMMAND_INTERVAL_SECONDS,
    CommandRunner,
    HardwareReport,
    XVFHostAdapter,
    XVFPreflightError,
    run_command,
)

_LOG = logging.getLogger(__name__)
_PROBE_SECONDS = 8.0
_PROBE_TIMEOUT_SECONDS = 12.0
_REBOOT_SETTLE_SECONDS = 8.0
# These are actions or USB-profile changes, not restorable audio tuning.
_NON_TUNING_COMMANDS = frozenset(
    {
        "REBOOT",
        "SAVE_CONFIGURATION",
        "CLEAR_CONFIGURATION",
        "USB_BIT_DEPTH",
        "VERSION",
        "AEC_RESET_MIN_IDLE_TIME",
        "AUDIO_MGR_RESET_MIN_IDLE_TIME",
    }
)


class XVFStartupError(RuntimeError):
    """The microphone is not ready; the voice application must not start."""


def _numeric_fields(fields: list[str]) -> tuple[str, ...]:
    values: list[str] = []
    for field in fields:
        symbolic = re.fullmatch(r"[^\[\]\s]+\[(-?\d+)\]", field)
        value = symbolic.group(1) if symbolic else field
        try:
            number = Decimal(value)
        except InvalidOperation as exc:
            raise XVFStartupError(f"Non-numeric tuning value: {field!r}") from exc
        if not number.is_finite():
            raise XVFStartupError(f"Non-finite tuning value: {field!r}")
        values.append(value)
    if not values:
        raise XVFStartupError("Tuning read returned no values")
    return tuple(values)


def _tuning_commands(config: Path, report: HardwareReport) -> dict[str, int]:
    commands: dict[str, int] = {}
    for number, line in enumerate(config.read_text(encoding="utf-8").splitlines(), 1):
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        command, *values = fields
        if (
            re.fullmatch(r"[A-Z][A-Z0-9_]*", command) is None
            or command in _NON_TUNING_COMMANDS
            or command in commands
        ):
            raise XVFStartupError(f"Unsafe or duplicate tuning command at {config}:{number}")
        commands[command] = len(_numeric_fields(values))
    if not commands:
        raise XVFStartupError(f"No tuning commands found in {config}")
    for setting in (*report.settings, *report.diagnostics):
        if setting.command not in _NON_TUNING_COMMANDS:
            commands[setting.command] = len(setting.values)
    return commands


def _capture_device() -> str:
    deadline = time.monotonic() + 10.0
    while True:
        device = find_alsa_capture_device()
        if device is not None:
            return device
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise XVFStartupError("No XVF3800 ALSA capture device found within 10 seconds")
        time.sleep(min(0.2, remaining))


def prepare_microphone(
    adapter: XVFHostAdapter,
    tuning_config: Path,
    *,
    runner: CommandRunner = run_command,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Verify readiness, recovering once if needed; return whether DSP was rebooted.

    All control reads must succeed before the reboot. Preserve the live values of
    the settings named in tuning_config, not the file's historical baseline values.
    Any failure raises and keeps voice startup blocked. No USB/power/flash changes.
    """
    device = _capture_device()
    report = adapter.validate_static()
    result = probe_capture_health(
        device,
        duration_seconds=_PROBE_SECONDS,
        timeout_seconds=_PROBE_TIMEOUT_SECONDS,
    )
    if result.healthy:
        _LOG.info("XVF3800 ready: %s passed clocked capture; no reset needed", device)
        return False

    _LOG.warning("XVF3800 capture failed: %s; preparing one DSP recovery", result.detail)

    def command(name: str, values: tuple[str, ...] = ()) -> str:
        sleep(MINIMUM_COMMAND_INTERVAL_SECONDS)
        try:
            completed = runner(
                (str(adapter.executable), name, *values),
                cwd=adapter.executable.parent,
                timeout=COMMAND_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise XVFStartupError(f"XVF3800 {name} failed: {exc}") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or "no output"
            raise XVFStartupError(f"XVF3800 {name} exited {completed.returncode}: {detail}")
        return completed.stdout

    def read(name: str) -> tuple[str, ...]:
        lines: list[list[str]] = []
        for line in command(name).splitlines():
            fields = line.split()
            if fields and fields[0] == name:
                lines.append(fields[1:])
        if len(lines) != 1:
            raise XVFStartupError(f"Expected exactly one {name} result line")
        return _numeric_fields(lines[0])

    snapshot: dict[str, tuple[str, ...]] = {}
    for name, count in _tuning_commands(tuning_config, report).items():
        values = read(name)
        if len(values) != count:
            raise XVFStartupError(f"XVF3800 {name}: expected {count} values, got {len(values)}")
        snapshot[name] = values

    _LOG.warning("XVF3800 rebooting DSP once; %d tuning settings captured", len(snapshot))
    command("REBOOT", ("1",))
    sleep(_REBOOT_SETTLE_SECONDS)
    device = _capture_device()  # A DSP reboot can assign a different ALSA card number.
    if tuple(Decimal(value) for value in read("VERSION")) != report.firmware:
        raise XVFStartupError("XVF3800 firmware changed after DSP reboot; refusing tuning writes")
    for name, values in snapshot.items():
        command(name, values)
    for name, expected in snapshot.items():
        actual = read(name)
        if tuple(Decimal(value) for value in actual) != tuple(Decimal(value) for value in expected):
            raise XVFStartupError(f"XVF3800 {name} restoration read-back mismatch")
    adapter.validate_static()
    result = probe_capture_health(
        device,
        duration_seconds=_PROBE_SECONDS,
        timeout_seconds=_PROBE_TIMEOUT_SECONDS,
    )
    if not result.healthy:
        raise XVFStartupError(
            f"XVF3800 capture still failed after DSP recovery: {result.detail}; "
            "stop audio owners and fully disconnect/reconnect microphone power"
        )
    _LOG.info("XVF3800 recovered: live tuning verified and %s passed clocked capture", device)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check XVF3800 capture and recover the DSP once if needed.",
    )
    parser.add_argument("--xvf-host-path", type=Path, default=Path("tools/xvf3800/xvf_host"))
    parser.add_argument("--tuning-config", type=Path, default=Path("configs/xvf3800-aec.txt"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        prepare_microphone(XVFHostAdapter(args.xvf_host_path), args.tuning_config)
    except (XVFStartupError, XVFPreflightError, CaptureHealthError, OSError) as exc:
        _LOG.error("XVF3800 startup blocked: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
