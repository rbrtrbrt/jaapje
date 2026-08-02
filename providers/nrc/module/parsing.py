"""Parsing layer: extract body, metadata, and audio URL from article HTML.

Three runtime selectors (``spec/binding-spec.md`` E3, ``recon/selectors.md``):

1. ``.googlebot-article-content p`` — Body paragraphs (SEO-facing, named in JSON-LD).
2. ``dmt-audioplayer[src]`` — Luister-versie MP3 URL + ``duration`` attribute.
3. ``script[type="application/ld+json"]`` — schema.org ``*NewsArticle`` metadata.

Critical (pitfall P3): the JSON-LD ``@type`` is matched by *suffix*
(``...NewsArticle``), never by exact equality — NRC uses subtypes
(``BackgroundNewsArticle``, ``AnalysisNewsArticle``, …).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, cast

from selectolax.parser import HTMLParser

from providers.nrc.module.exceptions import DriftError


@dataclass
class ArticleMetadata:
    headline: str = ""
    lead: str = ""
    byline: list[dict[str, str]] = field(default_factory=lambda: list[dict[str, str]]())
    section: str = ""
    kicker: str = ""
    published_at: str = ""
    modified_at: str = ""
    is_accessible_for_free: bool | None = None

    @property
    def is_premium(self) -> bool:
        return self.is_accessible_for_free is False


def parse_jsonld(html: str) -> dict[str, Any]:
    """Parse the article's JSON-LD ``*NewsArticle`` block.

    Raises :class:`DriftError` if no JSON-LD block is found or no ``@type``
    ending in ``NewsArticle`` is present — every article page carries one
    (``recon/selectors.md`` §3, verified 3/3).
    """
    tree = HTMLParser(html)
    blocks: list[dict[str, Any]] = []
    for node in tree.css('script[type="application/ld+json"]'):
        raw = node.text()
        if not raw or not raw.strip():
            continue
        try:
            data: object = json.loads(raw)
        except json.JSONDecodeError:
            continue
        items = cast(list[object], data) if isinstance(data, list) else [data]
        blocks.extend(cast(dict[str, Any], item) for item in items if isinstance(item, dict))

    article = next(
        (
            b
            for b in blocks
            if isinstance(b.get("@type"), str) and b["@type"].endswith("NewsArticle")
        ),
        None,
    )
    if article is None:
        raise DriftError(
            "No JSON-LD *NewsArticle block found on the article page; "
            "the structured-data contract has drifted."
        )
    return article


def extract_metadata(jsonld: dict[str, Any]) -> ArticleMetadata:
    """Map JSON-LD fields to :class:`ArticleMetadata`."""
    authors_value: object = jsonld.get("author", [])
    if isinstance(authors_value, dict):
        authors_raw = [cast(dict[str, Any], authors_value)]
    elif isinstance(authors_value, list):
        authors_raw = [
            cast(dict[str, Any], author)
            for author in cast(list[object], authors_value)
            if isinstance(author, dict)
        ]
    else:
        authors_raw = []
    byline = [{"name": str(a.get("name", "")), "url": str(a.get("url", ""))} for a in authors_raw]
    keywords_value: object = jsonld.get("keywords", [])
    if isinstance(keywords_value, str):
        keywords = [keywords_value]
    elif isinstance(keywords_value, list):
        keywords = [
            keyword for keyword in cast(list[object], keywords_value) if isinstance(keyword, str)
        ]
    else:
        keywords = []
    accessible_value: object = jsonld.get("isAccessibleForFree")
    accessible = accessible_value if isinstance(accessible_value, bool) else None
    return ArticleMetadata(
        headline=str(jsonld.get("headline", "")),
        lead=str(jsonld.get("description", "")),
        byline=byline,
        section=str(jsonld.get("articleSection", "")),
        kicker=keywords[0] if keywords else "",
        published_at=str(jsonld.get("datePublished", "")),
        modified_at=str(jsonld.get("dateModified", "")),
        is_accessible_for_free=accessible,
    )


def extract_body(html: str) -> list[str]:
    """Extract ordered Body paragraphs from ``.googlebot-article-content``.

    Returns an empty list if the container is present but empty (the caller
    decides whether that is a paywall-truncation drift signal — see
    :func:`~providers.nrc.module.nrc.NRCClient.get`).

    Raises :class:`DriftError` if the container is entirely absent — every
    article page has it (named in JSON-LD ``hasPart[].cssSelector``).
    """
    tree = HTMLParser(html)
    container = tree.css_first(".googlebot-article-content")
    if container is None:
        raise DriftError(
            "The .googlebot-article-content container is absent; "
            "the body-selector contract has drifted."
        )
    return [p.text(strip=True) for p in container.css("p") if p.text(strip=True)]


_AUDIO_PLAYER_RE = re.compile(
    r'<dmt-audioplayer\b[^>]*\ssrc="([^"]+\.mp3)"[^>]*>',
    re.IGNORECASE,
)
_DURATION_RE = re.compile(r'\sduration="(\d+)"', re.IGNORECASE)


@dataclass
class AudioInfo:
    url: str
    duration_seconds: int | None = None


def extract_audio(html: str) -> AudioInfo | None:
    """Extract the Luister-versie MP3 URL + duration from ``<dmt-audioplayer>``.

    Returns ``None`` when no audio player with a non-empty ``src`` is found —
    the documented empty case (illustrations, ~8% of text-bearing articles).
    The caller raises :class:`EmptyResultError` for the fallback-to-get path.
    """
    match = _AUDIO_PLAYER_RE.search(html)
    if match is None:
        return None
    url = match.group(1)
    dur_match = _DURATION_RE.search(match.group(0))
    duration = int(dur_match.group(1)) if dur_match else None
    return AudioInfo(url=url, duration_seconds=duration)
