"""Bounded live logs (#88): the in-process log ring and the Logs page."""

import logging

from jaapje.admin import LogRing


def emit(ring: LogRing, message: str, level: int = logging.INFO, name: str = "jaapje.x") -> None:
    ring.handle(logging.LogRecord(name, level, __file__, 1, message, None, None))


def test_ring_keeps_only_the_newest_capacity_entries_with_increasing_cursors() -> None:
    ring = LogRing(capacity=3)
    for number in range(5):
        emit(ring, f"regel {number}")

    page = ring.query()

    assert [entry.message for entry in page.entries] == ["regel 2", "regel 3", "regel 4"]
    assert [entry.seq for entry in page.entries] == [3, 4, 5]
    assert page.dropped == 2


def test_query_filters_by_minimum_severity_and_case_insensitive_text() -> None:
    ring = LogRing()
    emit(ring, "Verbinding open", logging.INFO, "jaapje.agent")
    emit(ring, "Verbinding verbroken", logging.WARNING, "jaapje.agent")
    emit(ring, "Geheugen klaar", logging.ERROR, "jaapje.memory")

    warnings = ring.query(min_level=logging.WARNING)
    found = ring.query(text="VERBINDING")
    by_logger = ring.query(text="memory")

    assert [entry.message for entry in warnings.entries] == [
        "Verbinding verbroken",
        "Geheugen klaar",
    ]
    assert [entry.message for entry in found.entries] == ["Verbinding open", "Verbinding verbroken"]
    assert [entry.message for entry in by_logger.entries] == ["Geheugen klaar"]


def test_incremental_fetch_after_cursor_is_capped_and_reports_more() -> None:
    ring = LogRing()
    for number in range(1, 301):
        emit(ring, f"regel {number}")

    first = ring.query(after=0, limit=1000)
    second = ring.query(after=first.entries[-1].seq)
    older = ring.query(before=101)

    assert len(first.entries) == 200  # PAGE_LIMIT caps even a larger request
    assert (first.entries[0].seq, first.entries[-1].seq, first.more_after) == (1, 200, True)
    assert [entry.seq for entry in second.entries] == list(range(201, 301))
    assert (second.more_after, second.more_before) == (False, True)
    assert [entry.seq for entry in older.entries] == list(range(1, 101))
    assert older.newest_seq == 300


def test_secrets_are_sanitized_before_they_are_stored() -> None:
    ring = LogRing(secrets=["s3cr3t-wachtwoord"])
    lines = [
        "login met s3cr3t-wachtwoord mislukt",
        "GEMINI_API_KEY=AIzaSyA1234567890abcdefghijklmnopqrstu",
        "sleutel AIzaSyA1234567890abcdefghij in tekst",
        'body {"password": "hunter22", "user": "robert"}',
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "Cookie: sessionid=abc123; csrftoken=def456",
        "download https://cdn.example/boek.mp3?X-Amz-Signature=abcdef&Expires=99 klaar",
        "token: 0123456789abcdef api_key=xyz987",
    ]
    for line in lines:
        emit(ring, line, logging.ERROR)

    stored = "\n".join(entry.message for entry in ring.query().entries)

    for secret in (
        "s3cr3t-wachtwoord",
        "AIzaSy",
        "hunter22",
        "eyJhbGciOiJIUzI1NiJ9",
        "abc123",
        "def456",
        "X-Amz-Signature",
        "abcdef&",
        "0123456789abcdef",
        "xyz987",
    ):
        assert secret not in stored, secret
    assert "https://cdn.example/boek.mp3?" in stored  # the resource stays identifiable
    assert '"user": "robert"' in stored  # non-secret context is kept


def test_exception_tracebacks_are_kept_but_bounded_and_sanitized() -> None:
    ring = LogRing()
    logger = logging.getLogger("test.admin.logs.exc")
    logger.propagate = False
    logger.addHandler(ring)
    try:
        try:
            raise RuntimeError("password=geheim123 " + "x" * 5000)
        except RuntimeError:
            logger.exception("Verwerking mislukt")
    finally:
        logger.removeHandler(ring)

    (entry,) = ring.query().entries

    assert entry.message.startswith("Verwerking mislukt\nTraceback")
    assert "geheim123" not in entry.message
    assert len(entry.message) <= 2002
    assert (entry.level, entry.logger) == ("ERROR", "test.admin.logs.exc")


def test_url_credentials_and_logger_names_are_redacted_and_bounded() -> None:
    ring = LogRing(secrets=["private-value"])
    emit(ring, "https://user:private-password@example.com/path?token=secret",
         name="private-value." + "x" * 10000)
    (entry,) = ring.query().entries
    assert "private-password" not in entry.message and "user:" not in entry.message
    assert "secret" not in entry.message
    assert "private-value" not in entry.logger and len(entry.logger) <= 160


def test_dedicon_capability_paths_are_redacted_before_storage_not_just_query_tokens() -> None:
    ring = LogRing()
    for url in (
        "https://resources.dedicon.nl/contentEKT/private-capability/ncc.html",
        "https://RESOURCES.DEDICON.NL/contentEKT/other-capability/ncc.html?sig=hidden",
        "https://user:password@resources.dedicon.nl/contentEKT/third-capability/ncc.html",
    ):
        emit(ring, "reader " + url + " failed")
    stored = "\n".join(entry.message for entry in ring.query().entries)
    assert "resources.dedicon.nl/" in stored
    for secret in ("contentEKT", "capability", "ncc.html", "user:", "password", "sig="):
        assert secret not in stored
    assert stored.count("failed") == 3
