"""Bounded recent application logs for the Logs page (#88).

``LogRing`` is a ``logging.Handler`` attached next to the console handler, so it
sees exactly the records that go to stdout/the systemd journal, never console
transcript text (which bypasses ``logging``) and never a second recorder of
conversation content. Each record is formatted, truncated to
``MAX_MESSAGE_CHARS`` and sanitized once in ``emit`` (bounded work on the
logging thread, no I/O), then kept in a fixed-capacity ring: the oldest entry
is dropped first and counted. Readers copy the ring under its lock and filter
outside it; a page returns at most ``limit`` entries, so neither a large
history nor a slow client can grow memory.
"""

import logging
import re
import threading
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from secrets import token_hex

DEFAULT_CAPACITY = 2000
MAX_MESSAGE_CHARS = 2000
PAGE_LIMIT = 200
"""Entries per response; the per-request work and response size cap."""
_REDACTED = "‹verborgen›"
_PATTERNS = (
    # Dedicon URLs carry bearer capabilities in their path, not just their query.
    (
        re.compile(
            r"(?i)\b(https?://)(?:[^\s/?#\"'<>]+@)?"
            r"((?:[a-z0-9-]+\.)*dedicon\.nl(?::[0-9]+)?)"
            r"(?=[/?#\s\"'<>]|$)(?:[/?#][^\s\"'<>]*)?"
        ),
        rf"\1\2/{_REDACTED}",
    ),
    (re.compile(r"(?i)(https?://)[^\s/?#<>]+@"), rf"\1{_REDACTED}@"),
    # Authorization: Bearer xyz / Basic xyz, and bare "Bearer xyz".
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}"), rf"\1 {_REDACTED}"),
    # Cookie / Set-Cookie headers: everything up to the end of the line.
    (re.compile(r"(?im)\b((?:set-)?cookie)\s*[:=]\s*[^\r\n]+"), rf"\1: {_REDACTED}"),
    # key=value / key: value / "key": "value" for secret-looking keys.
    (
        re.compile(
            r"(?i)([\"']?\b[\w-]*(?:api[_-]?key|token|secret|passw(?:or)?d|passwd|pwd|"
            r"credential|session(?:id)?|auth(?:orization)?|signature|sig)\b[\"']?\s*[:=]\s*)"
            r"(\"[^\"]*\"|'[^']*'|[^\s,;&\"'}]+)"
        ),
        rf"\1{_REDACTED}",
    ),
    # Google API keys anywhere (also when truncated).
    (re.compile(r"AIza[0-9A-Za-z_-]{10,}"), _REDACTED),
    # URL query strings and fragments (signed URLs carry tokens there).
    (re.compile(r"(?i)\b(https?://[^\s?#\"'<>]+)[?#][^\s\"'<>]*"), rf"\1?{_REDACTED}"),
)


def sanitize(text: str, secrets: Iterable[str] = ()) -> str:
    """Remove known secret values and secret-shaped substrings."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, _REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


@dataclass(frozen=True)
class LogEntry:
    seq: int
    """Monotonic per process, starting at 1; the paging cursor."""
    created: float
    """``time.time()`` of the record."""
    level: str
    levelno: int
    logger: str
    message: str
    """Formatted (including any traceback), truncated and sanitized."""


@dataclass(frozen=True)
class LogPage:
    instance_id: str
    """Random ring identity; sequence cursors never cross process/ring replacement."""
    entries: tuple[LogEntry, ...]
    """Ascending by ``seq``."""
    newest_seq: int
    """The newest sequence number in the ring (0 when empty), filtered or not."""
    oldest_seq: int
    """The oldest still retained (0 when empty)."""
    dropped: int
    """Entries evicted since startup because the ring was full."""
    more_before: bool
    """Matching entries older than this page are still retained."""
    more_after: bool
    """Matching entries newer than this page are retained (only with ``after``)."""


class LogRing(logging.Handler):
    """Thread-safe, fixed-capacity ring of sanitized log entries."""

    def __init__(
        self,
        capacity: int = DEFAULT_CAPACITY,
        *,
        secrets: Iterable[str] = (),
        level: int = logging.NOTSET,
    ) -> None:
        super().__init__(level)
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.instance_id = token_hex(8)
        self._entries: deque[LogEntry] = deque(maxlen=capacity)
        self._secrets = tuple(secret for secret in secrets if len(secret) >= 4)
        self._seq = 0
        self._dropped = 0
        self._ring_lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
            if record.exc_info:
                text = f"{text}\n{logging.Formatter().formatException(record.exc_info)}"
            elif record.exc_text:
                text = f"{text}\n{record.exc_text}"
            if record.stack_info:
                text = f"{text}\n{record.stack_info}"
            # Exact secrets go first, on the whole text (a cut could leave a prefix);
            # then cap the regex work, then the stored size (redaction can grow it).
            for secret in self._secrets:
                text = text.replace(secret, _REDACTED)
            text = sanitize(text[: MAX_MESSAGE_CHARS + 1])
            if len(text) > MAX_MESSAGE_CHARS:
                text = text[:MAX_MESSAGE_CHARS] + " …"
        except Exception:  # a broken record must never break the caller
            text = "‹logregel kon niet worden opgemaakt›"
        with self._ring_lock:
            self._seq += 1
            if len(self._entries) == self._entries.maxlen:
                self._dropped += 1
            self._entries.append(
                LogEntry(
                    seq=self._seq,
                    created=record.created,
                    level=sanitize(record.levelname, self._secrets)[:20],
                    levelno=record.levelno,
                    logger=sanitize(record.name, self._secrets)[:160],
                    message=text,
                )
            )

    def query(
        self,
        *,
        min_level: int = logging.NOTSET,
        text: str = "",
        after: int | None = None,
        before: int | None = None,
        limit: int = PAGE_LIMIT,
    ) -> LogPage:
        """Matching entries, ascending.

        ``after`` (incremental fetch) returns the oldest matches newer than the
        cursor; otherwise the newest matches older than ``before`` (or the
        newest overall). ``text`` is a case-insensitive substring of the
        logger name or message. At most ``min(limit, PAGE_LIMIT)`` entries.
        """
        limit = max(1, min(limit, PAGE_LIMIT))
        with self._ring_lock:
            snapshot = tuple(self._entries)
            dropped = self._dropped
        needle = text.casefold()

        def matches(entry: LogEntry) -> bool:
            return entry.levelno >= min_level and (
                not needle
                or needle in entry.message.casefold()
                or needle in entry.logger.casefold()
            )

        selected = [entry for entry in snapshot if matches(entry)]
        if after is not None:
            newer = [entry for entry in selected if entry.seq > after]
            entries = newer[:limit]
            more_after = len(newer) > limit
            more_before = len(newer) < len(selected)
        else:
            if before is not None:
                selected = [entry for entry in selected if entry.seq < before]
            entries = selected[-limit:]
            more_after = False
            more_before = len(selected) > limit
        return LogPage(
            instance_id=self.instance_id,
            entries=tuple(entries),
            newest_seq=snapshot[-1].seq if snapshot else 0,
            oldest_seq=snapshot[0].seq if snapshot else 0,
            dropped=dropped,
            more_before=more_before,
            more_after=more_after,
        )
