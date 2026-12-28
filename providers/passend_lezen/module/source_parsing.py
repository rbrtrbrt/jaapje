"""Passend Lezen middleware, catalogue page and Dedicon EKT formats, without I/O.

Everything here was observed on 2026-11-16 (see `recon/api-2026-11.md`); field names are
the website's private implementation, so every parser fails closed with `SourceError`
instead of guessing when a shape changes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal, cast
from urllib.parse import parse_qs, parse_qsl, urlsplit
from xml.etree import ElementTree

from selectolax.parser import HTMLParser, Node

from .source_models import (
    AccessError,
    AccountState,
    ArticleRef,
    ArticleText,
    AuthenticationError,
    BlockKind,
    BookSummary,
    BookVariant,
    EditionContents,
    EditionDiscovery,
    EditionFormat,
    EditionGroup,
    EditionRef,
    Facet,
    FacetOption,
    ListedTitle,
    Loan,
    Publication,
    QuotaError,
    Secret,
    SortOrder,
    SourceError,
    Subscription,
    TextBlock,
)

API_ROOT = "https://middleware.passendlezen.nl/headless/api/v2.0.0"
SITE_ROOT = "https://nieuw.passendlezen.nl"
READER_HOST = "apps.dedicon.nl"
RESOURCE_HOST = "resources.dedicon.nl"
SEARCH_PAGE_SIZE = 30

# Public catalogue identities of the daily electronic (EKT) newspaper offers.
PUBLICATIONS: Mapping[str, Publication] = {
    "trouw": Publication("trouw", "Trouw", "2.91488", "t000616", "KT616", "dx", EditionFormat.EKT),
    "nrc": Publication("nrc", "NRC", "2.91482", "t000627", "KT627", "dx", EditionFormat.EKT),
}

FACET_FIELDS = frozenset(
    {
        "agecategories__book",
        "sisocodes__book",
        "narratorcodes__book",
        "names__authors",
        "publicationyear__book",
        "readingforms__book",
        "genres__book",
        "productforms__book",
        "languages__book",
        "in__production",
        "types__voice",
        "creationdate__ranges",
        "interpretationlanguages__book",
        "is__archivedrecord",
    }
)
_ORDER_PARAMETERS: Mapping[SortOrder, tuple[str, str]] = {
    SortOrder.RELEVANCE: ("sort__relevance", "mostrelevant"),
    SortOrder.YEAR_DESC: ("sort__year", "desc"),
    SortOrder.YEAR_ASC: ("sort__year", "asc"),
    SortOrder.AUTHOR_ASC: ("sort__author", "asc"),
    SortOrder.AUTHOR_DESC: ("sort__author", "desc"),
    SortOrder.TITLE_ASC: ("sort__booktitle", "asc"),
    SortOrder.TITLE_DESC: ("sort__booktitle", "desc"),
}
_MONTHS = {
    name: number
    for number, name in enumerate(
        (
            "januari",
            "februari",
            "maart",
            "april",
            "mei",
            "juni",
            "juli",
            "augustus",
            "september",
            "oktober",
            "november",
            "december",
        ),
        start=1,
    )
}
_EDITION_DATE = re.compile(
    r",\s*(?:maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag)\s+(\d{1,2})\s+([a-z]+)\s+(\d{4})\s*$",
    re.I,
)
_GROUP_LABEL = re.compile(r"^(.*?)\s+(\d{1,4})$")
_ROLE_KINDS: Mapping[str, BlockKind] = {
    "articleTitle": "headline",
    "superhead": "subheadline",
    "subhead": "subheadline",
    "author": "byline",
    "location": "dateline",
    "lead": "lead",
    "bridgehead": "heading",
    "word": "paragraph",
    "media-caption": "caption",
    "media-producer": "credit",
}
_TOKEN = re.compile(r"^[0-9a-f]{32}$")


def drift(what: str) -> SourceError:
    return SourceError(f"Passend Lezen returned an unexpected {what}.", reason="source_drift", retry="recon")


def _object(value: object, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise drift(what)
    return cast(dict[str, Any], value)


def _objects(value: object, what: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise drift(what)
    return [_object(item, what) for item in cast(list[object], value)]


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _required(item: Mapping[str, Any], key: str, what: str) -> str:
    value = _text(item.get(key))
    if not value:
        raise drift(what)
    return value


def _flag(value: object) -> bool:
    return value is True


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(text for text in (_text(v) for v in cast(list[object], value)) if text)


def _compact_date(value: object) -> date | None:
    text = _text(value)
    if not re.fullmatch(r"\d{8}", text):
        return None
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Envelope and authentication


def envelope(value: object) -> object:
    """Return `data` of an application-level success; classify every failure."""
    body = _object(value, "response envelope")
    status = body.get("status")
    errors = body.get("errors")
    if not isinstance(errors, list):
        raise drift("response envelope")
    if status == "success" and not errors:
        if "data" not in body:
            raise drift("response envelope")
        data: object = body["data"]
        if isinstance(data, dict) and cast(dict[str, Any], data).get("notlogged@in") is True:
            raise AuthenticationError(
                "Passend Lezen did not accept the session.", reason="session_rejected", retry="reauthenticate"
            )
        return cast(object, data)
    if status not in {"success", "error"}:
        raise drift("response status")
    codes = [_text(_object(error, "error entry").get("code")) for error in cast(list[object], errors)]
    messages = " ".join(_text(_object(error, "error entry").get("message")) for error in cast(list[object], errors))
    code = next((c for c in codes if c), "application_error")
    if code == "user_not_logged_in":
        raise AuthenticationError(
            "Passend Lezen reports the session has expired.", reason="session_expired", retry="reauthenticate"
        )
    if code == "access_denied":
        raise AccessError("Passend Lezen denied this operation for the account.", reason="access_denied")
    if re.search(r"limiet|maximaal|quota|limit", messages, re.I):
        raise QuotaError("Passend Lezen reports a usage limit.", reason="usage_limit")
    # Codes are stable machine identifiers; free-text messages are never surfaced.
    raise SourceError("Passend Lezen rejected the request.", reason=re.sub(r"[^a-z0-9_.]", "", code.lower())[:80])


@dataclass(frozen=True, slots=True)
class LoginGrant:
    token: Secret
    expires_at: datetime


def parse_login(data: object) -> LoginGrant:
    result = _object(_object(data, "login result").get("result@login"), "login result")
    status = _text(result.get("login__status"))
    if status in {"ask2fa", "setup2fa"}:
        raise AuthenticationError(
            "The Passend Lezen account requires two-factor authentication.", reason="two_factor_required"
        )
    if status != "success":
        raise AuthenticationError("Passend Lezen rejected the account credentials.", reason="credentials_rejected")
    token = result.get("token__login")
    expiry = result.get("timestamp__expiry")
    if not isinstance(token, str) or not token or not isinstance(expiry, int) or isinstance(expiry, bool):
        raise drift("login result")
    return LoginGrant(Secret(token), datetime.fromtimestamp(expiry, UTC))


# ---------------------------------------------------------------------------
# Catalogue


def search_parameters(
    query: str, facets: Mapping[str, Sequence[str]], order: SortOrder, page: int
) -> dict[str, str]:
    """Website query string: AND across facet fields, OR within one field's JSON list."""
    if page < 1:
        raise ValueError("Search pages start at 1.")
    params = {"query@search": query.strip()}
    for field, values in facets.items():
        if field not in FACET_FIELDS:
            raise ValueError(f"unsupported facet field {field!r}")
        cleaned = list(dict.fromkeys(v.strip() for v in values if v.strip()))
        if not cleaned:
            raise ValueError(f"facet {field!r} needs at least one value")
        name, group = field.split("__", 1)
        params[f"{name}@{group}"] = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    key, direction = _ORDER_PARAMETERS[order]
    params[key] = direction
    if page > 1:
        params["page@pagination"] = str(page)
    return params


def _record_id(path: str) -> str:
    match = re.fullmatch(r"/zoeken/(?:boeken|periodieken)/(\d+\.\d+)(?:/.*)?", path)
    if not match:
        raise drift("catalogue record path")
    return match.group(1)


def parse_search_items(data: object) -> tuple[BookSummary, ...]:
    items: list[BookSummary] = []
    for item in _objects(data, "search result list"):
        path = _required(item, "url__book", "search result")
        items.append(
            BookSummary(
                record_id=_record_id(path),
                title=_required(item, "name__product", "search result"),
                author=_text(item.get("name__author")),
                summary=_text(item.get("summary__book")),
                public_path=path,
                product_forms=_strings(item.get("productform__book")),
                category_codes=_strings(item.get("productcategoriecodes__book")),
                item_ids=_strings(item.get("loisids__result")),
                genres=_strings(item.get("genresoutput__book")),
                archived=_flag(item.get("is__archivalrecord")),
                in_production=_flag(item.get("is__someinproduction")) or _flag(item.get("is__allinproduction")),
            )
        )
    return tuple(items)


def parse_facets(data: object) -> tuple[tuple[Facet, ...], int | None]:
    groups = _object(data, "facet list")
    facets: list[Facet] = []
    total: int | None = None
    for field, options in groups.items():
        parsed: list[FacetOption] = []
        for option in _objects(options, "facet option"):
            count = option.get("amount__results")
            if not isinstance(count, int) or isinstance(count, bool):
                raise drift("facet count")
            parsed.append(
                FacetOption(_text(option.get("value__option")), _text(option.get("label__option")), count)
            )
        if field == "total__available":
            total = sum(option.count for option in parsed)
        else:
            facets.append(Facet(field, tuple(parsed)))
    return tuple(facets), total


def duration_seconds(value: str) -> int | None:
    match = re.fullmatch(r"(\d+):([0-5]\d)", value.strip())
    return None if match is None else int(match.group(1)) * 3600 + int(match.group(2)) * 60


def parse_variants(data: object) -> tuple[BookVariant, ...]:
    variants: list[BookVariant] = []
    for item in _objects(data, "variant list"):
        duration = _text(item.get("duration__audio"))
        variants.append(
            BookVariant(
                item_id=_required(item, "loisid__book", "variant"),
                website_id=_text(item.get("loisidwebsite__book")),
                form=_text(item.get("categoryreflabel__product")) or _text(item.get("name__basic")),
                category_code=_required(item, "categorycode__product", "variant"),
                digital=_flag(item.get("is__digital")),
                physical=_flag(item.get("is__physical")),
                playable=_flag(item.get("is__playable")),
                downloadable=_flag(item.get("is__downloadable")),
                returnable=_flag(item.get("is__returnable")),
                available=_flag(item.get("available__book")),
                in_production=_flag(item.get("in__production")),
                voice=_text(item.get("languagereflabel__audio")),
                narrator_gender=_text(item.get("gender__narrator")),
                duration_text=duration,
                duration_seconds=duration_seconds(duration) if duration else None,
                annotation=_text(item.get("annotationnote__object")),
                service_code=_text(item.get("servicecode__periodical")),
            )
        )
    return tuple(variants)


@dataclass(frozen=True, slots=True)
class BookPage:
    title: str
    author: str
    description: str
    properties: tuple[tuple[str, str], ...]
    variants_query: dict[str, str]


def _clean(node: Node | None) -> str:
    return "" if node is None else " ".join(node.text(separator=" ").split())


def parse_book_page(html: str) -> BookPage:
    tree = HTMLParser(html)
    holder = tree.css_first('[data-listname="/collection/book/variants"]')
    context = None if holder is None else holder.attributes.get("data-context")
    query = dict(parse_qsl(context or ""))
    if not query.get("id__book") or not query.get("recordid__book"):
        raise drift("catalogue detail page")
    block = tree.css_first(".p_poductblock")
    title = _clean(tree.css_first(".p_productheadertext h1"))
    if block is None or not title:
        raise drift("catalogue detail page")
    description = next((_clean(p) for p in block.css("p") if _clean(p)), "")
    properties: list[tuple[str, str]] = []
    for item in tree.css("ul.p_productproperties > li"):
        if "hidden" in item.attributes:
            continue
        label_node = item.css_first("p.p_strongtekst")
        values = [p for p in item.css("p") if "p_strongtekst" not in (p.attributes.get("class") or "")]
        label = _clean(label_node).rstrip(":").strip()
        value = " ".join(_clean(v) for v in values).strip()
        if label and value:
            properties.append((label, value))
    return BookPage(title, _clean(block.css_first("h2.p_productheaderdark")), description, tuple(properties), query)


# ---------------------------------------------------------------------------
# Account collections


def parse_loans(data: object) -> tuple[Loan, ...]:
    loans: list[Loan] = []
    for item in _objects(data, "loan list"):
        loans.append(
            Loan(
                item_id=_required(item, "loisid__book", "loan"),
                website_id=_text(item.get("loisidwebsite__book")),
                title=_text(item.get("productreflabel__variant")),
                author=_text(item.get("name__author")),
                category_code=_text(item.get("categorycode__product")),
                product_type=_text(item.get("producttyperefcode__variant")),
                loaned_on=_compact_date(item.get("date__loan")),
                due_on=_compact_date(item.get("date__return")),
                returnable=_flag(item.get("is__returnable")),
                downloadable=_flag(item.get("is__downloadable")),
                playable=_flag(item.get("is__playable")),
                public_path=_text(item.get("url__book")),
            )
        )
    return tuple(loans)


def _first(item: Mapping[str, Any], *keys: str) -> str:
    return next((value for value in (_text(item.get(k)) for k in keys) if value), "")


def parse_listed_titles(data: object) -> tuple[ListedTitle, ...]:
    """Wishes/reservations: only empty lists were observed, so accept every known id key."""
    titles: list[ListedTitle] = []
    for item in _objects(data, "title list"):
        item_id = _first(item, "loisid__book", "loisid@book", "id__item", "ItemId")
        website_id = _first(item, "loisidwebsite__book", "strippedloisid@book") or item_id.rstrip("s")
        if not item_id:
            raise drift("title list entry")
        titles.append(
            ListedTitle(
                item_id=item_id,
                website_id=website_id,
                title=_first(item, "productreflabel__variant", "name__product", "title@book"),
                author=_first(item, "name__author", "author@book"),
                category_code=_first(item, "categorycode__product", "medium@book"),
            )
        )
    return tuple(titles)


def parse_account_state(data: object) -> AccountState:
    body = _object(data, "account state")

    def ids(key: str) -> tuple[str, ...]:
        return tuple(
            _first(entry, "loisid@book", "loisid__book", "strippedloisid@book")
            for entry in _objects(body.get(key, []), "account list")
        )

    shelf = tuple(
        (_required(entry, "loisid@book", "shelf entry"), _text(entry.get("strippedloisid@book")))
        for entry in _objects(body.get("list@bookshelf"), "shelf list")
    )
    subscriptions = tuple(
        (
            _required(entry, "id@service", "subscription entry").upper(),
            _required(entry, "category@product", "subscription entry").lower(),
        )
        for entry in _objects(body.get("list@subscriptions"), "subscription list")
    )
    return AccountState(shelf, ids("list@wishes"), ids("list@reservations"), subscriptions)


def _format(category: str) -> EditionFormat:
    return {"dx": EditionFormat.EKT, "as": EditionFormat.SPOKEN}.get(category.lower(), EditionFormat.OTHER)


def edition_date(label: str) -> date | None:
    match = _EDITION_DATE.search(label)
    if match is None:
        return None
    month = _MONTHS.get(match.group(2).lower())
    if month is None:
        return None
    try:
        return date(int(match.group(3)), month, int(match.group(1)))
    except ValueError:
        return None


def _edition(item: Mapping[str, Any], publication: str, form: EditionFormat) -> EditionRef:
    label = _required(item, "name__product", "edition entry")
    return EditionRef(
        publication, form, _required(item, "loisid__service", "edition entry"), label, edition_date(label)
    )


def parse_subscriptions(data: object) -> tuple[Subscription, ...]:
    subscriptions: list[Subscription] = []
    for item in _objects(data, "subscription list"):
        category = _required(item, "category__service", "subscription")
        form = _format(category)
        service = _required(item, "id__service", "subscription").upper()
        label = _text(item.get("label__service"))
        publication = next(
            (offer.key for offer in PUBLICATIONS.values()
             if offer.service_code == service and offer.format is form),
            service.casefold(),
        )
        subscriptions.append(
            Subscription(
                service_id=service,
                label=label,
                format=form,
                category_code=category.lower(),
                started_on=_compact_date(item.get("fromdate__service")),
                due_on=_compact_date(item.get("duedate__service")),
                editions=tuple(
                    _edition(entry, publication, form)
                    for entry in _objects(item.get("sublist__editions", []), "edition list")
                ),
            )
        )
    return tuple(subscriptions)


def parse_editions(data: object, publication: Publication) -> tuple[EditionRef, ...]:
    return tuple(_edition(entry, publication.key, publication.format) for entry in _objects(data, "edition list"))


def select_edition(
    listed: Sequence[EditionRef],
    publication: Publication,
    mode: Literal["latest", "exact"],
    requested: date | None,
    as_of: datetime,
) -> EditionDiscovery:
    """Interpret an authoritative index; an empty or unreadable index never means absent."""

    def result(status: Literal["found", "absent", "unknown"], edition: EditionRef | None, reason: str) -> EditionDiscovery:
        return EditionDiscovery(
            publication.key, publication.format, mode, requested, status, edition, tuple(listed), reason, as_of
        )

    if (mode == "exact") != (requested is not None):
        raise ValueError("An exact discovery needs exactly one requested date; latest needs none.")
    if not listed:
        return result("unknown", None, "empty_index")
    dated = [e for e in listed if e.edition_date is not None]
    if requested is not None:
        matches = [e for e in dated if e.edition_date == requested]
        if len(matches) > 1:
            return result("unknown", None, "ambiguous_index_entries")
        if matches:
            return result("found", matches[0], "listed")
    if len(dated) != len(listed):
        return result("unknown", None, "unparseable_index_entries")
    newest = max(dated, key=lambda e: cast(date, e.edition_date))
    if requested is None:
        if sum(1 for e in dated if e.edition_date == newest.edition_date) > 1:
            return result("unknown", None, "ambiguous_index_entries")
        return result("found", newest, "latest_listed")
    oldest = min(cast(date, e.edition_date) for e in dated)
    if requested > cast(date, newest.edition_date):
        return result("absent", None, "newer_than_latest_listed")
    if requested < oldest:
        return result("unknown", None, "older_than_index_window")
    return result("absent", None, "not_listed_within_index_window")


# ---------------------------------------------------------------------------
# EKT capability, manifest and navigation


@dataclass(frozen=True, slots=True)
class ReaderCapability:
    reader_url: Secret
    ncc_url: Secret


def _https(url: str, host: str) -> bool:
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and (parts.hostname or "").lower() == host
            and parts.username is None
            and parts.password is None
            and parts.port in {None, 443}
        )
    except ValueError:
        return False


def parse_capability(data: object) -> ReaderCapability:
    url = _required(_object(data, "reader link"), "url", "reader link")
    if not _https(url, READER_HOST):
        raise SourceError("Passend Lezen issued an unsupported reader address.", reason="unsupported_capability")
    inner = parse_qs(urlsplit(url).query).get("url", [""])[0]
    if (
        not _https(inner, RESOURCE_HOST)
        or not urlsplit(inner).path.startswith("/contentEKT/")
        or not urlsplit(inner).path.endswith("/ncc.html")
    ):
        raise SourceError("Passend Lezen issued an unsupported reader address.", reason="unsupported_capability")
    return ReaderCapability(Secret(url), Secret(inner))


@dataclass(frozen=True, slots=True)
class NccHeading:
    level: int
    anchor: str
    smil_file: str
    smil_id: str
    label: str


@dataclass(frozen=True, slots=True)
class NccDocument:
    identifier: str
    title: str
    declared_date: date
    multimedia_type: str
    daisy_format: str
    headings: tuple[NccHeading, ...]

    @property
    def smil_files(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(h.smil_file for h in self.headings))


_SAFE_FILE = re.compile(r"^[A-Za-z0-9_.-]+$")


def parse_ncc(html: str) -> NccDocument:
    tree = HTMLParser(html)
    meta = {
        (node.attributes.get("name") or "").lower(): (node.attributes.get("content") or "").strip()
        for node in tree.css("meta")
    }
    try:
        declared = date.fromisoformat(meta.get("dc:date", ""))
    except ValueError as error:
        raise drift("edition manifest") from error
    headings: list[NccHeading] = []
    body = tree.body
    if body is None:
        raise drift("edition manifest")
    for node in body.traverse():
        if node.tag not in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            continue
        link = node.css_first("a")
        href = "" if link is None else link.attributes.get("href") or ""
        file, _, smil_id = href.partition("#")
        anchor = node.attributes.get("id") or ""
        if not anchor or not smil_id or not _SAFE_FILE.fullmatch(file) or not file.endswith(".smil"):
            raise drift("edition navigation entry")
        headings.append(NccHeading(int(node.tag[1]), anchor, file, smil_id, _clean(node)))
    identifier = meta.get("dc:identifier", "")
    if not identifier or not headings:
        raise drift("edition manifest")
    return NccDocument(
        identifier,
        meta.get("dc:title", ""),
        declared,
        meta.get("ncc:multimediatype", ""),
        meta.get("dc:format", ""),
        tuple(headings),
    )


def parse_smil(xml: str) -> dict[str, tuple[str, str]]:
    """Map SMIL `par` ids to (content file, fragment) of their text reference."""
    try:
        root = ElementTree.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", xml.strip()))
    except ElementTree.ParseError as error:
        raise drift("navigation file") from error
    references: dict[str, tuple[str, str]] = {}
    for par in root.iter("par"):
        text = par.find("text")
        if text is None:
            continue
        file, _, fragment = (text.get("src") or "").partition("#")
        if not _SAFE_FILE.fullmatch(file) or not fragment:
            raise drift("navigation text reference")
        references[par.get("id") or ""] = (file, fragment)
    return references


def build_contents(
    edition: EditionRef, ncc: NccDocument, smils: Mapping[str, Mapping[str, tuple[str, str]]]
) -> EditionContents:
    if ncc.identifier != edition.item_id.lstrip("t") or (
        edition.edition_date is not None and ncc.declared_date != edition.edition_date
    ):
        raise SourceError(
            "The issued reader belongs to another edition.", reason="edition_identity_mismatch", retry="none"
        )
    groups: list[EditionGroup] = []
    pending: tuple[NccHeading, list[ArticleRef]] | None = None

    def close() -> None:
        if pending is None:
            return
        heading, articles = pending
        match = _GROUP_LABEL.match(heading.label)
        colophon = heading.anchor == "bpl_colofon" or heading.label.lower().startswith("colofon")
        groups.append(
            EditionGroup(
                anchor=heading.anchor,
                label=heading.label,
                section=match.group(1) if match else heading.label,
                page_label=match.group(2) if match else None,
                colophon=colophon,
                articles=tuple(articles),
            )
        )

    for heading in ncc.headings:
        if heading.level == 1:
            close()
            pending = (heading, [])
            continue
        if pending is None or heading.level != 2:
            raise drift("edition navigation depth")
        reference = smils.get(heading.smil_file, {}).get(heading.smil_id)
        if reference is None:
            raise SourceError(
                "The edition navigation refers to missing text.", reason="navigation_reference_missing"
            )
        pending[1].append(ArticleRef(heading.anchor, heading.label, reference[0], reference[1]))
    close()
    anchors = [a.anchor for g in groups for a in g.articles]
    if len(anchors) != len(set(anchors)):
        raise drift("duplicate article anchors")
    return EditionContents(edition, ncc.identifier, ncc.title, ncc.declared_date, ncc.multimedia_type, tuple(groups))


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def article_from_render(
    contents: EditionContents, group: EditionGroup, rendered: Mapping[str, Any]
) -> ArticleText:
    """Validate one reader-rendered article: every visible character must be in a typed block."""
    identity = (
        _text(rendered.get("anchor")),
        _text(rendered.get("content_file")),
        _text(rendered.get("fragment")),
    )
    reference = next((a for a in group.articles if (a.anchor, a.content_file, a.fragment) == identity), None)
    if reference is None or rendered.get("error"):
        raise SourceError("The reader did not render the requested article.", reason="article_not_rendered")
    blocks: list[TextBlock] = []
    unknown: list[str] = []
    for entry in _objects(rendered.get("blocks"), "rendered block list"):
        text = " ".join(_text(entry.get("text")).split())
        if not text:
            continue
        role = _text(entry.get("role")).split(" ")[0] if _text(entry.get("role")) else ""
        kind = _ROLE_KINDS.get(role)
        if kind is None:
            kind = "other"
            if role not in unknown:
                unknown.append(role)
        blocks.append(TextBlock(f"{reference.anchor}:b{len(blocks):03d}", kind, role, text))
    full_text = rendered.get("full_text")
    if not isinstance(full_text, str) or not blocks:
        raise SourceError("The reader rendered no article text.", reason="incomplete_text")
    if _squash("".join(b.text for b in blocks)) != _squash(full_text):
        raise SourceError("The rendered article contains text outside typed blocks.", reason="incomplete_text")
    canonical = json.dumps(
        [
            contents.edition.publication,
            contents.edition.item_id,
            reference.anchor,
            [[b.kind, b.source_role, b.text] for b in blocks],
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return ArticleText(
        publication=contents.edition.publication,
        edition_item_id=contents.edition.item_id,
        edition_date=contents.declared_date,
        group_label=group.label,
        anchor=reference.anchor,
        blocks=tuple(blocks),
        version_id="sha256:" + hashlib.sha256(canonical.encode()).hexdigest(),
        unknown_roles=tuple(unknown),
    )


# ---------------------------------------------------------------------------
# Personal DAISY download wizard


@dataclass(frozen=True, slots=True)
class DownloadLink:
    page_url: Secret
    token: Secret


def parse_download_link(data: object) -> DownloadLink:
    url = _required(_object(data, "download link"), "url", "download link")
    if not _https(url, RESOURCE_HOST):
        raise SourceError("Passend Lezen issued an unsupported download address.", reason="unsupported_capability")
    parts = urlsplit(url)
    token = parse_qs(parts.query).get("token", [""])[0]
    if parts.path != "/dnl/index.php" or not _TOKEN.fullmatch(token):
        raise SourceError("Passend Lezen issued an unsupported download address.", reason="unsupported_capability")
    return DownloadLink(Secret(url), Secret(token))


def check_wizard_page(html: str, link: DownloadLink) -> None:
    token = link.token.reveal()
    if f'start("{token}")' not in html or f"download.php?id={token}" not in html:
        raise drift("download wizard page")


@dataclass(frozen=True, slots=True)
class DownloadStatus:
    percent: int
    error_code: int
    message: str
    book_id: str | None


def parse_download_status(value: object) -> DownloadStatus | None:
    """`None` means the wizard does not know the preparation (`{"status":"not found"}`)."""
    body = _object(value, "download status")
    status = body.get("status")
    if status == "not found":
        return None
    code = body.get("errorCode", 0)
    if isinstance(status, str) and status.isdigit():
        status = int(status)
    if isinstance(code, str) and code.lstrip("-").isdigit():
        code = int(code)
    if type(status) is not int or type(code) is not int or not 0 <= status <= 100:
        raise drift("download status")
    book_id = _required(body, "bookId", "download book identity") if "bookId" in body else None
    return DownloadStatus(status, code, _text(body.get("errorMessage")), book_id)
