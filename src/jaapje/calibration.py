"""Per-install calibration: persisting a re-derived gate threshold, and
reconstructing a live session's transcript/interrupts from its log.

Nothing here touches hardware or PyAudio — that's ``scripts/calibrate.py``,
which orchestrates this module's functions around the existing
``scripts/aec_probe.py`` measurement tools and a live ``python -m jaapje``
subprocess. Keeping the logic here testable is the same split already used
for ``usb_watchdog.py``/``scripts/xvf3800_watchdog.py``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from dotenv import set_key

from .config import GateConfig

GATE_THRESHOLD_ENV_KEY = "JAAPJE_GATE_THRESHOLD_DBFS"


def write_gate_threshold(env_path: Path, threshold_dbfs: float) -> None:
    """Persist a calibrated gate threshold to ``.env``.

    Validates via ``GateConfig`` first (its other fields keep their
    defaults, so only ``threshold_dbfs``'s own range/finiteness is being
    checked here) — a degenerate measurement must fail loudly in the
    calibration report rather than write a value that breaks every future
    ``python -m jaapje`` launch for an installer with no one around to
    debug it.
    """
    GateConfig(threshold_dbfs=threshold_dbfs)
    set_key(env_path, GATE_THRESHOLD_ENV_KEY, f"{threshold_dbfs:.2f}")


@dataclass(frozen=True)
class InterruptEvent:
    seconds_in_burst: float | None
    """None when Jaapje's HAL couldn't report how long the burst had been
    playing (see ``agent.py``'s ``Interrupted`` handling)."""
    nearby_transcript: str | None
    """The next 🎤 line after this interrupt in the transcript, if any —
    matches this project's existing manual practice of reading the
    utterance that followed an interrupt to judge genuine vs. false."""


@dataclass(frozen=True)
class SessionLog:
    transcript: tuple[str, ...]
    """Ordered "🎤 Jij: ..."/"🤖 Jaapje: ..." lines, exactly as printed —
    this project's established reporting-order convention calls for "the
    full conversation transcript first, the flowing 🎤/🤖 log", not a
    reconstruction from logger output alone."""
    interrupts: tuple[InterruptEvent, ...]


_USER_LINE = re.compile(r"^🎤 Jij: (.*)$")
_ASSISTANT_LINE = re.compile(r"^🤖 Jaapje: (.*)$")
_INTERRUPT_LINE = re.compile(r"Onderbroken(?: \(([\d.]+)s in burst\))?")


@dataclass(frozen=True)
class _LogLine:
    kind: str  # "user" | "assistant" | "interrupt"
    text: str | None = None
    seconds: float | None = None


def parse_session_log(text: str) -> SessionLog:
    """Reconstruct a conversation transcript and interrupt list from a live
    ``python -m jaapje`` session's combined stdout+stderr.

    Deliberately reads the print()-based "🎤 Jij:"/"🤖 Jaapje:" lines for
    the transcript, not the logger's "Gebruiker zei" line — the latter only
    covers the user's side (the assistant's replies are print-only, never
    logged via the ``logging`` module at all), and would silently produce a
    user-only transcript that understates the reporting-order convention
    this generalizes.

    The subprocess must be launched with unbuffered output (e.g.
    ``PYTHONUNBUFFERED=1``) and stderr merged into stdout for the ordering
    this relies on to hold — see ``scripts/calibrate.py``.
    """
    lines: list[_LogLine] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if user_match := _USER_LINE.match(line):
            lines.append(_LogLine(kind="user", text=user_match.group(1)))
            continue
        if assistant_match := _ASSISTANT_LINE.match(line):
            lines.append(_LogLine(kind="assistant", text=assistant_match.group(1)))
            continue
        if interrupt_match := _INTERRUPT_LINE.search(line):
            seconds_text = interrupt_match.group(1)
            seconds = float(seconds_text) if seconds_text else None
            lines.append(_LogLine(kind="interrupt", seconds=seconds))

    transcript = _merge_transcript_fragments(lines)

    interrupts: list[InterruptEvent] = []
    for i, entry in enumerate(lines):
        if entry.kind != "interrupt":
            continue
        nearby = next(
            (later.text for later in lines[i + 1 :] if later.kind == "user"),
            None,
        )
        interrupts.append(InterruptEvent(seconds_in_burst=entry.seconds, nearby_transcript=nearby))

    return SessionLog(transcript=transcript, interrupts=tuple(interrupts))


def _merge_transcript_fragments(lines: Sequence[_LogLine]) -> tuple[str, ...]:
    """Gemini Live streams the assistant's reply as many small text deltas
    (confirmed live: dozens of separate "🤖 Jaapje: ..." print calls per
    reply, each a few words — despite the user's own turn arriving as one
    complete event) — this merges consecutive same-speaker fragments into
    one line per turn on either side, rather than assuming which speaker
    is/isn't fragmented."""
    merged: list[str] = []
    current_kind: str | None = None
    current_text = ""
    for entry in lines:
        if entry.kind not in ("user", "assistant"):
            continue
        if entry.kind == current_kind:
            current_text += entry.text or ""
        else:
            if current_kind is not None:
                merged.append(_format_transcript_line(current_kind, current_text))
            current_kind = entry.kind
            current_text = entry.text or ""
    if current_kind is not None:
        merged.append(_format_transcript_line(current_kind, current_text))
    return tuple(merged)


def _format_transcript_line(kind: str, text: str) -> str:
    speaker = "🎤 Jij" if kind == "user" else "🤖 Jaapje"
    return f"{speaker}: {text}"
