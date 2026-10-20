"""The administrator's habit-mission editor (#56): one configured file, never an HTTP path.

The mission lives beside ``personality.txt``, outside the memory root, so it
takes no memory writer lock; it reuses the same no-follow reader, size cap and
atomic same-directory replacement. Saves carry the byte revision that was read
(``MISSING`` when the file is absent, so a deleted mission can be recreated).
Only the scope guidance is editable; the immutable instructions, schema and
permissions stay in ``habit_extraction``.
"""

from pathlib import Path

from ._admin import RawRecord
from ._results import MemoryResult, MemoryStatus
from ._storage import (
    MAX_RECORD_BYTES,
    PublishUncertainError,
    RecordChangedError,
    StorageError,
    publish_root,
    read_file,
    revision,
    root_directory,
)

MISSING = "missing"
"""Revision of an absent mission; never a ``sha256:`` byte revision."""


def read(path: Path) -> RawRecord:
    try:
        with root_directory(path.parent, create=False) as directory:
            data = None if directory is None else read_file(directory, path.name)
    except StorageError as exc:
        return RawRecord("unreadable", path.name, category=exc.category)
    if data is None:
        return RawRecord("missing", path.name, revision=MISSING)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return RawRecord("unreadable", path.name, category="undecodable")
    return RawRecord("ok", path.name, text=text, revision=revision(data))


def save(path: Path, expected: str, text: str) -> MemoryResult:
    # Browsers submit textarea lines as CRLF; the mission is LF text.
    data = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    if not data.strip():
        return _result(
            "invalid_input",
            path,
            "Een lege missie laat elke analyse mislukken; er is niets opgeslagen.",
        )
    if len(data) > MAX_RECORD_BYTES:
        return _result("invalid_input", path, "De missie is groter dan 1 MiB; niets opgeslagen.")
    try:
        with root_directory(path.parent, create=False) as directory:
            if directory is None:
                return _result(
                    "unavailable", path, "De map van de missie ontbreekt; niets opgeslagen."
                )
            current = read_file(directory, path.name)
            if (MISSING if current is None else revision(current)) != expected:
                raise RecordChangedError
            if data != current:
                publish_root(directory, path.name, data, expected=current)
    except RecordChangedError:
        return _result(
            "conflict",
            path,
            "De missie is intussen gewijzigd; er is niets overschreven. Hieronder staat de "
            "actuele versie.",
        )
    except StorageError as exc:
        return _result("unavailable", path, f"Opslaan mislukt ({exc.category}); niets gewijzigd.")
    except PublishUncertainError:
        return _result(
            "outcome_uncertain",
            path,
            "De nieuwe missie staat er, maar de duurzaamheid is onzeker. Herlaad de pagina.",
        )
    return _result(
        "ok",
        path,
        "Missie opgeslagen. De volgende analyse leest deze versie; een lopende analyse kan "
        "de vorige al gelezen hebben.",
        revision=revision(data),
    )


def _result(
    status: MemoryStatus, path: Path, message: str, *, revision: str | None = None
) -> MemoryResult:
    return MemoryResult(status=status, message=message, record=path.name, revision=revision)
