"""NRC's edition and editorial-document formats, without network or account state."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from email.utils import parsedate_to_datetime
from html import unescape
from typing import cast
from urllib.parse import urljoin, urlsplit, urlunsplit

from selectolax.parser import HTMLParser, Node

from .contracts import Json, NRCError

ORIGIN = "https://www.nrc.nl"
_ARTICLE_ID = re.compile(r"(?:^|[-/])(a[0-9]+)(?:$|[/?#])")
_NON_EDITORIAL = re.compile(
    r"commerci[eë]le|advertentie|familieberichten|puzzel|sudoku|cryptogram|colofon|service", re.I
)
_EXCLUDED_TAGS = {"script", "style", "nav", "aside", "button", "form", "iframe", "svg"}
_EXCLUDED_CLASSES = (
    "dmt-article-suggestion",
    "dmt-preferred-source",
    "dmt-quote",
    "related-article",
    "newsletter",
    "advertisement",
    "ad-slot",
    "social-share",
    "paywall",
    "promo",
)


def safe_url(value: str, base: str = ORIGIN) -> str:
    """Constrain every request, canonical link and asset to HTTPS NRC hosts."""
    if any(ord(c) < 32 for c in value) or "\\" in value:
        raise NRCError("nrc.drift", "NRC returned an unsafe source address.", "recon")
    parsed = urlsplit(urljoin(base, unescape(value)))
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not (host == "nrc.nl" or host.endswith(".nrc.nl"))
        or parsed.username is not None
        or parsed.password is not None
        or parsed.netloc.lower() not in {host, host + ":443"}
    ):
        raise NRCError("nrc.drift", "NRC returned an unsupported source address.", "recon")
    return urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))


def article_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = _ARTICLE_ID.search(value)
    return match.group(1) if match else None


def clean(value: object) -> str:
    if value is None:
        return ""
    return " ".join(HTMLParser(str(value)).text(separator="", strip=False).split())


def objects(value: object) -> list[Json]:
    if not isinstance(value, list):
        return []
    return [cast(Json, item) for item in cast(list[object], value) if isinstance(item, dict)]


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in cast(list[object], value) if isinstance(v, (str, int))]
    return []


def parse_index(data: object, *, month: str | None = None) -> list[Json]:
    if not isinstance(data, list):
        raise NRCError("nrc.drift", "The NRC edition index is not a list.", "recon")
    result: dict[str, Json] = {}
    for item in objects(cast(list[object], data)):
        href = item.get("href")
        if not isinstance(href, str):
            raise NRCError("nrc.drift", "An NRC edition index entry has no date link.", "recon")
        url = safe_url(href)
        match = re.fullmatch(r"/krant/(\d{4})/(\d{2})/(\d{2})/", urlsplit(url).path)
        if not match:
            raise NRCError(
                "nrc.drift", "An NRC edition index entry has an unknown date format.", "recon"
            )
        try:
            day = date.fromisoformat("-".join(match.groups())).isoformat()
        except ValueError as exc:
            raise NRCError(
                "nrc.drift", "The NRC edition index contains an invalid date.", "recon"
            ) from exc
        if month is not None and not day.startswith(month + "-"):
            raise NRCError(
                "nrc.drift", "The NRC edition index does not cover its requested month.", "recon"
            )
        result[day] = {
            "edition_date": day,
            "title": "NRC",
            "label": clean(item.get("title")),
            "url": url,
            "availability": "available",
            "membership_loaded": False,
        }
    return sorted(result.values(), key=lambda item: item["edition_date"])


def parse_edition(data: Json, edition_date: str) -> Json:
    if not all(isinstance(data.get(k), list) for k in ("sections", "pages", "paperheadlines")):
        raise NRCError("nrc.drift", "NRC edition membership has an unknown structure.", "recon")
    publication = data.get("publication_date")
    if isinstance(publication, str):
        try:
            actual_date = parsedate_to_datetime(publication).date().isoformat()
        except ValueError, TypeError, OverflowError:
            raise NRCError(
                "nrc.drift", "NRC returned an invalid edition identity.", "recon"
            ) from None
        if actual_date != edition_date:
            raise NRCError(
                "nrc.drift", "The returned NRC edition does not match the requested date.", "recon"
            )
    raw_sections, raw_pages = objects(data["sections"]), objects(data["pages"])
    if not raw_sections or not raw_pages:
        raise NRCError(
            "nrc.drift", "NRC returned an edition without its sections or pages.", "recon"
        )
    documents: dict[str, Json] = {}
    for headline in objects(data["paperheadlines"]):
        item = headline.get("item")
        if isinstance(item, dict):
            documents[str(headline.get("document_id"))] = {
                **cast(Json, item),
                "pdf_source": headline.get("article_pdf_url"),
            }
    # Boxes supply documents missing from paperheadlines, but never define spoken order.
    for page in raw_pages:
        for box in objects(page.get("boxes")):
            key = str(box.get("document_id"))
            if key not in documents:
                documents[key] = {
                    **box,
                    "href": box.get("url"),
                    "print_headline": box.get("headline"),
                }
    pages: list[Json] = []
    sections: list[Json] = []
    articles: dict[str, Json] = {}
    exclusions: list[Json] = []
    excluded_keys: set[tuple[str, str, str]] = set()

    def exclude(doc: str, section: str, reason: str) -> None:
        key = (doc, section, reason)
        if key not in excluded_keys:
            excluded_keys.add(key)
            exclusions.append({"document_id": doc, "section": section, "reason": reason})

    for page in raw_pages:
        page_id = str(page.get("index", page.get("page_id", "")))
        labels = _strings(page.get("single_page_numbers"))
        # `number` is a viewer ordinal, not a print label. Unknown labels remain null.
        pages.append(
            {
                "id": page_id,
                "source_id": page.get("page_id"),
                "print_label": "–".join(labels) if labels else None,
                "print_labels": labels,
                "section": next(iter(_strings(page.get("sections"))), None),
                "sections": _strings(page.get("sections")),
                "is_spread": bool(page.get("is_spread")),
                "article_ids": [],
                "viewer_ordinal": page.get("number"),
            }
        )
    pages_by_id = {p["id"]: p for p in pages}
    for section in raw_sections:
        name = clean(section.get("name"))
        if not name:
            raise NRCError("nrc.drift", "An NRC print section has no name.", "recon")
        non_editorial = bool(_NON_EDITORIAL.search(name))
        ids: list[str] = []
        section_pages = _strings(section.get("pages"))
        raw_doc_ids: object = section.get("document_ids", [])
        if not isinstance(raw_doc_ids, list):
            raise NRCError("nrc.drift", "NRC section document membership is invalid.", "recon")
        for doc_id in cast(list[object], raw_doc_ids):
            doc_key = str(doc_id)
            doc = documents.get(doc_key, {})
            url_value = doc.get("full_url") or doc.get("href") or doc.get("url") or ""
            url = str(url_value)
            aid = article_id(url)
            genre = clean(doc.get("article_type")) or None
            reason = None
            if non_editorial:
                reason = "non_editorial_section"
            elif not aid or not urlsplit(url).path.startswith("/nieuws/"):
                reason = "service_or_non_article"
            elif doc.get("type") in {"advertisement", "commercial"}:
                reason = "advertisement"
            elif genre and _NON_EDITORIAL.search(genre):
                reason = "service_or_game"
            elif genre and genre.casefold() in {"illustratie", "cartoon", "strip"}:
                reason = "image_only"
            if reason:
                exclude(doc_key, name, reason)
                continue
            assert aid is not None
            url = safe_url(url)
            if aid not in ids:
                ids.append(aid)
            if aid not in articles:
                articles[aid] = {
                    "article_id": aid,
                    "title": clean(doc.get("print_headline") or doc.get("headline")),
                    "print_title": clean(doc.get("print_headline") or doc.get("headline")),
                    "url": url,
                    "genre": genre,
                    "rubric": None,
                    "authors": None,
                    "topics": None,
                    "published_at": doc.get("article_published_at"),
                    "occurrences": [],
                    "audio": {"available": None, "url": None, "duration_seconds": None},
                    "metadata_complete": False,
                }
                if isinstance(doc.get("pdf_source"), str):
                    articles[aid]["pdf_source"] = safe_url(doc["pdf_source"])
            placements: list[Json] = []
            for raw_page in raw_pages:
                pid = str(raw_page.get("index", raw_page.get("page_id", "")))
                if pid not in section_pages:
                    continue
                if any(
                    str(b.get("document_id")) == doc_key for b in objects(raw_page.get("boxes"))
                ):
                    page = pages_by_id[pid]
                    placements.append(
                        {
                            "edition_date": edition_date,
                            "section": name,
                            "page_id": pid,
                            "print_label": page["print_label"],
                            "print_labels": page["print_labels"],
                            "document_id": doc_key,
                        }
                    )
                    if aid not in page["article_ids"]:
                        page["article_ids"].append(aid)
            if not placements:
                placements.append(
                    {
                        "edition_date": edition_date,
                        "section": name,
                        "page_id": None,
                        "print_label": None,
                        "document_id": doc_key,
                    }
                )
            for occurrence in placements:
                if occurrence not in articles[aid]["occurrences"]:
                    articles[aid]["occurrences"].append(occurrence)
        sections.append(
            {
                "name": name,
                "article_ids": ids,
                "non_editorial": non_editorial,
                "page_ids": section_pages,
                "source_document_count": len(cast(list[object], raw_doc_ids)),
            }
        )
    downloads = data.get("download")
    pdf_source = cast(Json, downloads).get("pdf_full") if isinstance(downloads, dict) else None
    result: Json = {
        "edition_date": edition_date,
        "title": "NRC",
        "label": clean(data.get("title")),
        "url": f"{ORIGIN}/krant/{edition_date.replace('-', '/')}/",
        "availability": "available",
        "membership_loaded": True,
        "sections": sections,
        "pages": pages,
        "articles": list(articles.values()),
        "exclusions": exclusions,
        "order": "section_document_order",
        "lead_designation": "unknown",
        "coverage": {
            "complete": True,
            "membership": "edition_json",
            "occurrences": "selected_edition",
        },
    }
    if isinstance(pdf_source, str):
        result["pdf_source"] = safe_url(pdf_source)
    return result


def jsonld(tree: HTMLParser) -> Json:
    def visit(value: object) -> Json | None:
        if isinstance(value, list):
            for item in cast(list[object], value):
                if found := visit(item):
                    return found
        elif isinstance(value, dict):
            item = cast(Json, value)
            types = _strings(item.get("@type"))
            if any(t.endswith("NewsArticle") or t == "Article" for t in types):
                return item
            if found := visit(item.get("@graph")):
                return found
        return None

    for script in tree.css('script[type="application/ld+json"]'):
        try:
            value: object = json.loads(script.text())
        except ValueError, TypeError:
            continue
        if found := visit(value):
            return found
    raise NRCError("nrc.drift", "The article's structured metadata is absent.", "recon")


def editorial_blocks(tree: HTMLParser) -> tuple[list[Json], list[Json]]:
    container = tree.css_first(".googlebot-article-content")
    if container is None:
        raise NRCError("nrc.drift", "The article's editorial body container is absent.", "recon")
    blocks: list[Json] = []
    exclusions: list[Json] = []

    def text(node: Node) -> str:
        # Keep the source's inline whitespace and punctuation, but respect explicit
        # line breaks. A separator between *every* tag corrupts EU</em>-lidstaat.
        def inline(current: Node) -> str:
            if current.tag == "-text":
                return current.text_content or ""
            if current.tag == "br":
                return "\n"
            classes = current.attributes.get("class") or ""
            if current.tag in _EXCLUDED_TAGS | {"ul", "ol"} or any(
                c in classes for c in _EXCLUDED_CLASSES
            ):
                return ""
            parts: list[str] = []
            child = current.child
            while child is not None:
                parts.append(inline(child))
                child = child.next
            return "".join(parts)

        return " ".join(inline(node).split())

    def walk(node: Node, *, caption: bool = False) -> None:
        tag = node.tag
        classes = node.attributes.get("class") or ""
        if tag in _EXCLUDED_TAGS or any(c in classes for c in _EXCLUDED_CLASSES):
            exclusions.append({"kind": "promotion_or_navigation", "source_tag": tag})
            return
        caption = (
            caption
            or tag == "figcaption"
            or bool(re.search(r"(?:^|\s)(?:caption|credit)(?:\s|$)", classes))
        )
        if tag in {"p", "h2", "h3", "h4", "h5", "h6", "li", "figcaption"}:
            # Exclude nested lists from this item's text; emit their items below.
            value = text(node)
            if value:
                kind = (
                    "caption"
                    if caption
                    else "heading"
                    if tag.startswith("h")
                    else "list_item"
                    if tag == "li"
                    else "paragraph"
                )
                blocks.append({"block_id": f"b{len(blocks) + 1:04d}", "kind": kind, "text": value})
            if tag == "li":
                child = node.child
                while child is not None:
                    if child.tag in {"ul", "ol"}:
                        walk(child)
                    child = child.next
            return
        child = node.child
        while child is not None:
            if child.tag != "-text":
                walk(child, caption=caption)
            child = child.next

    walk(container)
    return blocks, exclusions


def parse_article(html: str, url: str, requested_id: str) -> tuple[Json, HTMLParser, Json]:
    tree = HTMLParser(html)
    data = jsonld(tree)
    canonical_node = tree.css_first('link[rel="canonical"]')
    canonical_value = (
        data.get("url")
        or (canonical_node.attributes.get("href") if canonical_node else None)
        or url
    )
    canonical = safe_url(str(canonical_value), url)
    if article_id(canonical) != requested_id:
        raise NRCError(
            "nrc.drift", "The returned article does not match the requested identity.", "recon"
        )
    blocks, exclusions = editorial_blocks(tree)
    authors_raw: object = data.get("author")
    authors = [cast(Json, authors_raw)] if isinstance(authors_raw, dict) else objects(authors_raw)
    names = list(dict.fromkeys(clean(a.get("name")) for a in authors if a.get("name")))
    keywords = _strings(data.get("keywords"))
    if len(keywords) == 1 and "," in keywords[0]:
        keywords = [k.strip() for k in keywords[0].split(",")]
    body = tree.body
    attrs = body.attributes if body else {}
    genre = attrs.get("data-article-type") or next(
        (k.removeprefix("type:") for k in keywords if k.startswith("type:")), None
    )
    rubric = attrs.get("data-article-rubric")
    if not rubric:
        rubric_node = tree.css_first("[data-rubric], .vorm__article-rubric, .article-rubric")
        rubric = (
            (rubric_node.attributes.get("data-rubric") or clean(rubric_node.text()))
            if rubric_node
            else None
        )
    audio: Json = {"available": False, "url": None, "duration_seconds": None}
    for player in tree.css("dmt-audioplayer[src]"):
        source = player.attributes.get("src")
        if not source:
            continue
        audio["url"] = safe_url(source, canonical)
        audio["available"] = True
        try:
            seconds = float(player.attributes.get("duration") or "")
            audio["duration_seconds"] = seconds if seconds > 0 else None
        except ValueError:
            pass
        break
    version_data = {
        "blocks": blocks,
        "title": clean(data.get("headline")),
        "lead": clean(data.get("description")),
        "authors": names,
        "modified_at": data.get("dateModified"),
    }
    version = hashlib.sha256(
        json.dumps(version_data, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()[:24]
    article: Json = {
        "article_id": requested_id,
        "title": clean(data.get("headline")),
        "url": canonical,
        "source_url": canonical,
        "lead": clean(data.get("description")),
        "authors": names,
        "genre": genre,
        "rubric": rubric,
        "topics": [k for k in keywords if not k.startswith("type:")],
        "web_section": data.get("articleSection"),
        "published_at": data.get("datePublished"),
        "modified_at": data.get("dateModified"),
        "version_id": version,
        "blocks": blocks,
        "editorial_exclusions": exclusions,
        "audio": audio,
        "metadata_complete": True,
        "version_provenance": "current_online_article_not_immutable_print",
    }
    pdf = attrs.get("data-article-download-url")
    if pdf:
        article["pdf_source"] = safe_url(pdf, canonical)
    return article, tree, data
