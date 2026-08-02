"""F6 — Silent-failure forbid-list tests.

Each test asserts that a forbidden pattern (from ``mental-model/pitfalls.md``)
raises its named typed error, rather than returning a silent empty result,
a sentinel row, or silently clamping an argument.

These tests use faked HTML/JSON — no live NRC access required.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from providers.nrc.module.exceptions import (
    ArgumentError,
    AuthError,
    DriftError,
    EmptyResultError,
)
from providers.nrc.module.nrc import NRCClient
from providers.nrc.module.parsing import extract_audio, extract_body, parse_jsonld

# ----------------------------------------------------------------- helpers


class FakeResponse:
    def __init__(self, *, text: str = "", json_data: object = None, status_code: int = 200) -> None:
        self._text = text
        self._json = json_data
        self.status_code = status_code

    @property
    def text(self) -> str:
        return self._text

    def json(self) -> object:
        if self._json is None:
            raise ValueError("no JSON")
        return self._json


def _make_client_with_fake_transport(fake_get_responses: dict[str, FakeResponse]) -> NRCClient:
    """Create an NRCClient whose Transport.get returns faked responses by URL substring."""
    client = NRCClient(transport=object(), cache_dir=Path("/tmp/nrc-test-cache"))  # type: ignore[arg-type]

    def fake_get(url: str, *, params=None) -> FakeResponse:
        for key, resp in fake_get_responses.items():
            if key in url:
                return resp
        return FakeResponse(text="<html></html>", status_code=404)

    client._transport = type(  # noqa: SLF001
        "FakeTransport",
        (),
        {
            "get": staticmethod(fake_get),
            "download": staticmethod(lambda url, dest: None),
            "cookies": property(lambda self: {}),
            "rate_limiter": property(lambda self: None),
        },
    )()
    # Bypass session management in tests
    client._session = type(  # noqa: SLF001
        "FakeSession",
        (),
        {
            "has_cookie": staticmethod(lambda: True),
            "load_cached": staticmethod(lambda: False),
            "check_valid": staticmethod(lambda: True),
            "ensure_session": staticmethod(lambda: None),
        },
    )()
    return client


VALID_ARTICLE_HTML = """
<html><head>
<script type="application/ld+json">
{"@type": "BackgroundNewsArticle", "headline": "Test", "description": "Lead text",
 "datePublished": "2026-06-21T09:00:00Z", "dateModified": "2026-06-22T07:00:00Z",
 "author": [{"@type": "Person", "name": "Test Author", "url": "/auteur/test/"}],
 "articleSection": "binnenland", "keywords": ["topic"],
 "isAccessibleForFree": false}
</script>
</head><body>
<div class="googlebot-article-content">
<p>First paragraph of the article body.</p>
<p>Second paragraph of the article body.</p>
<p>Third paragraph of the article body.</p>
</div>
</body></html>
"""

PREMIUM_TRUNCATED_HTML = """
<html><head>
<script type="application/ld+json">
{"@type": "NewsArticle", "headline": "Premium", "description": "Lead",
 "isAccessibleForFree": false, "articleSection": "economie"}
</script>
</head><body>
<div class="googlebot-article-content">
<p>Only the lead paragraph is visible without subscription.</p>
</div>
</body></html>
"""

NO_BODY_CONTAINER_HTML = """
<html><head>
<script type="application/ld+json">
{"@type": "NewsArticle", "headline": "Broken", "description": "Lead",
 "isAccessibleForFree": true, "articleSection": "binnenland"}
</script>
</head><body>
<div class="some-other-class"><p>Body moved elsewhere.</p></div>
</body></html>
"""

ARTICLE_WITH_AUDIO_HTML = """
<html><head>
<script type="application/ld+json">
{"@type": "AnalysisNewsArticle", "headline": "Audio Article", "description": "Lead",
 "isAccessibleForFree": true, "articleSection": "buitenland"}
</script>
</head><body>
<dmt-audioplayer class="player" src="https://static.nrc.nl/tts/12345-20260622-073333.mp3" duration="676"></dmt-audioplayer>
<div class="googlebot-article-content"><p>Body paragraph.</p></div>
</body></html>
"""

ARTICLE_NO_AUDIO_HTML = """
<html><head>
<script type="application/ld+json">
{"@type": "NewsArticle", "headline": "No Audio", "description": "Lead",
 "isAccessibleForFree": true, "articleSection": "binnenland"}
</script>
</head><body>
<div class="googlebot-article-content"><p>Body paragraph.</p></div>
</body></html>
"""


# ---------------------------------------------------- P3: JSON-LD subtypes


class TestJSONLDSubtypeMatching:
    """P3 — JSON-LD @type exact-match silently drops most articles.

    The parser must match @type by *suffix* (endswith 'NewsArticle'),
    not by exact equality.  An exact match would drop BackgroundNewsArticle,
    AnalysisNewsArticle, etc.
    """

    @pytest.mark.parametrize(
        "jsonld_type",
        [
            "NewsArticle",
            "BackgroundNewsArticle",
            "AnalysisNewsArticle",
            "ReportageNewsArticle",
            "OpinionNewsArticle",
        ],
    )
    def test_subtype_is_not_dropped(self, jsonld_type: str) -> None:
        html = f'<html><head><script type="application/ld+json">{{"@type": "{jsonld_type}", "headline": "T"}}</script></head></html>'
        data = parse_jsonld(html)
        assert data["@type"] == jsonld_type

    def test_no_jsonld_raises_drift(self) -> None:
        with pytest.raises(DriftError) as exc_info:
            parse_jsonld("<html><head></head></html>")
        assert exc_info.value.code == "nrc.drift"


# ---------------------------------------------------- P1: paywall truncation


class TestPaywallTruncation:
    """P1 — BODY_TRUNCATED_ON_PREMIUM_ARTICLE.

    A premium article (isAccessibleForFree: false) with ≤1 body paragraph
    must raise AuthError, not return a silently-truncated body.
    """

    def test_premium_truncated_raises_auth_error(self) -> None:
        client = _make_client_with_fake_transport(
            {
                "nieuws": FakeResponse(text=PREMIUM_TRUNCATED_HTML),
            }
        )
        with pytest.raises(AuthError) as exc_info:
            client.get(article_url="https://www.nrc.nl/nieuws/2026/06/21/test-a9999999")
        assert exc_info.value.code == "nrc.auth"
        assert exc_info.value.retry == "reauthenticate"

    def test_non_premium_short_body_returns_normally(self) -> None:
        """A free article with 1 paragraph is valid (not a paywall truncation)."""
        html = VALID_ARTICLE_HTML.replace(
            '"isAccessibleForFree": false', '"isAccessibleForFree": true'
        )
        html = html.replace(
            "<p>Second paragraph of the article body.</p>\n<p>Third paragraph of the article body.</p>",
            "",
        )
        client = _make_client_with_fake_transport({"nieuws": FakeResponse(text=html)})
        result = client.get(article_url="https://www.nrc.nl/nieuws/2026/06/21/test-a9999999")
        assert len(result["body"]) == 1


# ---------------------------------------------------- P9: no body container


class TestNoBodyContainer:
    """P9 / DriftError — the body container is absent on a text article.

    Must raise DriftError, not return an empty body list silently.
    """

    def test_missing_body_container_raises_drift(self) -> None:
        with pytest.raises(DriftError) as exc_info:
            extract_body(NO_BODY_CONTAINER_HTML)
        assert exc_info.value.code == "nrc.drift"


# ---------------------------------------------------- P6: unknown katern


class TestUnknownKatern:
    """P6 — UNKNOWN_KATEREN_NAME.

    A website-only section name (e.g. 'Den Haag') must raise ArgumentError,
    not silently return an empty list.
    """

    @pytest.mark.parametrize("bad_section", ["Den Haag", "Boeken", "Leven", "Carrière", "Unknown"])
    def test_website_only_section_raises_argument_error(self, bad_section: str) -> None:
        client = _make_client_with_fake_transport({})
        with pytest.raises(ArgumentError) as exc_info:
            client.list_articles(edition_date="2026-06-22", section=bad_section)
        assert exc_info.value.code == "nrc.argument"


# ---------------------------------------------------- P8: empty section


class TestEmptySection:
    """P8 — EMPTY_SECTION_RETURNED_AS_SUCCESS.

    A section that exists but has no articles must raise EmptyResultError,
    not return an empty articles array as success.
    """

    def test_bare_section_raises_empty_result(self) -> None:
        edition_data = {
            "sections": [{"name": "Wetenschap", "document_ids": [], "pages": []}],
            "pages": [],
            "paperheadlines": [],
        }
        client = _make_client_with_fake_transport(
            {
                "de/data/NH": FakeResponse(json_data=edition_data),
            }
        )
        with pytest.raises(EmptyResultError) as exc_info:
            client.list_articles(edition_date="2026-06-22", section="Wetenschap")
        assert exc_info.value.code == "nrc.empty_result"


# ---------------------------------------------------- arg clamping forbid


class TestNoSilentArgClamping:
    """No silent argument clamping — invalid inputs raise ArgumentError."""

    @pytest.mark.parametrize(
        "bad_date",
        ["2026-6-22", "22-06-2026", "2026/06/22", "not-a-date", "2026-13-01"],
    )
    def test_invalid_edition_date_raises(self, bad_date: str) -> None:
        client = _make_client_with_fake_transport({})
        with pytest.raises(ArgumentError):
            client.list_sections(edition_date=bad_date)

    def test_pre_1970_date_raises(self) -> None:
        client = _make_client_with_fake_transport({})
        with pytest.raises(ArgumentError) as exc_info:
            client.list_sections(edition_date="1969-12-31")
        assert "1970" in str(exc_info.value)

    def test_negative_limit_raises(self) -> None:
        client = _make_client_with_fake_transport({})
        with pytest.raises(ArgumentError):
            client.list_editions(limit=0)

    def test_empty_search_query_raises(self) -> None:
        client = _make_client_with_fake_transport({})
        with pytest.raises(ArgumentError):
            client.search(query="")

    def test_whitespace_search_query_raises(self) -> None:
        client = _make_client_with_fake_transport({})
        with pytest.raises(ArgumentError):
            client.search(query="   ")

    def test_invalid_article_url_raises(self) -> None:
        client = _make_client_with_fake_transport({})
        with pytest.raises(ArgumentError):
            client.get(article_url="https://www.nrc.nl/no-article-id-here")


# ---------------------------------------------------- no sentinel rows


class TestNoSentinelRows:
    """No sentinel/placeholder rows in output."""

    def test_list_editions_no_sentinels(self) -> None:
        editions_json = [
            {
                "title": "maandag, 22 juni 2026",
                "href": "/krant/2026/06/22/",
                "frontpage": "https://images.nrc.nl/test.jpg",
                "published_at": "2026-06-22T00:00:00Z",
            }
        ]
        client = _make_client_with_fake_transport(
            {
                "de/data/NH": FakeResponse(json_data=editions_json),
            }
        )
        result = client.list_editions(limit=5)
        for ed in result["editions"]:
            assert ed["edition_date"] != ""
            assert ed["display_title"] != ""
            assert ed["title"] == "NRC"

    def test_get_body_no_sentinel_paragraphs(self) -> None:
        client = _make_client_with_fake_transport({"nieuws": FakeResponse(text=VALID_ARTICLE_HTML)})
        result = client.get(article_url="https://www.nrc.nl/nieuws/2026/06/21/test-a9999999")
        for para in result["body"]:
            assert para != ""
            assert "sentinel" not in para.lower()
            assert len(para) > 10


# ---------------------------------------------------- play fallback (O5)


class TestPlayFallback:
    """O5 — no Luister-versie raises EmptyResultError with fallback_to_get retry."""

    def test_no_audio_raises_empty_result_with_fallback(self) -> None:
        client = _make_client_with_fake_transport(
            {"nieuws": FakeResponse(text=ARTICLE_NO_AUDIO_HTML)}
        )
        with pytest.raises(EmptyResultError) as exc_info:
            client.play(article_url="https://www.nrc.nl/nieuws/2026/06/21/test-a9999999")
        assert exc_info.value.code == "nrc.empty_result"
        assert exc_info.value.retry == "fallback_to_get"

    def test_audio_extracted_from_custom_element(self) -> None:
        audio = extract_audio(ARTICLE_WITH_AUDIO_HTML)
        assert audio is not None
        assert audio.url == "https://static.nrc.nl/tts/12345-20260622-073333.mp3"
        assert audio.duration_seconds == 676

    def test_no_audio_returns_none_not_error(self) -> None:
        """extract_audio returns None (not an error) — the empty case is legitimate."""
        assert extract_audio(ARTICLE_NO_AUDIO_HTML) is None


# ---------------------------------------------------- protocol-leak check


class TestNoProtocolLeak:
    """No raw HTML/protocol chunks in the body output."""

    def test_body_paragraphs_are_plain_text(self) -> None:
        client = _make_client_with_fake_transport({"nieuws": FakeResponse(text=VALID_ARTICLE_HTML)})
        result = client.get(article_url="https://www.nrc.nl/nieuws/2026/06/21/test-a9999999")
        for para in result["body"]:
            assert "<" not in para
            assert ">" not in para
            assert "&lt;" not in para
            assert "&amp;" not in para
