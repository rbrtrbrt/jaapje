#!/usr/bin/env python3
"""XVF3800 USB capture-health watchdog: probe, and optionally recover.

Detects the "wedged" USB Audio Class capture failure found live 2026-08-14
(see docs/spike-22-aec-transplant-plan.md): the XVF3800's audio *streaming*
interface can lock up after long uptime while its separate HID control
interface keeps responding fine — jaapje's own xvf.py preflight can't catch
it, since it only exercises that separate HID interface. A direct
``arecord`` read reliably and promptly surfaces the underlying ALSA
"Input/output error" on a device confirmed wedged at the time, so that's
what this probes with — see usb_watchdog.py's module docstring for why it
doesn't instead rely on jaapje's own live PyAudio stream.

Three modes:

``--check`` (default)
    Probe capture health with a silent playback clock, print the verdict, exit
    0/1. Run only with Jaapje and all other audio owners stopped; no DSP settings
    are changed. This is not safe to schedule alongside the voice runtime.

``--reset``
    If the probe fails, additionally attempt recovery: toggle the
    XVF3800's USB ``authorized`` sysfs file off then on, forcing USB
    re-enumeration, then re-probe once to confirm. This does not remove power
    from the device and is not equivalent to physically unplugging it,
    especially on a powered hub; a wedged DSP may still need a real power cycle.
    **Needs write access to a root-owned sysfs file** in a deliberate maintenance
    window with Jaapje and every other audio owner stopped.

``--prudent``
    Maintenance-only age-based reset policy; never schedule unattended alongside
    the voice runtime. With all audio owners stopped, probe, then reset only if
    the probe fails now, or if the last reset (tracked in
    ``usb_watchdog.DEFAULT_STATE_PATH``) is older than ``--max-reset-age-days``
    (default 4). A healthy device with no reset on record starts the clock
    rather than resetting immediately — see ``usb_watchdog.should_reset``.
    Also needs root, same as ``--reset``. This diagnostic tool is separate from
    the boot-time readiness service and its bounded DSP recovery.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta

from jaapje.usb_watchdog import (
    CaptureHealthError,
    find_alsa_capture_device,
    find_usb_authorized_path,
    probe_capture_health,
    read_last_reset,
    reset_usb_device,
    should_reset,
    write_last_reset,
)


def _do_reset(alsa_device: str, *, settle_seconds: float) -> int:
    authorized_path = find_usb_authorized_path()
    if authorized_path is None:
        print("FAIL: could not find the XVF3800's USB device node in sysfs", file=sys.stderr)
        return 1

    print(f"Resetting via {authorized_path} ...", file=sys.stderr)
    try:
        reset_usb_device(authorized_path, settle_seconds=settle_seconds)
    except PermissionError as exc:
        print(
            f"FAIL: no write access to {authorized_path} ({exc}). "
            "Run as root, or via a sudoers NOPASSWD entry scoped to this exact command.",
            file=sys.stderr,
        )
        return 1

    recheck = probe_capture_health(alsa_device)
    if recheck.healthy:
        print(f"RECOVERED: {alsa_device} capture is healthy after reset")
        return 0

    print(f"FAIL: still unhealthy after reset: {recheck.detail}", file=sys.stderr)
    return 1


def _run_check(alsa_device: str, *, attempt_reset: bool, settle_seconds: float) -> int:
    try:
        result = probe_capture_health(alsa_device)
    except CaptureHealthError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    if result.healthy:
        print(f"OK: {alsa_device} capture is healthy")
        return 0

    print(f"UNHEALTHY: {alsa_device}: {result.detail}", file=sys.stderr)
    if not attempt_reset:
        print("Not attempting recovery (pass --reset to enable it)", file=sys.stderr)
        return 1
    return _do_reset(alsa_device, settle_seconds=settle_seconds)


def _record_reset(when: datetime) -> None:
    try:
        write_last_reset(when=when)
    except PermissionError as exc:
        print(
            f"FAIL: no write access to record the reset timestamp ({exc}). "
            "Run as root, or via a sudoers NOPASSWD entry scoped to this exact command.",
            file=sys.stderr,
        )


def _run_prudent(alsa_device: str, *, max_age: timedelta, settle_seconds: float) -> int:
    try:
        result = probe_capture_health(alsa_device)
    except CaptureHealthError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    now = datetime.now(UTC)
    last_reset = read_last_reset()
    due, reason = should_reset(healthy=result.healthy, last_reset=last_reset, now=now, max_age=max_age)

    if not due:
        if result.healthy and last_reset is None:
            _record_reset(now)
        print(f"OK: {alsa_device} — {reason}")
        return 0

    print(f"{reason} — ", end="", file=sys.stderr)
    exit_code = _do_reset(alsa_device, settle_seconds=settle_seconds)
    if exit_code == 0:
        _record_reset(now)
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else "")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="attempt USB re-authorization if the probe fails (needs root)",
    )
    parser.add_argument(
        "--prudent",
        action="store_true",
        help="reset only if unhealthy or the last reset is older than "
        "--max-reset-age-days (needs root; for unattended scheduling)",
    )
    parser.add_argument(
        "--max-reset-age-days",
        type=float,
        default=4.0,
        help="max age in days before a healthy device gets a preventive "
        "reset (default: 4.0, only used with --prudent)",
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=2.0,
        help="seconds to wait between de-authorizing and re-authorizing (default: 2.0)",
    )
    args = parser.parse_args()

    alsa_device = find_alsa_capture_device()
    if alsa_device is None:
        print("FAIL: no ALSA capture device matching the XVF3800 was found", file=sys.stderr)
        return 1

    if args.prudent:
        return _run_prudent(
            alsa_device,
            max_age=timedelta(days=args.max_reset_age_days),
            settle_seconds=args.settle_seconds,
        )
    return _run_check(alsa_device, attempt_reset=args.reset, settle_seconds=args.settle_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
