"""Nightly operations, separate from habit identity/replay state."""

import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import cast

from ._habit_publish import STATE_RECORD
from ._layout import HABIT_TOPICS
from ._state import open_state
from ._storage import StorageError

STATE_NAME = "habit-analysis.md"
_CATEGORY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_RECORDS = frozenset(topic.record for topic in HABIT_TOPICS) | {STATE_RECORD}
OUTCOMES = frozenset(
    {
        "never",
        "running",
        "success",
        "failed",
        "skipped_insufficient_evidence",
        "skipped_no_eligible_candidates",
    }
)


def analysis_category(value: str | None) -> str | None:
    """The only sanitizer for persisted/health reasons: a code-defined
    snake_case category passes, anything else (SDK text, paths) does not."""
    if value is None:
        return None
    return value if _CATEGORY.fullmatch(value) else "analysis_failure"


@dataclass(frozen=True)
class AnalysisStatus:
    attempt_at: datetime | None = None
    success_at: datetime | None = None
    attempt_date: date | None = None
    attempt_cutoff: date | None = None
    success_cutoff: date | None = None
    covered_cutoff: date | None = None
    """Exclusive end of source days covered by the last healthy run (success
    or skip); later failed nights leave days from here uncovered."""
    window_start: date | None = None
    generation: int = 0
    failure_streak: int = 0
    failure_reason: str | None = None
    outcome: str = "never"
    published: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    uncertain: tuple[str, ...] = ()
    rejections: tuple[tuple[str, int], ...] = ()
    retention_gap: bool = False
    skipped_lines: int = 0
    sequence_gaps: int = 0
    damaged_turns: int = 0

    def snapshot(self) -> dict[str, object]:
        result = asdict(self)
        for key in (
            "attempt_at",
            "success_at",
            "attempt_date",
            "attempt_cutoff",
            "success_cutoff",
            "covered_cutoff",
            "window_start",
        ):
            value = getattr(self, key)
            result[key] = value.isoformat() if value is not None else None
        # Admission durably pre-counts the running attempt; it is not yet a
        # completed failure (an interrupted one becomes ``failed`` on restart).
        result["alert"] = self.failure_streak - (self.outcome == "running") >= 3
        return result


def read_status(path: Path) -> AnalysisStatus:
    with open_state(path, create=False) as files:
        data = None if files is None else files.read(STATE_NAME)
    if data is None:
        return AnalysisStatus()
    try:
        text = data.decode("utf-8")
        payload = text.split("```json\n", 1)[1].split("\n```", 1)[0]
        raw: object = json.loads(payload)
        if not isinstance(raw, dict):
            raise ValueError
        fields = cast(dict[str, object], raw)
        expected = set(asdict(AnalysisStatus()))
        if set(fields) != expected:
            raise ValueError
        days: dict[str, date | None] = {}
        for key in (
            "attempt_date",
            "attempt_cutoff",
            "success_cutoff",
            "covered_cutoff",
            "window_start",
        ):
            value = fields[key]
            if value is not None and not isinstance(value, str):
                raise ValueError
            days[key] = None if value is None else date.fromisoformat(value)
        moments: dict[str, datetime | None] = {}
        for key in ("attempt_at", "success_at"):
            value = fields[key]
            if value is not None and not isinstance(value, str):
                raise ValueError
            moment = None if value is None else datetime.fromisoformat(value)
            if moment is not None and moment.utcoffset() is None:
                raise ValueError
            moments[key] = moment
        for key in (
            "generation",
            "failure_streak",
            "skipped_lines",
            "sequence_gaps",
            "damaged_turns",
        ):
            if type(fields[key]) is not int or cast(int, fields[key]) < 0:
                raise ValueError
        reason = fields["failure_reason"]
        if reason is not None and (
            not isinstance(reason, str) or analysis_category(reason) != reason
        ):
            raise ValueError
        if fields["outcome"] not in OUTCOMES or type(fields["retention_gap"]) is not bool:
            raise ValueError
        records: dict[str, tuple[str, ...]] = {}
        for key in ("published", "failed", "uncertain"):
            values = fields[key]
            if not isinstance(values, list) or any(
                not isinstance(v, str) or v not in _RECORDS for v in cast(list[object], values)
            ):
                raise ValueError
            records[key] = tuple(cast(list[str], values))
        rows = fields["rejections"]
        if not isinstance(rows, list):
            raise ValueError
        rejections: list[tuple[str, int]] = []
        for row in cast(list[object], rows):
            if not isinstance(row, list) or len(cast(list[object], row)) != 2:
                raise ValueError
            name, count = cast(list[object], row)
            if (
                not isinstance(name, str)
                or analysis_category(name) != name
                or type(count) is not int
                or count < 0
            ):
                raise ValueError
            rejections.append((name, count))
        return AnalysisStatus(
            attempt_at=moments["attempt_at"],
            success_at=moments["success_at"],
            attempt_date=days["attempt_date"],
            attempt_cutoff=days["attempt_cutoff"],
            success_cutoff=days["success_cutoff"],
            covered_cutoff=days["covered_cutoff"],
            window_start=days["window_start"],
            published=records["published"],
            failed=records["failed"],
            uncertain=records["uncertain"],
            generation=cast(int, fields["generation"]),
            failure_streak=cast(int, fields["failure_streak"]),
            failure_reason=reason,
            outcome=cast(str, fields["outcome"]),
            rejections=tuple(rejections),
            retention_gap=fields["retention_gap"],
            skipped_lines=cast(int, fields["skipped_lines"]),
            sequence_gaps=cast(int, fields["sequence_gaps"]),
            damaged_turns=cast(int, fields["damaged_turns"]),
        )
    except ValueError, TypeError, KeyError, IndexError, UnicodeError:
        raise StorageError("analysis_state_corrupt") from None


def write_status(path: Path, status: AnalysisStatus) -> None:
    payload = status.snapshot()
    del payload["alert"]
    text = (
        "# Nachtelijke analyse — operationele status\n\nNiet met de hand wijzigen.\n\n```json\n"
        + json.dumps(payload, ensure_ascii=True, sort_keys=True)
        + "\n```\n"
    )
    with open_state(path, create=True) as files:
        assert files is not None
        files.publish(STATE_NAME, text.encode(), expected=files.read(STATE_NAME))
