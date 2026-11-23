"""Book progress projection: one record per exact provider book in ``books/``.

Filenames are discovery only: ``[_]<title>_<author>.md``, or
``[_]<title>_<author>_<edition>.md`` when another edition already holds the
plain name. The encoder reversibly escapes ``%``, ``_``, path separators and
leading ``.``/``#`` so discovery labels are never filesystem paths.
The identity is inside the managed block (see ``_progress``), so a renamed or
re-pinned record is still found and a same-title edition is never merged.
"""

from collections.abc import Callable
from datetime import UTC

from ._filenames import decode_field, encode_field
from ._index import IndexEntry, Namespace, scan_domain
from ._progress import (
    Block,
    BookProgressSnapshot,
    ProgressAnchor,
    ProjectionResult,
    append_block,
    newline_of,
    order,
    parse_blocks,
    render_block,
    seconds_text,
    splice,
)
from ._storage import RecordChangedError, StorageError, directory, publish, read_file

BOOKS = "books"
_NAME_MAX = 255
"""Filesystem limit in bytes, checked for the pinned variant too."""
_RESERVED = "%_/\\"


def book_identity(name: str) -> tuple[str, ...] | None:
    """(title, author[, edition]) from a book filename; None for other names."""
    fields = name.removesuffix(".md").removeprefix("_").split("_")
    if len(fields) not in {2, 3}:
        return None
    decoded = tuple(decode_field(field, reserved=_RESERVED, leading=True) for field in fields)
    return decoded if all(decoded) else None


def book_filename(*fields: str) -> str:
    return "_".join(encode_field(f, reserved=_RESERVED, leading=True) for f in fields) + ".md"


def _label(name: str) -> str | None:
    identity = book_identity(name)
    if identity is None:
        return None
    label = f'"{identity[0]}" van {identity[1]}'
    return f"{label} (editie {identity[2]})" if len(identity) == 3 else label


NAMESPACE = Namespace(BOOKS, "Boeken", "geen boeken bekend", label=_label)


def _render(snapshot: BookProgressSnapshot, newline: str) -> str:
    anchor = snapshot.anchor or ProgressAnchor()
    lines = [
        f"- title: {snapshot.title}",
        f"- provider: {snapshot.provider}",
        f"- book_id: {snapshot.book_id}",
        f"- edition_id: {snapshot.edition_id}",
        f"- revision: {snapshot.revision}",
        f"- origin: {snapshot.origin}",
    ]
    if snapshot.scope == "chapter":
        lines.extend(("- scope: chapter", f"- owner_book_id: {snapshot.owner_book_id}"))
    if snapshot.artifact_id is not None:
        lines.append(f"- artifact_id: {snapshot.artifact_id}")
    if snapshot.source_version is not None:
        lines.append(f"- source_version: {snapshot.source_version}")
    if snapshot.correction_id is not None:
        lines.append(f"- correction_id: {snapshot.correction_id}")
    lines.append(f"- state: {snapshot.state}")
    if anchor.node_id is not None:
        lines.append(f"- node_id: {anchor.node_id}")
    if anchor.node_label is not None:
        lines.append(f"- node_label: {anchor.node_label}")
    if anchor.position_seconds is not None:
        lines.append(f"- position_seconds: {seconds_text(anchor.position_seconds)}")
    if snapshot.author is not None:
        lines.append(f"- author: {snapshot.author}")
    listened = snapshot.listened_at.astimezone(UTC).isoformat(timespec="seconds")
    lines.append(f"- listened_at: {listened}")
    return render_block(lines, newline)


def _matches(block: Block, snapshot: BookProgressSnapshot) -> bool:
    if (block.one("scope") or "book") != snapshot.scope:
        return False
    if block.one("owner_book_id") != snapshot.owner_book_id:
        return False
    if (block.one("provider"), block.one("book_id"), block.one("edition_id")) == (
        snapshot.provider, snapshot.book_id, snapshot.edition_id,
    ):
        return True
    # A raw identity edit is not a new book. A still-exact immutable artifact
    # plus provider and catalogue anchor can locate the damaged projection;
    # title/author/filename never participate in recovery.
    return (
        not block.intact
        and snapshot.artifact_id is not None
        and snapshot.source_version is not None
        and block.one("provider") == snapshot.provider
        and block.one("artifact_id") == snapshot.artifact_id
        and block.one("source_version") == snapshot.source_version
        and (
            block.one("book_id") == snapshot.book_id
            or block.one("edition_id") == snapshot.edition_id
        )
    )


def project_book(
    root_fd: int, snapshot: BookProgressSnapshot, reserve: Callable[[], None]
) -> ProjectionResult:
    """Project one validated snapshot; call with the writer lock held."""
    with directory(root_fd, BOOKS, create=True) as dir_fd:
        assert dir_fd is not None
        listing = scan_domain(root_fd, NAMESPACE)
        if not listing.readable or listing.refused:
            return ProjectionResult(status="unavailable", reason="unreadable_books")
        found: list[tuple[IndexEntry, bytes, str, Block]] = []
        for entry in listing.entries:
            data = read_file(dir_fd, entry.name)
            if data is None:
                raise RecordChangedError
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return ProjectionResult(status="unavailable", reason="unreadable_books")
            parsed = parse_blocks(text)
            if parsed.malformed:
                return ProjectionResult(
                    status="conflict", reason="malformed_projection", record=entry.record
                )
            found += [(entry, data, text, b) for b in parsed.blocks if _matches(b, snapshot)]
        if len(found) > 1:
            return ProjectionResult(status="conflict", reason="duplicate_book")
        if found:
            return _update(root_fd, dir_fd, snapshot, *found[0], reserve)
        return _create(root_fd, dir_fd, snapshot, {entry.name for entry in listing.entries}, reserve)


def _update(
    root_fd: int,
    dir_fd: int,
    snapshot: BookProgressSnapshot,
    entry: IndexEntry,
    data: bytes,
    text: str,
    block: Block,
    reserve: Callable[[], None],
) -> ProjectionResult:
    rendered = _render(snapshot, newline_of(text))
    verdict = order(block, rendered)
    reserve()
    if verdict.status not in {"applied", "rebuilt"}:
        return ProjectionResult(status=verdict.status, reason=verdict.reason, record=entry.record)
    updated = splice(text, block.start, block.end, rendered).encode("utf-8")
    publish(root_fd, BOOKS, dir_fd, entry.name, updated, expected=data)
    return ProjectionResult(status=verdict.status, reason=verdict.reason, record=entry.record)


def _create(
    root_fd: int, dir_fd: int, snapshot: BookProgressSnapshot, existing: set[str],
    reserve: Callable[[], None],
) -> ProjectionResult:
    taken = {name.removeprefix("_") for name in existing}
    for fields in (
        (snapshot.title, snapshot.author or "auteur onbekend"),
        (snapshot.title, snapshot.author or "auteur onbekend", snapshot.edition_id),
    ):
        name = book_filename(*fields)
        if len(f"_{name}".encode()) > _NAME_MAX:
            return ProjectionResult(status="invalid", reason="name_too_long")
        if name in taken:
            continue
        text = append_block(f"# {snapshot.title}\n", _render(snapshot, "\n"), "\n")
        reserve()
        publish(
            root_fd, BOOKS, dir_fd, name, text.encode("utf-8"),
            expected=None, absent=(name, f"_{name}"),
        )
        return ProjectionResult(status="applied", record=f"{BOOKS}/{name}")
    return ProjectionResult(status="conflict", reason="name_taken")


def book_conflicts(root_fd: int | None) -> frozenset[str]:
    """Health categories for raw-edited or malformed book projections."""
    listing = scan_domain(root_fd, NAMESPACE)
    if not listing.readable:
        return frozenset()
    edited = malformed = False
    try:
        with directory(root_fd, BOOKS, create=False) as dir_fd:
            for entry in listing.entries:
                data = None if dir_fd is None else read_file(dir_fd, entry.name)
                if data is None:
                    continue
                try:
                    parsed = parse_blocks(data.decode("utf-8"))
                except UnicodeDecodeError:
                    continue
                malformed |= parsed.malformed
                edited |= any(not block.intact for block in parsed.blocks)
    except StorageError:
        return frozenset()
    return frozenset(
        category
        for category, present in (
            (f"progress_edited:{BOOKS}", edited),
            (f"progress_malformed:{BOOKS}", malformed),
        )
        if present
    )
