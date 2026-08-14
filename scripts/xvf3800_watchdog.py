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

Two modes:

``--check`` (default)
    Read-only. Probe capture health, print the verdict, exit 0/1. Safe to
    run as any user, on any schedule.

``--reset``
    If the probe fails, additionally attempt recovery: toggle the
    XVF3800's USB ``authorized`` sysfs file off then on, forcing a full
    re-enumeration (equivalent to a physical unplug/replug), then re-probe
    once to confirm. **Needs write access to a root-owned sysfs file** —
    run this via sudo, or (recommended over a setuid script, since Linux
    ignores the setuid bit on shell scripts) a narrowly scoped sudoers
    NOPASSWD entry for exactly this command. Intended for an unattended
    cron/systemd-timer job (e.g. nightly), so a stuck capture path never
    surfaces as "Jaapje stopped listening" to the device's actual user.
"""

from __future__ import annotations

import argparse
import sys

from jaapje.usb_watchdog import (
    CaptureHealthError,
    find_alsa_capture_device,
    find_usb_authorized_path,
    probe_capture_health,
    reset_usb_device,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else "")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="attempt USB re-authorization if the probe fails (needs root)",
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

    try:
        result = probe_capture_health(alsa_device)
    except CaptureHealthError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    if result.healthy:
        print(f"OK: {alsa_device} capture is healthy")
        return 0

    print(f"UNHEALTHY: {alsa_device}: {result.detail}", file=sys.stderr)
    if not args.reset:
        print("Not attempting recovery (pass --reset to enable it)", file=sys.stderr)
        return 1

    authorized_path = find_usb_authorized_path()
    if authorized_path is None:
        print("FAIL: could not find the XVF3800's USB device node in sysfs", file=sys.stderr)
        return 1

    print(f"Resetting via {authorized_path} ...", file=sys.stderr)
    try:
        reset_usb_device(authorized_path, settle_seconds=args.settle_seconds)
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


if __name__ == "__main__":
    raise SystemExit(main())
