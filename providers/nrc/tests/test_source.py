"""Behavioral fixtures for the rebuilt source; no external network or account state."""

from __future__ import annotations

import asyncio
import json
import stat
from urllib.parse import parse_qs, urlsplit

import pytest
from selectolax.parser import HTMLParser

from providers.nrc.module import source as source_module
from providers.nrc.module.contracts import NRCError, Unavailable
from providers.nrc.module.source import Source
from providers.nrc.module.source_parsing import (
    editorial_blocks,
    parse_edition,
    parse_index,
    safe_url,
)


class Reply:
    def __init__(self, url, value, status=200, content_type="application/json", headers=None):
        self.url = url
        self.status_code = status
        self.content = value.encode() if isinstance(value, str) else json.dumps(value).encode()
        self.text = self.content.decode()
        self.headers = {"content-type": content_type, **(headers or {})}
        self.closed = False

    async def aclose(self):
        self.closed = True

    async def aiter_content(self):
        yield self.content[:4]
        yield self.content[4:]


class ScriptedSource(Source):
    def __init__(self, root, script, **credentials):
        super().__init__(root, **credentials)
        self.script = list(script)
        self.calls = []

    async def _send(self, method, url, *, data=None, payload=None, stream=False):
        self.calls.append((method, url, data, payload))
        expected_method, expected_path, reply = self.script.pop(0)
        assert method == expected_method
        assert urlsplit(url).path == expected_path
        if isinstance(reply, Exception):
            raise reply
        return reply


def article_html(*, count=3):
    metadata = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": ["AnalysisNewsArticle"],
                "headline": "Een bronkop",
                "description": "De inleiding.",
                "url": "https://www.nrc.nl/nieuws/2026/10/17/bron-a123",
                "author": [{"name": "Auteur Een"}],
                "datePublished": "2026-10-17T08:00:00+02:00",
                "dateModified": "2026-10-17T09:00:00+02:00",
                "keywords": ["Europa", "type:analyse"],
                "isAccessibleForFree": False,
            }
        ],
    }
    return (
        '<body data-article-type="analyse" data-article-download-url="/de/data/download/article/123">'
        + (
            '<script type="application/ld+json">' + json.dumps(metadata) + "</script>"
            '<div class="googlebot-article-content">'
            + "<p>Een paragraaf met tekst.</p>"
            * count
            + "</div>"
            '<dmt-audioplayer duration="123" src="https://static.nrc.nl/tts/123-opaque.mp3"></dmt-audioplayer></body>'
        )
    )


def edition_fixture():
    return {
        "title": "Een zaterdagkrant",
        "sections": [
            {"name": "Voorpagina", "pages": ["101"], "document_ids": [10, 11]},
            {"name": "Weekend", "pages": ["302"], "document_ids": [10, 12, 13]},
            {"name": "Commerciële Uiting III", "pages": ["303"], "document_ids": [14]},
        ],
        "pages": [
            {
                "index": "101",
                "number": 1,
                "single_page_numbers": [1],
                "sections": ["Voorpagina"],
                "boxes": [{"document_id": 10}, {"document_id": 10}, {"document_id": 11}],
            },
            {
                "index": "302",
                "number": 8,
                "single_page_numbers": ["II", "III"],
                "is_spread": True,
                "sections": ["Weekend"],
                "boxes": [{"document_id": 10}, {"document_id": 12}, {"document_id": 13}],
            },
            {
                "index": "303",
                "number": 9,
                "sections": ["Commerciële Uiting III"],
                "boxes": [{"document_id": 14}],
            },
        ],
        "paperheadlines": [
            {
                "document_id": 10,
                "item": {
                    "article_id": 123,
                    "href": "/nieuws/2026/10/17/bron-a123",
                    "print_headline": "Papieren kop",
                    "article_type": "analyse",
                },
            },
            {"document_id": 11, "item": {"href": "/nieuwsbrief/", "headline": "Nieuwsbrief"}},
            {
                "document_id": 12,
                "item": {"href": "/nieuws/2026/10/17/tekening-a124", "article_type": "illustratie"},
            },
            {
                "document_id": 13,
                "item": {"href": "/nieuws/2026/10/17/puzzel-a125", "article_type": "puzzel"},
            },
            {"document_id": 14, "item": {"href": "/nieuws/2026/10/17/reclame-a126"}},
        ],
        "download": {"pdf_full": "/de/data/s3/hash/edition/NH-2026-10-17.pdf/file.pdf"},
    }


def test_dynamic_sections_order_dedup_occurrences_exclusions_and_real_print_labels():
    result = parse_edition(edition_fixture(), "2026-10-17")
    assert [s["name"] for s in result["sections"]] == [
        "Voorpagina",
        "Weekend",
        "Commerciële Uiting III",
    ]
    assert result["sections"][2]["non_editorial"] is True
    assert [a["article_id"] for a in result["articles"]] == ["a123"]
    assert result["articles"][0]["print_title"] == "Papieren kop"
    assert [(o["section"], o["page_id"]) for o in result["articles"][0]["occurrences"]] == [
        ("Voorpagina", "101"),
        ("Weekend", "302"),
    ]
    assert result["pages"][1]["print_labels"] == ["II", "III"]
    assert result["pages"][2]["print_label"] is None
    assert {e["reason"] for e in result["exclusions"]} == {
        "service_or_non_article",
        "image_only",
        "service_or_game",
        "non_editorial_section",
    }
    assert result["articles"][0]["audio"]["available"] is None


def test_editorial_order_inline_whitespace_lists_captions_and_nested_promotions():
    tree = HTMLParser("""<div class="googlebot-article-content">
      <p>Voor <a href="/">de Unie</a> en <em>EU</em>-landen.<br>Een nieuwe regel.</p>
      <h2>Een tussenkop</h2><div class="editorial-wrapper"><p>Doorgaan.</p>
      <ul><li>Eén punt<ul><li>Een subpunt</li></ul></li><li>Twee punten</li></ul></div>
      <figure><img src="https://images.nrc.nl/x"><figcaption><p>Een foto.</p></figcaption></figure>
      <div class="dmt-article-suggestion"><p>Lees ook: een ander artikel</p></div>
      <div class="dmt-preferred-source"><p>Maak NRC een voorkeursbron</p></div>
      <div class="dmt-quote"><p>Herhaalde uitgelichte tekst</p></div></div>""")
    blocks, exclusions = editorial_blocks(tree)
    assert [(b["kind"], b["text"]) for b in blocks] == [
        ("paragraph", "Voor de Unie en EU-landen. Een nieuwe regel."),
        ("heading", "Een tussenkop"),
        ("paragraph", "Doorgaan."),
        ("list_item", "Eén punt"),
        ("list_item", "Een subpunt"),
        ("list_item", "Twee punten"),
        ("caption", "Een foto."),
    ]
    assert len(exclusions) == 3
    assert len({b["block_id"] for b in blocks}) == len(blocks)


@pytest.mark.parametrize(
    "url",
    [
        "https://nrc.nl.attacker.invalid/tts/x",
        "https://evilnrc.nl/x",
        "http://www.nrc.nl/x",
        "https://www.nrc.nl@attacker.invalid/x",
        "https://www.nrc.nl:444/x",
        "https://www.nrc.nl\\@evil.invalid/x",
    ],
)
def test_all_source_addresses_are_nrc_https_only(url):
    with pytest.raises(NRCError):
        safe_url(url)


def test_index_rejects_wrong_month_instead_of_proving_false_absence():
    with pytest.raises(NRCError, match="requested month"):
        parse_index([{"href": "/krant/2026/10/17/"}], month="2025-09")


def test_cas_posts_successful_controls_execution_username_and_original_service(tmp_path):
    async def scenario():
        login_url = "https://login.nrc.nl/login?service=https://www.nrc.nl/login/"
        form = '<form action="/login"><input name="username"><input name="password" type="password"><input type="hidden" name="execution" value="one-time-flow"><input type="hidden" name="_eventId" value="submit"><input type="checkbox" name="rememberMe" checked><input name="ignore" disabled></form>'
        source = ScriptedSource(
            tmp_path,
            [
                ("GET", "/login-status", Reply("https://www.nrc.nl/login-status", {})),
                ("GET", "/login/", Reply(login_url, form, content_type="text/html")),
                ("POST", "/login", Reply("https://www.nrc.nl/", "ok", content_type="text/html")),
                (
                    "GET",
                    "/login-status",
                    Reply(
                        "https://www.nrc.nl/login-status",
                        {"uuid": "private-identity", "permissions": ["nrc-nl-premium"]},
                    ),
                ),
            ],
            username="private@example.invalid",
            password="private-password",
        )
        try:
            await source._authenticate()
            method, url, data, _ = source.calls[2]
            assert method == "POST"
            assert parse_qs(urlsplit(url).query)["service"] == ["https://www.nrc.nl/login/"]
            assert data["username"] == "private@example.invalid"
            assert data["execution"] == "one-time-flow"
            assert data["rememberMe"] == "on"
            assert "email" not in data and "ignore" not in data
            assert source.access["authentication"] == "authenticated"
            assert "private-identity" not in json.dumps(source.access)
        finally:
            await source.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("paragraphs", [1, 2, 35])
def test_paragraph_count_never_grants_entitlement(tmp_path, paragraphs):
    async def scenario():
        url = "https://www.nrc.nl/nieuws/2026/10/17/bron-a123"
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "GET",
                    "/login-status",
                    Reply(
                        "https://www.nrc.nl/login-status",
                        {"uuid": "private", "permissions": ["nrc-nl-premium"]},
                    ),
                ),
                (
                    "GET",
                    "/nieuws/2000/01/01/artikel-a123",
                    Reply(url, article_html(count=paragraphs), content_type="text/html"),
                ),
                (
                    "POST",
                    "/paywall-api/api/zephr",
                    Reply(
                        "https://www.nrc.nl/paywall-api/api/zephr",
                        {"subject": "paywall", "paywallId": "subscription-required"},
                    ),
                ),
            ],
        )
        try:
            article = await source.article("a123")
            assert article["access"]["authentication"] == "authenticated"
            assert article["access"]["entitlement"] == "denied"
            assert article["access"]["complete"] is False
            assert article["blocks"] == []
            assert article["version_id"] is None
            assert article["audio"]["available"] is True
        finally:
            await source.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "decision", [{"subject": "allow"}, {"subject": "topbanner", "paywallId": "nonblocking-banner"}]
)
def test_allow_decision_and_authorized_text_persist_for_network_free_restart(tmp_path, decision):
    async def scenario():
        url = "https://www.nrc.nl/nieuws/2026/10/17/bron-a123"
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "GET",
                    "/login-status",
                    Reply(
                        "https://www.nrc.nl/login-status",
                        {"uuid": "private", "permissions": ["nrc-nl-premium", "nrch-archief"]},
                    ),
                ),
                (
                    "GET",
                    "/nieuws/2000/01/01/artikel-a123",
                    Reply(url, article_html(count=1), content_type="text/html"),
                ),
                (
                    "POST",
                    "/paywall-api/api/zephr",
                    Reply("https://www.nrc.nl/paywall-api/api/zephr", decision),
                ),
            ],
        )
        try:
            article = await source.article("a123")
            assert article["access"]["complete"] is True
            assert len(article["blocks"]) == 1
            assert article["pdf_url"] == "https://www.nrc.nl/de/data/download/article/123"
            assert article["authors"] == ["Auteur Een"]
            assert stat.S_IMODE((tmp_path / "source").stat().st_mode) == 0o700
            assert stat.S_IMODE((tmp_path / "source" / "metadata.json").stat().st_mode) == 0o600
        finally:
            await source.close()
        restored = ScriptedSource(tmp_path, [])
        try:
            cached = restored.cached_article("a123")
            assert cached["version_id"] == article["version_id"]
            cached["title"] = "Caller mutation"
            assert restored.cached_article("a123")["title"] == "Een bronkop"
            assert restored.calls == []
        finally:
            await restored.close()

    asyncio.run(scenario())


def test_exact_absence_uses_month_index_and_never_probes_absent_day(tmp_path):
    async def scenario():
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "GET",
                    "/de/data/NH/2026/10/",
                    Reply(
                        "https://www.nrc.nl/de/data/NH/2026/10/", [{"href": "/krant/2026/10/17/"}]
                    ),
                )
            ],
        )
        try:
            result = await source.editions({"mode": "exact", "dates": ["2026-10-17", "2026-10-18"]})
            assert result[0]["availability"] == "available"
            assert result[1]["reason"] == "edition_absent"
            assert len(source.calls) == 1
        finally:
            await source.close()

    asyncio.run(scenario())


def test_index_failure_is_never_reclassified_as_edition_absent(tmp_path):
    async def scenario():
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "GET",
                    "/de/data/NH/2026/10/",
                    Reply("https://www.nrc.nl/de/data/NH/2026/10/", "failure", status=500),
                )
            ],
        )
        try:
            with pytest.raises(NRCError) as error:
                await source.edition("2026-10-18")
            assert error.value.code == "nrc.server"
        finally:
            await source.close()

    asyncio.run(scenario())


def test_adjacent_editions_use_available_members_not_calendar_subtraction(tmp_path):
    async def scenario():
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "GET",
                    "/de/data/NH/2025/09/",
                    Reply(
                        "https://www.nrc.nl/de/data/NH/2025/09/",
                        [
                            {"href": "/krant/2025/09/08/"},
                            {"href": "/krant/2025/09/06/"},
                            {"href": "/krant/2025/09/04/"},
                        ],
                    ),
                )
            ],
        )
        try:
            before = await source.editions({"mode": "previous", "anchor_date": "2025-09-08"})
            after = await source.editions({"mode": "next", "anchor_date": "2025-09-06"})
            assert before[0]["edition_date"] == "2025-09-06"
            assert after[0]["edition_date"] == "2025-09-08"
        finally:
            await source.close()

    asyncio.run(scenario())


def test_range_batches_are_bounded_and_resume_without_duplicate_month(tmp_path):
    async def scenario():
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "GET",
                    f"/de/data/NH/2025/{month:02d}/",
                    Reply(
                        f"https://www.nrc.nl/de/data/NH/2025/{month:02d}/",
                        [{"href": f"/krant/2025/{month:02d}/01/"}],
                    ),
                )
                for month in range(1, 13)
            ]
            + [
                (
                    "GET",
                    "/de/data/NH/2026/01/",
                    Reply(
                        "https://www.nrc.nl/de/data/NH/2026/01/", [{"href": "/krant/2026/01/02/"}]
                    ),
                )
            ],
        )
        try:
            query = {"mode": "range", "from": "2025-01-01", "through": "2026-01-31"}
            first = await source.editions(query)
            assert len(first) == 12 and len(source.calls) == 12
            assert source.discovery["complete"] is False
            assert source.discovery["next_cursor"] == "2026-01"
            second = await source.editions(
                {**query, "continuation": source.discovery["next_cursor"]}
            )
            assert [e["edition_date"] for e in second] == ["2026-01-02"]
            assert source.discovery["complete"] is True
        finally:
            await source.close()

    asyncio.run(scenario())


def test_redirect_destinations_are_validated_before_following_or_reposting_secrets(tmp_path):
    async def scenario():
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "POST",
                    "/login",
                    Reply(
                        "https://login.nrc.nl/login",
                        "",
                        status=307,
                        headers={
                            "location": "https://attacker.invalid/steal?ticket=private-ticket"
                        },
                    ),
                )
            ],
        )
        try:
            with pytest.raises(NRCError) as error:
                await source._request(
                    "POST", "https://login.nrc.nl/login", data={"password": "private-password"}
                )
            assert len(source.calls) == 1
            assert "private" not in str(error.value)
        finally:
            await source.close()

    asyncio.run(scenario())


def test_courtesy_gate_serializes_entire_requests_and_spaces_starts(tmp_path, monkeypatch):
    async def scenario():
        real_sleep = asyncio.sleep
        clock = [100.0]
        active = [0]
        starts = []

        class Session:
            async def request(self, method, url, **kwargs):
                active[0] += 1
                assert active[0] == 1
                starts.append(clock[0])
                await real_sleep(0)
                active[0] -= 1
                return Reply(url, {})

            async def close(self):
                pass

        async def sleep(seconds):
            clock[0] += seconds
            await real_sleep(0)

        source = Source(tmp_path)
        original = source._session
        source._session = Session()
        monkeypatch.setattr(source_module.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(source_module.asyncio, "sleep", sleep)
        try:
            await asyncio.gather(
                *(source._request("GET", f"https://www.nrc.nl/test/{n}") for n in range(3))
            )
            assert starts == [100.0, 102.0, 104.0]
        finally:
            await source.close()
            await original.close()

    asyncio.run(scenario())


def test_partial_download_does_not_replace_existing_destination(tmp_path):
    async def scenario():
        reply = Reply(
            "https://static.nrc.nl/tts/x.mp3",
            "partial",
            content_type="audio/mpeg",
            headers={"content-length": "100"},
        )
        source = ScriptedSource(tmp_path, [("GET", "/tts/x.mp3", reply)])
        destination = tmp_path / "existing.mp3"
        destination.write_bytes(b"previous complete artifact")
        try:
            with pytest.raises(NRCError) as error:
                await source.download("https://static.nrc.nl/tts/x.mp3", destination)
            assert error.value.code == "nrc.network"
            assert destination.read_bytes() == b"previous complete artifact"
            assert reply.closed
            assert not list(tmp_path.glob(".nrc-download-*"))
        finally:
            await source.close()

    asyncio.run(scenario())


def test_unavailable_edition_uses_authoritative_empty_month_and_no_day_request(tmp_path):
    async def scenario():
        source = ScriptedSource(
            tmp_path,
            [("GET", "/de/data/NH/2025/09/", Reply("https://www.nrc.nl/de/data/NH/2025/09/", []))],
        )
        try:
            with pytest.raises(Unavailable) as absent:
                await source.edition("2025-09-04")
            assert absent.value.reason == "edition_absent"
            assert absent.value.details["evidence"] == "authoritative_month_index"
            assert len(source.calls) == 1
        finally:
            await source.close()

    asyncio.run(scenario())


def test_archive_batch_never_claims_exhaustive_readable_archive(tmp_path):
    async def scenario():
        months = [
            "2026/10",
            "2026/09",
            "2026/08",
            "2026/07",
            "2026/06",
            "2026/05",
            "2026/04",
            "2026/03",
            "2026/02",
            "2026/01",
            "2025/12",
            "2025/11",
        ]
        script = [
            (
                "GET",
                "/de/data/NH/",
                Reply("https://www.nrc.nl/de/data/NH/", [{"href": "/krant/2026/10/17/"}]),
            )
        ]
        script.extend(
            (
                "GET",
                f"/de/data/NH/{month}/",
                Reply(f"https://www.nrc.nl/de/data/NH/{month}/", [{"href": f"/krant/{month}/01/"}]),
            )
            for month in months
        )
        source = ScriptedSource(tmp_path, script)
        try:
            values = await source.editions({"mode": "all_available"})
            assert len(values) == 12
            assert source.discovery["examined_months"] == 12
            assert source.discovery["complete"] is False
            assert source.discovery["exhausted"] is False
            assert source.discovery["next_cursor"] == "2025-10"
            assert (
                source.discovery["archive"]["readable_article_coverage"]
                == "not_exhaustively_verified"
            )
        finally:
            await source.close()

    asyncio.run(scenario())


def test_unknown_access_decision_does_not_treat_free_metadata_as_entitlement(tmp_path):
    async def scenario():
        html = article_html().replace('"isAccessibleForFree": false', '"isAccessibleForFree": true')
        url = "https://www.nrc.nl/nieuws/2026/10/17/bron-a123"
        source = ScriptedSource(
            tmp_path,
            [
                ("GET", "/login-status", Reply("https://www.nrc.nl/login-status", {})),
                (
                    "GET",
                    "/nieuws/2000/01/01/artikel-a123",
                    Reply(url, html, content_type="text/html"),
                ),
                (
                    "POST",
                    "/paywall-api/api/zephr",
                    Reply("https://www.nrc.nl/paywall-api/api/zephr", {}),
                ),
            ],
        )
        try:
            article = await source.article("a123")
            assert article["access"]["entitlement"] == "unknown"
            assert article["access"]["complete"] is False
            assert article["blocks"] == []
        finally:
            await source.close()

    asyncio.run(scenario())


def test_current_dates_latest_and_saturday_resolve_against_index(tmp_path, monkeypatch):
    from datetime import datetime

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 19, 12, tzinfo=tz)

    monkeypatch.setattr(source_module, "datetime", FixedDateTime)

    async def scenario():
        entries = [{"href": f"/krant/2026/10/{day}/"} for day in ["20", "19", "17", "16"]]
        source = ScriptedSource(
            tmp_path,
            [
                ("GET", "/de/data/NH/", Reply("https://www.nrc.nl/de/data/NH/", entries)),
                *[
                    (
                        "GET",
                        "/de/data/NH/2026/10/",
                        Reply("https://www.nrc.nl/de/data/NH/2026/10/", entries),
                    )
                    for _ in range(3)
                ],
            ],
        )
        try:
            assert (await source.editions({"mode": "latest"}))[0]["edition_date"] == "2026-10-20"
            assert (await source.editions({"mode": "today"}))[0]["edition_date"] == "2026-10-19"
            assert (await source.editions({"mode": "yesterday"}))[0]["availability"] == "absent"
            assert (await source.editions({"mode": "latest_saturday"}))[0][
                "edition_date"
            ] == "2026-10-17"
        finally:
            await source.close()

    asyncio.run(scenario())


def test_non_editorial_external_ad_link_is_excluded_not_fetched():
    data = edition_fixture()
    data["paperheadlines"][-1]["item"]["href"] = "https://advertiser.invalid/offer"
    parsed = parse_edition(data, "2026-10-17")
    assert [a["article_id"] for a in parsed["articles"]] == ["a123"]
    assert any(
        e["document_id"] == "14" and e["reason"] == "non_editorial_section"
        for e in parsed["exclusions"]
    )


def test_mismatched_edition_identity_cannot_be_cached_as_requested_date():
    data = edition_fixture()
    data["publication_date"] = "Fri, 16 Oct 2026 00:00:00 GMT"
    with pytest.raises(NRCError, match="does not match"):
        parse_edition(data, "2026-10-17")


def test_previously_denied_article_is_rechecked_after_restart(tmp_path):
    async def scenario():
        seed = Source(tmp_path)
        seed._state["articles"]["a123"] = {
            "article_id": "a123",
            "url": "https://www.nrc.nl/nieuws/2026/10/17/bron-a123",
            "metadata_complete": True,
            "version_id": None,
            "blocks": [],
            "access": {"entitlement": "denied", "complete": False},
            "occurrences": [],
        }
        seed._persist()
        await seed.close()
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "GET",
                    "/login-status",
                    Reply(
                        "https://www.nrc.nl/login-status",
                        {"uuid": "private", "permissions": ["nrc-nl-premium"]},
                    ),
                ),
                (
                    "GET",
                    "/nieuws/2026/10/17/bron-a123",
                    Reply(
                        "https://www.nrc.nl/nieuws/2026/10/17/bron-a123",
                        article_html(),
                        content_type="text/html",
                    ),
                ),
                (
                    "POST",
                    "/paywall-api/api/zephr",
                    Reply("https://www.nrc.nl/paywall-api/api/zephr", {"subject": "allow"}),
                ),
            ],
        )
        try:
            article = await source.article("a123")
            assert article["access"]["entitlement"] == "granted"
            assert article["access"]["complete"]
            assert article["version_id"] is not None
            assert len(article["blocks"]) == 3
        finally:
            await source.close()

    asyncio.run(scenario())


def test_cached_edition_recomputes_pdf_permission_after_login(tmp_path):
    async def scenario():
        seed = Source(tmp_path)
        seed._state["editions"]["2026-10-17"] = {
            "edition_date": "2026-10-17",
            "membership_loaded": True,
            "pdf_source": "https://www.nrc.nl/de/data/download/edition/20261017",
            "sections": [],
            "articles": [],
            "pages": [],
        }
        seed._persist()
        await seed.close()
        source = ScriptedSource(
            tmp_path,
            [
                (
                    "GET",
                    "/login-status",
                    Reply(
                        "https://www.nrc.nl/login-status",
                        {"uuid": "private", "permissions": ["nrch-archief"]},
                    ),
                ),
            ],
        )
        try:
            edition = await source.edition("2026-10-17")
            assert edition["pdf_url"] == edition["pdf_source"]
            assert source.cached_edition("2026-10-17")["pdf_url"] == edition["pdf_source"]
            assert len(source.calls) == 1
        finally:
            await source.close()

    asyncio.run(scenario())
