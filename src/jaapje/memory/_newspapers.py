"""Newspaper progress projection: ``newspapers.md`` in the memory root.

One managed block per exact provider edition (see ``_progress``), headed
``## <krant> <JJJJ-MM-DD> (<formaat>)`` inside the block. The file is created
on the first projection. Every projection prunes managed blocks dated before
the seven-local-calendar-day horizon (Europe/Amsterdam): only those blocks,
never annotations outside them, provider history, bookmarks or audio.
Snapshots for editions outside the horizon (older or in the future) are
rejected as ``out_of_window``.
"""

from collections.abc import Callable
from datetime import UTC, date, timedelta

from ._progress import (
    Block,
    EditionProgressSnapshot,
    ProjectionResult,
    append_block,
    newline_of,
    order,
    parse_blocks,
    render_block,
    seconds_text,
    splice,
)
from ._storage import StorageError, publish_root, read_file

NEWSPAPERS = "newspapers.md"
HORIZON_DAYS = 7
"""Editions kept: today and the six local calendar days before it."""
NEWSPAPERS_TEXT = (
    "# Kranten\n\nBeluisterde krantenartikelen per editie, bijgehouden door Jaapje vanuit de "
    f"speler. Alleen de laatste {HORIZON_DAYS} dagen; eigen aantekeningen buiten de "
    "voortgangsblokken blijven staan.\n"
)


def horizon_start(today: date) -> date:
    """Oldest edition date still kept on ``today`` (local calendar days)."""
    return today - timedelta(days=HORIZON_DAYS - 1)


def _render(snapshot: EditionProgressSnapshot, newline: str) -> str:
    day = snapshot.edition_date.isoformat()
    lines = [
        f"## {snapshot.publication} {day} ({snapshot.format})",
        f"- provider: {snapshot.provider}",
        f"- publication: {snapshot.publication}",
        f"- format: {snapshot.format}",
        f"- edition_id: {snapshot.edition_id}",
        f"- edition_date: {day}",
        f"- revision: {snapshot.revision}",
        f"- origin: {snapshot.origin}",
    ]
    if snapshot.correction_id is not None:
        lines.append(f"- correction_id: {snapshot.correction_id}")
    if snapshot.source_version is not None:
        lines.append(f"- source_version: {snapshot.source_version}")
    for article in snapshot.articles:
        position = "-" if article.position_seconds is None else seconds_text(
            article.position_seconds
        )
        lines.append(
            f"- article: {article.state} | {article.article_id} | {article.source_version} | "
            f"{article.artifact_id or '-'} | {position} | {article.title}"
        )
    listened = snapshot.listened_at.astimezone(UTC).isoformat(timespec="seconds")
    lines.append(f"- listened_at: {listened}")
    return render_block(lines, newline)


def _matches(block: Block, snapshot: EditionProgressSnapshot) -> bool:
    identity = tuple(block.one(key) for key in ("provider", "publication", "format", "edition_id"))
    if identity == (
        snapshot.provider, snapshot.publication, snapshot.format, snapshot.edition_id,
    ):
        return True
    if block.intact or block.one("provider") != snapshot.provider:
        return False
    # Recover a damaged identity only from exact source/rendition provenance.
    # Edition labels, dates and titles cannot select a projection for repair.
    stored = {
        (parts[1], parts[2], parts[3])
        for value in block.fields.get("article", ())
        if len(parts := value.split(" | ", 5)) == 6 and parts[3] != "-"
    }
    incoming = {
        (article.article_id, article.source_version, article.artifact_id)
        for article in snapshot.articles
        if article.artifact_id is not None
    }
    return bool(stored) and stored == incoming


def _block_date(block: Block) -> date | None:
    raw = block.one("edition_date")
    try:
        return None if raw is None else date.fromisoformat(raw)
    except ValueError:
        return None


def project_edition(
    root_fd: int, snapshot: EditionProgressSnapshot, today: date, reserve: Callable[[], None]
) -> ProjectionResult:
    """Project one validated snapshot and prune; call with the writer lock held."""
    if not horizon_start(today) <= snapshot.edition_date <= today:
        return ProjectionResult(status="out_of_window", reason="edition_date", record=NEWSPAPERS)
    expected = read_file(root_fd, NEWSPAPERS)
    try:
        text = NEWSPAPERS_TEXT if expected is None else expected.decode("utf-8")
    except UnicodeDecodeError:
        return ProjectionResult(status="conflict", reason="undecodable", record=NEWSPAPERS)
    parsed = parse_blocks(text)
    if parsed.malformed:
        return ProjectionResult(status="conflict", reason="malformed_projection", record=NEWSPAPERS)
    newline = newline_of(text)
    rendered = _render(snapshot, newline)
    matches = [block for block in parsed.blocks if _matches(block, snapshot)]
    if len(matches) > 1:
        return ProjectionResult(status="conflict", reason="duplicate_edition", record=NEWSPAPERS)
    oldest = horizon_start(today)
    edits: list[tuple[int, int, str]] = [
        (block.start, block.end, "")
        for block in parsed.blocks
        if block not in matches and (day := _block_date(block)) is not None and day < oldest
    ]
    status, reason = "applied", ""
    if matches:
        verdict = order(matches[0], rendered)
        if verdict.status not in {"applied", "rebuilt"} and not edits:
            reserve()
            return ProjectionResult(status=verdict.status, reason=verdict.reason, record=NEWSPAPERS)
        status, reason = verdict.status, verdict.reason
        if verdict.status in {"applied", "rebuilt"}:
            edits.append((matches[0].start, matches[0].end, rendered))
    for start, end, replacement in sorted(edits, reverse=True):
        text = splice(text, start, end, replacement)
    if not matches:
        text = append_block(text, rendered, newline)
    data = text.encode("utf-8")
    reserve()
    if data != expected:
        publish_root(root_fd, NEWSPAPERS, data, expected=expected)
    return ProjectionResult(status=status, reason=reason, record=NEWSPAPERS)


def newspaper_conflicts(root_fd: int | None) -> frozenset[str]:
    """Health categories for a raw-edited, malformed or unreadable projection."""
    if root_fd is None:
        return frozenset()
    try:
        data = read_file(root_fd, NEWSPAPERS)
        parsed = None if data is None else parse_blocks(data.decode("utf-8"))
    except StorageError, UnicodeDecodeError:
        return frozenset({f"unreadable:{NEWSPAPERS}"})
    if parsed is None:
        return frozenset()
    conflicts: set[str] = set()
    if parsed.malformed:
        conflicts.add(f"progress_malformed:{NEWSPAPERS}")
    if any(not block.intact for block in parsed.blocks):
        conflicts.add(f"progress_edited:{NEWSPAPERS}")
    return frozenset(conflicts)
