"""Spoken answers through the real time tool, with a frozen host clock."""

from datetime import UTC, datetime, timedelta, timezone, tzinfo
from unittest.mock import patch

import pytest

from jaapje.provenance import CallContext
from jaapje.tools import get_time


def _answer(instant: datetime) -> str:
    context = CallContext(
        input_at=instant - timedelta(minutes=1),
        run_id="run",
        session_id="session",
        turn_id="turn",
        call_id="call",
        actor="agent",
    )

    def now(tz: tzinfo | None = None) -> datetime:
        return instant.astimezone(tz or UTC)

    with patch("jaapje.tools.datetime") as clock:
        clock.now.side_effect = now
        return get_time({}, context)


@pytest.mark.parametrize(
    ("minute", "spoken"),
    list(
        enumerate(
            [
                "zeven uur",
                "één minuut over zeven",
                "twee over zeven",
                "drie over zeven",
                "vier over zeven",
                "vijf over zeven",
                "zes over zeven",
                "zeven over zeven",
                "acht over zeven",
                "negen over zeven",
                "tien over zeven",
                "elf over zeven",
                "twaalf over zeven",
                "dertien over zeven",
                "veertien over zeven",
                "kwart over zeven",
                "veertien voor half acht",
                "dertien voor half acht",
                "twaalf voor half acht",
                "elf voor half acht",
                "tien voor half acht",
                "negen voor half acht",
                "acht voor half acht",
                "zeven voor half acht",
                "zes voor half acht",
                "vijf voor half acht",
                "vier voor half acht",
                "drie voor half acht",
                "twee voor half acht",
                "één minuut voor half acht",
                "half acht",
                "één minuut over half acht",
                "twee over half acht",
                "drie over half acht",
                "vier over half acht",
                "vijf over half acht",
                "zes over half acht",
                "zeven over half acht",
                "acht over half acht",
                "negen over half acht",
                "tien over half acht",
                "elf over half acht",
                "twaalf over half acht",
                "dertien over half acht",
                "veertien over half acht",
                "kwart voor acht",
                "veertien voor acht",
                "dertien voor acht",
                "twaalf voor acht",
                "elf voor acht",
                "tien voor acht",
                "negen voor acht",
                "acht voor acht",
                "zeven voor acht",
                "zes voor acht",
                "vijf voor acht",
                "vier voor acht",
                "drie voor acht",
                "twee voor acht",
                "één minuut voor acht",
            ]
        )
    ),
)
def test_every_minute_of_the_reported_hour(minute: int, spoken: str):
    instant = datetime(2026, 12, 25, 18, minute, 58, tzinfo=UTC)
    assert (
        _answer(instant) == f"Vandaag is het vrijdag 25 december 2026. Het is {spoken} 's avonds."
    )


@pytest.mark.parametrize(
    ("hour", "spoken"),
    list(
        enumerate(
            [
                "twaalf uur 's nachts",
                "één uur 's nachts",
                "twee uur 's nachts",
                "drie uur 's nachts",
                "vier uur 's nachts",
                "vijf uur 's nachts",
                "zes uur 's ochtends",
                "zeven uur 's ochtends",
                "acht uur 's ochtends",
                "negen uur 's ochtends",
                "tien uur 's ochtends",
                "elf uur 's ochtends",
                "twaalf uur 's middags",
                "één uur 's middags",
                "twee uur 's middags",
                "drie uur 's middags",
                "vier uur 's middags",
                "vijf uur 's middags",
                "zes uur 's avonds",
                "zeven uur 's avonds",
                "acht uur 's avonds",
                "negen uur 's avonds",
                "tien uur 's avonds",
                "elf uur 's avonds",
            ]
        )
    ),
)
def test_summer_hours(hour: int, spoken: str):
    instant = datetime(2026, 7, 1, hour, tzinfo=timezone(timedelta(hours=2)))
    assert _answer(instant) == f"Vandaag is het woensdag 1 juli 2026. Het is {spoken}."


@pytest.mark.parametrize(
    ("utc", "date", "spoken"),
    [
        ("2025-12-31T23:00", "donderdag 1 januari 2026", "twaalf uur 's nachts"),
        ("2024-02-29T22:59", "donderdag 29 februari 2024", "één minuut voor twaalf 's nachts"),
        ("2026-03-29T00:59", "zondag 29 maart 2026", "één minuut voor twee 's nachts"),
        ("2026-03-29T01:00", "zondag 29 maart 2026", "drie uur 's nachts"),
        ("2026-04-01T09:45", "woensdag 1 april 2026", "kwart voor twaalf 's middags"),
        ("2026-05-01T03:30", "vrijdag 1 mei 2026", "half zes 's ochtends"),
        ("2026-06-01T10:51", "maandag 1 juni 2026", "negen voor één 's middags"),
        ("2026-07-01T15:40", "woensdag 1 juli 2026", "tien over half zes 's avonds"),
        ("2026-08-01T21:30", "zaterdag 1 augustus 2026", "half twaalf 's nachts"),
        ("2026-08-31T22:15", "dinsdag 1 september 2026", "kwart over twaalf 's nachts"),
        ("2026-10-25T00:30", "zondag 25 oktober 2026", "half drie 's nachts"),
        ("2026-10-25T01:30", "zondag 25 oktober 2026", "half drie 's nachts"),
        ("2026-10-25T02:05", "zondag 25 oktober 2026", "vijf over drie 's nachts"),
        ("2026-11-01T11:00", "zondag 1 november 2026", "twaalf uur 's middags"),
        ("2026-12-25T11:51", "vrijdag 25 december 2026", "negen voor één 's middags"),
        ("2026-12-31T22:55", "donderdag 31 december 2026", "vijf voor twaalf 's nachts"),
    ],
)
def test_amsterdam_calendar_and_hour_rollover(utc: str, date: str, spoken: str):
    instant = datetime.fromisoformat(utc + "Z")
    assert _answer(instant) == f"Vandaag is het {date}. Het is {spoken}."
