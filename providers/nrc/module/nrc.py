"""NRC Provider Module — main client implementing the canonical CLI contract.

Implements ``list`` / ``get`` / ``play`` / ``search`` (``spec/cli-contract.md``)
against NRC.nl, using the print-edition mental model (``mental-model/``).

The module is sync (blocking I/O); async integration with the ToolRegistry
is the H1 step's concern.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from providers.nrc.module.auth import SessionManager
from providers.nrc.module.exceptions import (
    ArgumentError,
    AuthError,
    DriftError,
    EmptyResultError,
    NotFoundError,
)
from providers.nrc.module.parsing import (
    extract_audio,
    extract_body,
    extract_metadata,
    parse_jsonld,
)
from providers.nrc.module.transport import Transport

BASE_URL = "https://www.nrc.nl"
EDITIONS_API = f"{BASE_URL}/de/data/NH/"
EDITION_DETAIL_API = f"{BASE_URL}/de/data/NH/{{year}}/{{month}}/{{day}}/"
SEARCH_API = f"{BASE_URL}/nrseek/search/keyword"

PRINT_KATEREN = [
    "Voorpagina",
    "In het nieuws",
    "Binnenland",
    "Buitenland",
    "Commerciële Uiting",
    "Economie",
    "Sport",
    "Wetenschap",
    "Opinie",
    "Achterpagina",
    "Cultuur",
]

NON_EDITORIAL_KATEREN = {"Commerciële Uiting"}

ARTICLE_ID_RE = re.compile(r"-a(\d+)(?:[/?#]|$)")

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "jaapje" / "nrc"

JsonObject = dict[str, Any]


@dataclass
class EditionRef:
    title: str
    edition_date: str
    display_title: str
    frontpage_image: str


class NRCClient:
    """The NRC binding client.

    Each operation returns a ``dict`` matching the success shape from
    ``spec/cli-contract.md``, or raises a typed exception from
    :mod:`providers.nrc.module.exceptions`.
    """

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        cache_dir: Path | str | None = None,
        cookie_cache_path: Path | str | None = None,
    ) -> None:
        self._transport = transport or Transport()
        self._cache_dir = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
        self._session = SessionManager(
            self._transport,
            cookie_cache_path=Path(cookie_cache_path) if cookie_cache_path else None,
        )

    @property
    def transport(self) -> Transport:
        return self._transport

    # ------------------------------------------------------------------ list

    def list_editions(self, *, title: str = "NRC", limit: int = 10) -> JsonObject:
        """O1 — List recent Editions (public API, no auth)."""
        if limit < 1:
            raise ArgumentError("limit must be >= 1")
        response = self._transport.get(EDITIONS_API)
        try:
            data = cast(object, response.json())
        except ValueError as exc:
            raise DriftError(f"Editions API returned non-JSON: {exc}") from exc
        if not isinstance(data, list):
            raise DriftError("Editions API did not return a JSON array.")
        items = cast(list[JsonObject], data)
        editions = [
            {
                "title": title,
                "edition_date": self._extract_edition_date(item),
                "display_title": item.get("title", ""),
                "frontpage_image": item.get("frontpage", ""),
            }
            for item in items[:limit]
        ]
        if not editions:
            raise DriftError("Editions API returned an empty array.")
        return {"editions": editions}

    def list_sections(self, *, edition_date: str, title: str = "NRC") -> JsonObject:
        """O2 — List the Sections (katernen) of an Edition (public API)."""
        edition_data = self._fetch_edition(edition_date)
        sections = []
        for i, sec in enumerate(edition_data.get("sections", []), start=1):
            name = sec.get("name", "")
            if not name:
                raise DriftError(f"Section at position {i} has no name.")
            doc_ids = sec.get("document_ids", [])
            sections.append(
                {
                    "name": name,
                    "order": i,
                    "article_count": len(doc_ids),
                    "non_editorial": name in NON_EDITORIAL_KATEREN,
                }
            )
        if not sections:
            raise DriftError("Edition has zero sections (invariant E2 violated).")
        return {
            "edition": {"title": title, "edition_date": edition_date},
            "sections": sections,
        }

    def list_articles(self, *, edition_date: str, section: str, title: str = "NRC") -> JsonObject:
        """O3 — List Articles in a Section of an Edition (public API)."""
        if section not in PRINT_KATEREN:
            raise ArgumentError(
                f"'{section}' is not a print katern. Valid: {', '.join(PRINT_KATEREN)}"
            )
        edition_data = self._fetch_edition(edition_date)
        section_obj = self._find_section(edition_data, section)
        if section_obj is None:
            raise NotFoundError(f"Section '{section}' not found in edition {edition_date}.")
        doc_ids = set(section_obj.get("document_ids", []))
        if not doc_ids:
            raise EmptyResultError(f"Section '{section}' is bare in edition {edition_date}.")
        id2type = self._build_article_type_lookup(edition_data)
        articles: list[JsonObject] = []
        seen_doc_ids: set[int] = set()
        for box in self._iter_boxes(edition_data):
            doc_id = box.get("document_id")
            if not isinstance(doc_id, int):
                continue
            if doc_id not in doc_ids or doc_id in seen_doc_ids:
                continue
            seen_doc_ids.add(doc_id)
            url = str(box.get("url", ""))
            art_id = self._extract_article_id(url)
            if art_id is None:
                continue
            art_type = id2type.get(art_id)
            has_audio = None if art_type is None else (art_type != "illustratie")
            articles.append(
                {
                    "id": art_id,
                    "url": self._absolute_url(url),
                    "headline": box.get("headline", ""),
                    "kicker": box.get("label", ""),
                    "byline": [],
                    "published_at": "",
                    "has_audio": has_audio,
                }
            )
        if not articles:
            raise EmptyResultError(
                f"Section '{section}' has no articles in edition {edition_date}."
            )
        return {
            "edition": {"title": title, "edition_date": edition_date},
            "section": section,
            "articles": articles,
        }

    # ------------------------------------------------------------------- get

    def get(self, *, article_url: str) -> JsonObject:
        """O4 — Get an Article's Body (text → Gemini TTS). Subscriber-gated."""
        article_id = self._extract_article_id(article_url)
        if article_id is None:
            raise ArgumentError(f"Could not extract article ID from URL: {article_url}")
        self._session.ensure_session()
        response = self._transport.get(article_url)
        html = response.text
        jsonld = parse_jsonld(html)
        meta = extract_metadata(jsonld)
        body = extract_body(html)
        if meta.is_premium and len(body) <= 1:
            raise AuthError(
                "Article body is truncated (paywall). The session may be invalid "
                "or the subscription tier lacks access."
            )
        if not body:
            raise DriftError(
                f"Article {article_id} has no body paragraphs and no Luister-versie "
                "check was performed (invariant A3)."
            )
        return {
            "article": {
                "id": article_id,
                "headline": meta.headline,
                "lead": meta.lead,
                "byline": meta.byline,
                "section": meta.section,
                "kicker": meta.kicker,
                "published_at": meta.published_at,
                "modified_at": meta.modified_at,
            },
            "body": body,
        }

    # ------------------------------------------------------------------ play

    def play(self, *, article_url: str) -> JsonObject:
        """O5 — Get an Article's Luister-versie (progressive download-to-SSD)."""
        article_id = self._extract_article_id(article_url)
        if article_id is None:
            raise ArgumentError(f"Could not extract article ID from URL: {article_url}")
        if not self._session.has_cookie():
            self._session.load_cached()
        if self._session.has_cookie():
            self._session.ensure_session()
        response = self._transport.get(article_url)
        html = response.text
        audio = extract_audio(html)
        if audio is None:
            raise EmptyResultError(
                f"Article {article_id} has no Luister-versie. "
                "Fall back to 'get' (body + Gemini TTS).",
                retry="fallback_to_get",
            )
        cache_path = self._cache_dir / f"{article_id}.mp3"
        download_status = self._download_audio(audio.url, cache_path)
        jsonld = parse_jsonld(html)
        meta = extract_metadata(jsonld)
        return {
            "article": {"id": article_id, "headline": meta.headline},
            "audio": {
                "source_url": audio.url,
                "local_path": str(cache_path),
                "duration_seconds": audio.duration_seconds,
                "format": "mp3",
                "download_status": download_status,
                "playable": True,
            },
        }

    # --------------------------------------------------------------- search

    def search(self, *, query: str, limit: int = 10) -> JsonObject:
        """O6 — Search Articles by keyword (cookie-authenticated API)."""
        if not query or not query.strip():
            raise ArgumentError("Search query must be non-empty.")
        self._session.ensure_session()
        response = self._transport.get(SEARCH_API, params={"query": query.strip()})
        try:
            data = cast(object, response.json())
        except ValueError as exc:
            raise DriftError(f"Search API returned non-JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise DriftError("Search API did not return a JSON object.")
        search_data = cast(JsonObject, data)
        hits = search_data.get("hits", [])
        if not isinstance(hits, list):
            raise DriftError("Search API 'hits' is not a list.")
        results: list[JsonObject] = []
        for hit_value in cast(list[object], hits[:limit]):
            if not isinstance(hit_value, dict):
                continue
            hit = cast(JsonObject, hit_value)
            source_value: object = hit.get("source", hit)
            if not isinstance(source_value, dict):
                continue
            source = cast(JsonObject, source_value)
            aid = source.get("article_id") or source.get("object_id")
            art_id = f"a{aid}" if aid else None
            url = str(source.get("url", ""))
            authors_value: object = source.get("authors") or []
            authors = cast(list[object], authors_value) if isinstance(authors_value, list) else []
            byline = [{"name": a, "url": ""} for a in authors if isinstance(a, str)]
            headlines_value: object = source.get("all_headlines", [])
            headlines = (
                cast(list[object], headlines_value) if isinstance(headlines_value, list) else []
            )
            headline = str(headlines[0]) if headlines else str(source.get("headline", ""))
            results.append(
                {
                    "id": art_id or "",
                    "headline": headline,
                    "byline": byline,
                    "published_at": source.get("published_at", ""),
                    "section": source.get("desk", "") or source.get("rubric", ""),
                    "url": self._absolute_url(url),
                }
            )
        if not results:
            raise EmptyResultError(f"No articles found for '{query}'.")
        return {
            "query": query.strip(),
            "total": search_data.get("total", len(results)),
            "results": results,
        }

    # ------------------------------------------------------------- internals

    def _fetch_edition(self, edition_date: str) -> JsonObject:
        year, month, day = self._parse_edition_date(edition_date)
        url = EDITION_DETAIL_API.format(year=year, month=month, day=day)
        response = self._transport.get(url)
        if response.status_code == 404:
            raise NotFoundError(f"No edition published on {edition_date}.")
        try:
            data = cast(object, response.json())
        except ValueError as exc:
            raise DriftError(f"Edition API returned non-JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise DriftError("Edition API did not return a JSON object.")
        return cast(JsonObject, data)

    @staticmethod
    def _parse_edition_date(edition_date: str) -> tuple[str, str, str]:
        import datetime

        if not re.match(r"^\d{4}-\d{2}-\d{2}$", edition_date):
            raise ArgumentError(
                f"edition_date must be YYYY-MM-DD (zero-padded), got: {edition_date}"
            )
        try:
            dt = datetime.datetime.strptime(edition_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ArgumentError(
                f"edition_date must be a valid calendar date, got: {edition_date}"
            ) from exc
        if dt.year < 1970:
            raise ArgumentError(f"Editions before 1970 do not exist (got {dt.year}).")
        return f"{dt.year:04d}", f"{dt.month:02d}", f"{dt.day:02d}"

    @staticmethod
    def _extract_edition_date(item: Mapping[str, object]) -> str:
        href = str(item.get("href", ""))
        match = re.search(r"/krant/(\d{4})/(\d{2})/(\d{2})/", href)
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
        published = str(item.get("published_at", ""))
        return published[:10] if published else ""

    @staticmethod
    def _find_section(edition_data: JsonObject, section_name: str) -> JsonObject | None:
        for sec in edition_data.get("sections", []):
            if sec.get("name") == section_name:
                return cast(JsonObject, sec)
        return None

    @staticmethod
    def _iter_boxes(edition_data: JsonObject) -> Iterator[JsonObject]:
        for page in edition_data.get("pages", []):
            yield from cast(list[JsonObject], page.get("boxes", []))

    @staticmethod
    def _build_article_type_lookup(edition_data: JsonObject) -> dict[str, str]:
        lookup: dict[str, str] = {}
        for ph in edition_data.get("paperheadlines", []):
            item = ph.get("item", {})
            aid = item.get("article_id")
            if aid:
                lookup[f"a{aid}"] = str(item.get("article_type", ""))
        return lookup

    @staticmethod
    def _extract_article_id(url: str) -> str | None:
        match = ARTICLE_ID_RE.search(url)
        return f"a{match.group(1)}" if match else None

    @staticmethod
    def _absolute_url(url: str) -> str:
        if url.startswith("http"):
            return url
        return f"{BASE_URL}{url}" if url.startswith("/") else url

    def _download_audio(self, url: str, dest_path: Path) -> str:
        if dest_path.exists() and dest_path.stat().st_size > 0:
            return "cached"
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._transport.download(url, str(dest_path))
        return "complete"


# --------------------------------------------------------------------- CLI


def _error_envelope(exc: Exception) -> JsonObject:
    from providers.nrc.module.exceptions import NRCError

    if isinstance(exc, NRCError):
        return {"error": {"code": exc.code, "message": str(exc), "retry": exc.retry}}
    return {"error": {"code": "nrc.error", "message": str(exc), "retry": "none"}}


def cli(argv: list[str] | None = None) -> int:
    """Machine-readable CLI entrypoint. Prints JSON to stdout.

    Usage::

        python -m providers.nrc.module list-editions
        python -m providers.nrc.module list-sections --edition-date 2026-06-22
        python -m providers.nrc.module list-articles --edition-date 2026-06-22 --section Binnenland
        python -m providers.nrc.module get --article-url "https://www.nrc.nl/nieuws/..."
        python -m providers.nrc.module play --article-url "https://www.nrc.nl/nieuws/..."
        python -m providers.nrc.module search --query drone
    """
    import argparse

    parser = argparse.ArgumentParser(prog="providers.nrc.module", description="NRC Provider Module")
    sub = parser.add_subparsers(dest="verb", required=True)

    p_list_ed = sub.add_parser("list-editions")
    p_list_ed.add_argument("--title", default="NRC")
    p_list_ed.add_argument("--limit", type=int, default=10)

    p_list_sec = sub.add_parser("list-sections")
    p_list_sec.add_argument("--edition-date", required=True)
    p_list_sec.add_argument("--title", default="NRC")

    p_list_art = sub.add_parser("list-articles")
    p_list_art.add_argument("--edition-date", required=True)
    p_list_art.add_argument("--section", required=True)
    p_list_art.add_argument("--title", default="NRC")

    p_get = sub.add_parser("get")
    p_get.add_argument("--article-url", required=True)

    p_play = sub.add_parser("play")
    p_play.add_argument("--article-url", required=True)

    p_search = sub.add_parser("search")
    p_search.add_argument("--query", required=True)
    p_search.add_argument("--limit", type=int, default=10)

    args = parser.parse_args(argv)
    client = NRCClient()

    try:
        if args.verb == "list-editions":
            result = client.list_editions(title=args.title, limit=args.limit)
        elif args.verb == "list-sections":
            result = client.list_sections(edition_date=args.edition_date, title=args.title)
        elif args.verb == "list-articles":
            result = client.list_articles(
                edition_date=args.edition_date, section=args.section, title=args.title
            )
        elif args.verb == "get":
            result = client.get(article_url=args.article_url)
        elif args.verb == "play":
            result = client.play(article_url=args.article_url)
        elif args.verb == "search":
            result = client.search(query=args.query, limit=args.limit)
        else:
            parser.error(f"Unknown verb: {args.verb}")
            return 2
    except Exception as exc:  # noqa: BLE001
        print(json.dumps(_error_envelope(exc), ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(cli())
