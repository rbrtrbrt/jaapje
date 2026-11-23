"""USB capture-health probing and recovery for the XVF3800.

A wedged XVF3800 capture endpoint (found live 2026-08-14, see
docs/spike-22-aec-transplant-plan.md's follow-up investigation) reliably and
promptly fails a direct ``arecord`` invocation with the underlying ALSA
"Input/output error" — confirmed on a device known to be wedged at the
time. That's what this module probes with.

It deliberately does *not* rely on jaapje's own live PyAudio stream instead
— not because that path is confirmed silent during a wedge (a follow-up
observation meant to confirm that was inconclusive: the device had almost
certainly already been re-enumerated by a physical replug before that
observation was made, so it may just have been watching healthy behavior),
but because an independent probe that runs before AudioHAL even opens a
stream is strictly more useful than one that depends on a stream already
being open, and arecord is already proven to catch the failure reliably.

Some healthy XVF3800 setups require the playback endpoint's clock for capture
too. The independent probe therefore owns silent stereo playback while arecord
reads; it waits for actual ALSA RUNNING state, then closes both streams.
Run only with the voice runtime and other audio owners stopped.

Mirrors xvf.py's fail-closed philosophy: probing never changes device settings.
Recovery (the USB re-authorization toggle) is a separate, explicit action,
deliberately not invoked by a probe — see scripts/xvf3800_watchdog.py.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

XVF3800_USB_VENDOR_ID = "2886"
XVF3800_USB_PRODUCT_ID = "001a"
XVF3800_ALSA_NAME_FRAGMENT = "XVF3800"

DEFAULT_PROBE_DURATION_SECONDS = 0.5
DEFAULT_PROBE_TIMEOUT_SECONDS = 3.0
DEFAULT_RESET_SETTLE_SECONDS = 2.0
DEFAULT_STATE_PATH = Path("/var/lib/xvf3800-watchdog/last-reset")
DEFAULT_MAX_RESET_AGE = timedelta(days=4)
_ALSA_ROOT = Path("/proc/asound")


class CaptureHealthError(RuntimeError):
    """The capture device could not be probed at all (not a health verdict)."""


@dataclass(frozen=True)
class ProbeResult:
    healthy: bool
    detail: str


class CommandRunner(Protocol):
    def __call__(
        self, argv: Sequence[str], *, timeout: float
    ) -> subprocess.CompletedProcess[bytes]: ...


class Sleeper(Protocol):
    def __call__(self, seconds: float, /) -> None: ...


def _run_command(argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[bytes]:
    # Both callers resolve a numeric hw:<card>,<device> before probing.
    device = argv[2]
    match = re.fullmatch(r"hw:(\d+),(\d+)", device)
    if match is None:
        raise CaptureHealthError("Capture probing requires a resolved hw:<card>,<device>")
    status = _ALSA_ROOT / f"card{match[1]}" / f"pcm{match[2]}p" / "sub0/status"
    deadline = time.monotonic() + timeout
    clock = subprocess.Popen(
        ["aplay", "-q", "-D", device, "-t", "raw", "-f", "S16_LE",
         "-r", "16000", "-c", "2", "/dev/zero"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        while True:
            if clock.poll() is not None:
                _, error = clock.communicate(timeout=1.0)
                return subprocess.CompletedProcess(
                    list(argv), 1, b"", b"Silent playback clock failed: " + error,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(list(argv), timeout)
            try:
                running = "state: RUNNING" in status.read_text()
            except FileNotFoundError:
                running = False
            if running:
                break
            time.sleep(min(0.01, remaining))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(list(argv), timeout)
        return subprocess.run(list(argv), capture_output=True, timeout=remaining, check=False)
    finally:
        clock.terminate()
        try:
            clock.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            clock.kill()
            clock.communicate(timeout=1.0)


def probe_capture_health(
    alsa_device: str,
    *,
    duration_seconds: float = DEFAULT_PROBE_DURATION_SECONDS,
    timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    runner: CommandRunner = _run_command,
) -> ProbeResult:
    """Probe capture health with a short, bounded, read-only ``arecord`` run.

    Deliberately does not use jaapje's own PyAudio stream (see module
    docstring) — arecord is what actually surfaces a wedged endpoint.
    """
    rate = 16000
    # arecord's --duration only accepts whole seconds; --samples (per
    # channel) is what actually lets a sub-second probe like the 0.5s
    # default work.
    samples = max(1, round(duration_seconds * rate))
    argv = [
        "arecord",
        "-D",
        alsa_device,
        "-f",
        "S16_LE",
        "-r",
        str(rate),
        "-c",
        "2",
        "-s",
        str(samples),
        "/dev/null",
    ]
    try:
        result = runner(argv, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return ProbeResult(
            healthy=False, detail=f"audio capture probe did not finish within {timeout_seconds}s"
        )
    except FileNotFoundError as exc:
        raise CaptureHealthError(f"Capture probing requires arecord and aplay: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip() or "no output"
        return ProbeResult(healthy=False, detail=f"exit {result.returncode}: {detail}")
    return ProbeResult(healthy=True, detail="ok")


def find_usb_authorized_path(
    devices_root: Path = Path("/sys/bus/usb/devices"),
    *,
    vendor_id: str = XVF3800_USB_VENDOR_ID,
    product_id: str = XVF3800_USB_PRODUCT_ID,
) -> Path | None:
    """Find the top-level USB device node's ``authorized`` sysfs file by
    vendor/product ID.

    Never a hardcoded bus path (e.g. ``1-1.1.2``) — USB topology isn't
    stable across a re-plug or a different port, the same reason
    ``audio.py``'s ``find_device_index`` matches PortAudio devices by name.
    """
    if not devices_root.is_dir():
        return None
    for entry in sorted(devices_root.iterdir()):
        # Skip interface entries (e.g. "1-1.1.2:1.0") — only top-level
        # device nodes carry idVendor/idProduct/authorized.
        if ":" in entry.name:
            continue
        vendor_file = entry / "idVendor"
        product_file = entry / "idProduct"
        if not vendor_file.is_file() or not product_file.is_file():
            continue
        try:
            vendor = vendor_file.read_text().strip()
            product = product_file.read_text().strip()
        except OSError:
            continue
        if vendor == vendor_id and product == product_id:
            authorized = entry / "authorized"
            return authorized if authorized.is_file() else None
    return None


_CARD_LINE = re.compile(r"^\s*(\d+)\s+\[[^\]]*\]:\s*(.*)$")


def find_alsa_capture_device(
    cards_file: Path = Path("/proc/asound/cards"),
    *,
    name_fragment: str = XVF3800_ALSA_NAME_FRAGMENT,
) -> str | None:
    """Resolve ``hw:<card>,0`` by name — never a hardcoded card index, since
    ALSA card numbers shift across a re-plug (see AGENTS.md)."""
    if not cards_file.is_file():
        return None
    for line in cards_file.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _CARD_LINE.match(line)
        if match and name_fragment.lower() in match.group(2).lower():
            return f"hw:{match.group(1)},0"
    return None


def reset_usb_device(
    authorized_path: Path,
    *,
    settle_seconds: float = DEFAULT_RESET_SETTLE_SECONDS,
    sleep: Sleeper = time.sleep,
) -> None:
    """Force a full USB re-enumeration by toggling ``authorized`` off then on.

    Requires write access to ``authorized_path`` (root-owned by default) —
    jaapje's own process never has this. See scripts/xvf3800_watchdog.py for
    the privileged wrapper this is meant to run under.
    """
    authorized_path.write_text("0\n")
    sleep(settle_seconds)
    authorized_path.write_text("1\n")


def read_last_reset(state_path: Path = DEFAULT_STATE_PATH) -> datetime | None:
    """The timestamp of the last recorded reset, or None if never recorded."""
    if not state_path.is_file():
        return None
    try:
        return datetime.fromisoformat(state_path.read_text().strip())
    except ValueError:
        return None


def write_last_reset(state_path: Path = DEFAULT_STATE_PATH, *, when: datetime) -> None:
    """Record a reset's timestamp, creating the state directory if needed."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(when.isoformat())


def should_reset(
    *,
    healthy: bool,
    last_reset: datetime | None,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_RESET_AGE,
) -> tuple[bool, str]:
    """The unattended watchdog's reset policy.

    Fix now if something's actually wrong. Otherwise, a USB re-enumeration
    is disruptive to whatever's actively using the device, so only reset
    preventively once ``max_age`` has passed since the last one — and never
    force a reset just because none has been recorded yet (a healthy device
    with no history starts the clock instead, rather than resetting on
    first run for no operational reason).
    """
    if not healthy:
        return True, "capture is unhealthy"
    if last_reset is None:
        return False, "healthy, no prior reset recorded — starting the clock"
    age = now - last_reset
    if age >= max_age:
        return True, f"last reset {age.days}d ago, due (max {max_age.days}d)"
    return False, f"healthy, last reset {age.days}d ago, not due yet (max {max_age.days}d)"
