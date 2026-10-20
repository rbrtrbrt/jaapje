"""Authenticated, courteous NRC source and private durable editorial metadata.

The website's edition index is authoritative for dates. Its edition document is
membership, not a source of subscriber entitlement. Article access is established
independently through login-status and the same Zephr decision used by NRC's UI.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, date, datetime, timedelta
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from curl_cffi.requests import AsyncSession, Response
from curl_cffi.requests.exceptions import RequestException
from selectolax.parser import HTMLParser

from .contracts import Json, NRCError, Unavailable
from .source_parsing import ORIGIN, objects, parse_article, parse_edition, parse_index, safe_url

_AMSTERDAM = ZoneInfo("Europe/Amsterdam")
_ARCHIVE_START = "1970-01"
_MAX_MONTHS = 12
_REDIRECTS = {301, 302, 303, 307, 308}


def _day(value: object) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise NRCError("nrc.argument", "An edition date must be a fully specified ISO date.")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise NRCError("nrc.argument", "The edition date is not a valid calendar date.") from exc


def _month_shift(value: str, step: int) -> str:
    year, month = (int(part) for part in value.split("-"))
    index = year * 12 + month - 1 + step
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Source:
    """One async session; all request starts, including redirects, are serialized."""

    def __init__(
        self, root: Path, *, username: str | None = None, password: str | None = None
    ) -> None:
        self._root = root / "source"
        try:
            self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._root.chmod(0o700)
        except OSError as exc:
            raise NRCError("nrc.storage", "The private NRC source cache is not writable.") from exc
        self._username = username
        self._password = password
        self._session: AsyncSession[Response] = AsyncSession(
            impersonate="chrome", timeout=45, max_clients=1
        )
        self._request_lock = asyncio.Lock()
        self._auth_lock = asyncio.Lock()
        self._last_start = float("-inf")
        self._interval = 2.0
        self._auth_checked = float("-inf")
        self._session_id = str(uuid.uuid4())
        self._closed = False
        self._state: Json = {"editions": {}, "articles": {}, "indexes": {}}
        self.access: Json = {
            "authentication": "unknown",
            "entitlement": "unknown",
            "permissions": [],
            "checked_at": None,
            "evidence": [],
        }
        self.discovery: Json = {
            "complete": False,
            "exhausted": False,
            "continuation": None,
            "next_cursor": None,
        }
        self._load()

    def _load(self) -> None:
        state_path = self._root / "metadata.json"
        if state_path.exists():
            try:
                data: object = json.loads(state_path.read_text())
                if not isinstance(data, dict) or not all(
                    isinstance(data.get(k), dict) for k in self._state
                ):
                    raise ValueError("metadata structure")
                self._state = cast(Json, data)
            except (OSError, ValueError) as exc:
                raise NRCError(
                    "nrc.storage",
                    "The cached NRC metadata cannot be read safely.",
                    reason="invalid_artifact",
                ) from exc
        cookie_path = self._root / "session.json"
        if cookie_path.exists():
            try:
                cookie_path.chmod(0o600)
                cookie_data: Json = json.loads(cookie_path.read_text())
                value = cookie_data.get("nrcnl_session_id")
                expires = cookie_data.get("expires")
                if isinstance(value, str) and (not expires or float(expires) > time.time()):
                    self._session.cookies.set(
                        "nrcnl_session_id", value, domain="www.nrc.nl", path="/"
                    )
            except OSError, ValueError, TypeError, AttributeError:
                # A rejected/expired authentication cache is not loss of article metadata.
                pass

    def _save(self, name: str, value: Json) -> None:
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._root, prefix=".pending-", delete=False
            ) as handle:
                temporary = Path(handle.name)
                json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self._root / name)
            fd = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise NRCError(
                "nrc.storage", "NRC source state could not be saved.", reason="io_failure"
            ) from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _persist(self) -> None:
        self._save("metadata.json", self._state)

    def _save_session(self) -> None:
        for cookie in cast(Iterable[Cookie], self._session.cookies.jar):
            if cookie.name == "nrcnl_session_id" and cookie.domain.lstrip(".") in {
                "nrc.nl",
                "www.nrc.nl",
            }:
                self._save(
                    "session.json", {"nrcnl_session_id": cookie.value, "expires": cookie.expires}
                )
                return

    def cached_article(self, article_id: str) -> Json | None:
        value = self._state["articles"].get(article_id)
        return copy.deepcopy(cast(Json, value)) if isinstance(value, dict) else None

    def cached_edition(self, date: str) -> Json | None:
        value = self._state["editions"].get(date)
        return copy.deepcopy(cast(Json, value)) if isinstance(value, dict) else None

    def cached_editions(self) -> list[Json]:
        result: dict[str, Json] = {}
        for index in self._state["indexes"].values():
            for item in objects(index.get("editions")):
                result[item["edition_date"]] = item
        result.update(self._state["editions"])
        return copy.deepcopy(sorted(result.values(), key=lambda item: item["edition_date"]))

    async def _send(
        self,
        method: Literal["GET", "POST"],
        url: str,
        *,
        data: dict[str, str] | None = None,
        payload: Json | None = None,
        stream: bool = False,
    ) -> Response:
        if self._closed:
            raise NRCError("nrc.network", "The NRC source has been closed.")
        await asyncio.sleep(max(0, self._interval - (time.monotonic() - self._last_start)))
        self._last_start = time.monotonic()
        try:
            return await self._session.request(
                method, url, data=data, json=payload, allow_redirects=False, stream=stream
            )
        except RequestException:
            # Curl's exception strings can contain service tickets, cookies or URLs.
            raise NRCError(
                "nrc.network", "The request to NRC could not be completed.", "retry"
            ) from None

    async def _redirected(
        self,
        method: Literal["GET", "POST"],
        url: str,
        *,
        data: dict[str, str] | None = None,
        payload: Json | None = None,
        stream: bool = False,
    ) -> Response:
        url = safe_url(url)
        for _ in range(11):
            response = await self._send(method, url, data=data, payload=payload, stream=stream)
            if response.status_code not in _REDIRECTS:
                try:
                    self._check_response(response)
                except NRCError:
                    if stream:
                        await response.aclose()
                    raise
                return response
            location = response.headers.get("location")
            if stream:
                await response.aclose()
            if not location:
                raise NRCError(
                    "nrc.drift", "NRC returned a redirect without a destination.", "recon"
                )
            destination = safe_url(location, url)
            if method == "POST":
                if response.status_code in {301, 302, 303}:
                    method, data, payload = "GET", None, None
                elif urlsplit(destination).netloc != urlsplit(url).netloc:
                    raise NRCError(
                        "nrc.drift",
                        "NRC attempted to redirect private form data to another host.",
                        "recon",
                    )
            url = destination
        raise NRCError("nrc.drift", "NRC returned too many redirects.", "recon")

    def _check_response(self, response: Response) -> None:
        status = response.status_code
        if 200 <= status < 300:
            return
        if status == 403 and self.access["authentication"] == "authenticated":
            raise NRCError(
                "nrc.access",
                "NRC denied this source for the authenticated account.",
                reason="entitlement_denied",
            )
        if status in {401, 403}:
            self._auth_checked = float("-inf")
            self.access.update(authentication="unknown", permissions=[])
            raise NRCError("nrc.auth", "NRC rejected the account session.", "reauthenticate")
        if status == 404:
            raise NRCError("nrc.not_found", "The requested NRC source was not found.")
        if status == 429:
            raise NRCError("nrc.rate_limit", "NRC temporarily limited requests.", "backoff")
        raise NRCError("nrc.server", f"NRC returned HTTP {status}.", "backoff")

    async def _request(
        self,
        method: Literal["GET", "POST"],
        url: str,
        *,
        data: dict[str, str] | None = None,
        payload: Json | None = None,
    ) -> Response:
        async with self._request_lock:
            return await self._redirected(method, url, data=data, payload=payload)

    async def _json(
        self, method: Literal["GET", "POST"], url: str, *, payload: Json | None = None
    ) -> Any:
        response = await self._request(method, url, payload=payload)
        if "json" not in response.headers.get("content-type", "").lower():
            raise NRCError("nrc.drift", "NRC returned a non-JSON source response.", "recon")
        try:
            return json.loads(response.content)
        except (ValueError, UnicodeError) as exc:
            raise NRCError("nrc.drift", "NRC returned invalid JSON.", "recon") from exc

    async def _status(self) -> bool:
        data: object = await self._json("GET", ORIGIN + "/login-status")
        if not isinstance(data, dict):
            raise NRCError(
                "nrc.drift", "NRC's authentication status has an unknown structure.", "recon"
            )
        status = cast(Json, data)
        authenticated = bool(
            status.get("uuid") or status.get("username") or status.get("emailAddress")
        )
        permissions: object = status.get("permissions", [])
        self.access = {
            "authentication": "authenticated" if authenticated else "unauthenticated",
            "entitlement": "unknown",
            "permissions": [p for p in cast(list[object], permissions) if isinstance(p, str)]
            if isinstance(permissions, list)
            else [],
            "checked_at": _now(),
            "evidence": [
                "NRC login-status identity present"
                if authenticated
                else "NRC login-status identity absent"
            ],
        }
        self._auth_checked = time.monotonic()
        return authenticated

    async def _authenticate(self) -> None:
        async with self._auth_lock:
            if time.monotonic() - self._auth_checked < 300:
                if (
                    self.access["authentication"] != "authenticated"
                    and self._username
                    and self._password
                ):
                    raise NRCError(
                        "nrc.auth", "NRC account authentication was not accepted.", "reauthenticate"
                    )
                return
            if await self._status():
                self._save_session()
                return
            if not self._username or not self._password:
                return
            response = await self._request("GET", ORIGIN + "/login/?return_to=/")
            tree = HTMLParser(response.text)
            form = next(
                (
                    node
                    for node in tree.css("form")
                    if node.css_first('input[name="password"]') is not None
                ),
                None,
            )
            if form is None:
                raise NRCError(
                    "nrc.auth", "NRC did not provide its account login form.", "reauthenticate"
                )
            target = safe_url(form.attributes.get("action") or response.url, response.url)
            if urlsplit(target).hostname != "login.nrc.nl":
                raise NRCError(
                    "nrc.auth",
                    "NRC's account login form has an unexpected destination.",
                    "reauthenticate",
                )
            fields: dict[str, str] = {}
            for node in form.css("input[name]"):
                attrs = node.attributes
                name = attrs.get("name")
                if not name or "disabled" in attrs:
                    continue
                kind = attrs.get("type", "text")
                if kind in {"checkbox", "radio"} and "checked" not in attrs:
                    continue
                fields[name] = attrs.get("value") or ("on" if kind in {"checkbox", "radio"} else "")
            if not fields.get("execution") or not {"username", "password"}.issubset(fields):
                raise NRCError(
                    "nrc.auth", "NRC's account login form has changed.", "reauthenticate"
                )
            # The CAS form's relative action drops ?service=. Retain that observed
            # flow parameter; otherwise valid credentials do not establish NRC SSO.
            parsed = urlsplit(target)
            query = dict(parse_qsl(parsed.query))
            service = dict(parse_qsl(urlsplit(response.url).query)).get("service")
            if service:
                query.setdefault("service", safe_url(service))
            target = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))
            fields.update(username=self._username, password=self._password)
            await self._request("POST", target, data=fields)
            self._auth_checked = float("-inf")
            if not await self._status():
                raise NRCError(
                    "nrc.auth", "NRC account authentication was not accepted.", "reauthenticate"
                )
            self._save_session()

    async def _index(self, month: str | None = None, *, refresh: bool = False) -> list[Json]:
        key = month or "recent"
        cached = self._state["indexes"].get(key)
        # Historical completed months are stable; current/recent indices are refreshed.
        current_month = datetime.now(_AMSTERDAM).strftime("%Y-%m")
        if cached and not refresh and month and month < current_month:
            return copy.deepcopy(cached["editions"])
        suffix = month.replace("-", "/") + "/" if month else ""
        data: object = await self._json("GET", ORIGIN + "/de/data/NH/" + suffix)
        result = parse_index(data, month=month)
        self._state["indexes"][key] = {"editions": result, "retrieved_at": _now(), "complete": True}
        self._persist()
        return copy.deepcopy(result)

    async def editions(self, selector: Json, anchor_date: str | None = None) -> list[Json]:
        mode = selector.get("mode", "latest")
        today = (
            _day(selector["_as_of"]) if "_as_of" in selector else datetime.now(_AMSTERDAM).date()
        )
        self.discovery = {
            "mode": mode,
            "complete": True,
            "exhausted": True,
            "examined_months": 0,
            "continuation": None,
            "next_cursor": None,
            "absence_basis": "authoritative_month_index",
        }
        if mode == "latest":
            values = await self._index()
            if not values:
                raise NRCError("nrc.drift", "NRC's recent edition index is empty.", "recon")
            return [values[-1]]
        if mode in {"today", "yesterday", "exact"}:
            dates: object = (
                selector.get("dates")
                if mode == "exact"
                else [(today - timedelta(days=mode == "yesterday")).isoformat()]
            )
            if not isinstance(dates, list) or not 1 <= len(cast(list[object], dates)) <= 8:
                raise NRCError(
                    "nrc.argument", "Exact edition selection requires one to eight dates."
                )
            days = [_day(value).isoformat() for value in cast(list[object], dates)]
            indexed: dict[str, Json] = {}
            for month in dict.fromkeys(day[:7] for day in days):
                indexed.update((v["edition_date"], v) for v in await self._index(month))
                self.discovery["examined_months"] += 1
            return [
                indexed.get(
                    day,
                    {
                        "edition_date": day,
                        "title": "NRC",
                        "availability": "absent",
                        "reason": "edition_absent",
                        "evidence": "authoritative_month_index",
                    },
                )
                for day in days
            ]
        if mode in {"previous", "next", "before", "latest_saturday"}:
            if mode == "latest_saturday":
                anchor = today + timedelta(days=1)
                direction = -1
            else:
                value = (
                    selector.get("date")
                    if mode == "before"
                    else selector.get("anchor_date") or anchor_date
                )
                if value is None:
                    raise Unavailable("missing_context", required="anchor_date")
                anchor = _day(value)
                direction = 1 if mode == "next" else -1
            month = anchor.strftime("%Y-%m")
            for examined in range(_MAX_MONTHS):
                values = await self._index(month)
                self.discovery["examined_months"] = examined + 1
                candidates = [
                    v
                    for v in values
                    if (
                        v["edition_date"] > anchor.isoformat()
                        if direction > 0
                        else v["edition_date"] < anchor.isoformat()
                    )
                ]
                if mode == "latest_saturday":
                    candidates = [v for v in candidates if _day(v["edition_date"]).weekday() == 5]
                if candidates:
                    return [candidates[0] if direction > 0 else candidates[-1]]
                month = _month_shift(month, direction)
                if month < _ARCHIVE_START or (direction > 0 and month > today.strftime("%Y-%m")):
                    raise Unavailable("end_of_scope", anchor_date=anchor.isoformat())
            self.discovery.update(
                complete=False, exhausted=False, continuation=month, next_cursor=month
            )
            raise Unavailable("coverage_incomplete", coverage=copy.deepcopy(self.discovery))
        if mode not in {"range", "all_available"}:
            raise NRCError("nrc.argument", "The edition selector mode is not supported.")
        if mode == "range":
            start, end = _day(selector.get("from")), _day(selector.get("through"))
            if start > end:
                raise NRCError("nrc.argument", "The edition range is reversed.")
            first, last, step = start.strftime("%Y-%m"), end.strftime("%Y-%m"), 1
        else:
            recent = await self._index()
            first = recent[-1]["edition_date"][:7] if recent else today.strftime("%Y-%m")
            last, step = _ARCHIVE_START, -1
            start, end = _day(_ARCHIVE_START + "-01"), today
        continuation = selector.get("continuation")
        if continuation is not None:
            if not isinstance(continuation, str) or not re.fullmatch(r"\d{4}-\d{2}", continuation):
                raise NRCError("nrc.argument", "The archive continuation is invalid.")
            _day(continuation + "-01")
            if not min(first, last) <= continuation <= max(first, last):
                raise NRCError(
                    "nrc.argument", "The archive continuation is outside the selected scope."
                )
            first = continuation
        result: dict[str, Json] = {}
        month = first
        for examined in range(_MAX_MONTHS):
            values = await self._index(month)
            self.discovery["examined_months"] = examined + 1
            result.update(
                (v["edition_date"], v)
                for v in values
                if mode == "all_available"
                or start.isoformat() <= v["edition_date"] <= end.isoformat()
            )
            if month == last:
                break
            month = _month_shift(month, step)
        else:
            self.discovery.update(
                complete=False, exhausted=False, continuation=month, next_cursor=month
            )
        self.discovery["archive"] = {
            "title": "NRC",
            "advertised_from_year": 1970,
            "readable_article_coverage": "not_exhaustively_verified",
            "indexed_editions": len(result),
        }
        return sorted(result.values(), key=lambda item: item["edition_date"])

    async def edition(self, date: str) -> Json:
        day = _day(date).isoformat()
        cached = self.cached_edition(day)
        if cached and cached.get("membership_loaded"):
            await self._authenticate()
            self._authorize_pdf(cached)
            self._state["editions"][day] = copy.deepcopy(cached)
            self._persist()
            return cached
        index = await self._index(day[:7])
        if not any(item["edition_date"] == day for item in index):
            raise Unavailable(
                "edition_absent", edition_date=day, evidence="authoritative_month_index"
            )
        value: object = await self._json(
            "GET", ORIGIN + "/de/data/NH/" + day.replace("-", "/") + "/"
        )
        if not isinstance(value, dict):
            raise NRCError("nrc.drift", "NRC returned an invalid edition document.", "recon")
        edition = parse_edition(cast(Json, value), day)
        await self._authenticate()
        self._authorize_pdf(edition)
        edition["retrieved_at"] = _now()
        for listed in objects(edition.get("articles")):
            aid = listed["article_id"]
            old = self._state["articles"].get(aid, {})
            placements = old.get("occurrences", [])
            for occurrence in listed["occurrences"]:
                if occurrence not in placements:
                    placements.append(occurrence)
            self._state["articles"][aid] = {**listed, **old, "occurrences": placements}
        self._state["editions"][day] = edition
        self._persist()
        return copy.deepcopy(edition)

    def _authorize_pdf(self, value: Json) -> None:
        permissions = set(self.access.get("permissions", []))
        allowed = self.access["authentication"] == "authenticated" and bool(
            permissions
            & {
                "nrch-archief",
                "nrch-digitale-editie-zesdaags",
                "nrch-digitale-editie-zaterdag",
                "nrcnext-digitale-editie",
                "nrc-nabezorging",
            }
        )
        if value.get("article_id"):
            allowed = (
                self.access["authentication"] == "authenticated"
                and value.get("access", {}).get("entitlement") == "granted"
            )
        if allowed and value.get("pdf_source"):
            value["pdf_url"] = value["pdf_source"]
        else:
            value.pop("pdf_url", None)

    async def _entitlement(self, article: Json, tree: HTMLParser, metadata: Json) -> Json:
        attrs = tree.body.attributes if tree.body else {}
        now = datetime.now(UTC)
        published = metadata.get("datePublished")
        modified = metadata.get("dateModified")
        payload: Json = {
            "sdkFeatureSlug": "nrcnl",
            "session": self._session_id,
            "path": urlsplit(article["url"]).path,
            "context-referrer": "",
            "article-id": int(article["article_id"][1:]),
            "article-author": ",".join(article["authors"]),
            "article-section": article.get("web_section") or "",
            "article-type": article.get("genre") or "",
            "article-state": "regular",
            "article-rubric": article.get("rubric") or "",
            "article-dossier": attrs.get("data-article-dossier") or "",
            "article-is-runner": attrs.get("data-article-is-runner") == "1",
            "article-is-datajournalism": "datajournalistiek" in article["topics"],
            "visitor-platform": "other",
            "context-origin": "de" if article.get("occurrences") else "other",
            "context-newsletter": "",
        }
        for label, timestamp in (("published", published), ("modified", modified)):
            if isinstance(timestamp, str):
                try:
                    stamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        raise ValueError("timezone missing")
                    hours = int((now - stamp).total_seconds() // 3600)
                    payload[f"article-date-{label}"] = stamp.isoformat()
                    payload[f"article-hours-ago-{label}"] = hours
                    payload[f"article-days-ago-{label}"] = hours // 24
                except ValueError:
                    pass
        if metadata.get("isAccessibleForFree") is True:
            payload["article-state"] = "free"
        else:
            try:
                expire = int(attrs.get("data-paywall-article-expire-days") or "0")
                if payload.get("article-days-ago-modified", -1) >= expire:
                    payload["article-state"] = "archive"
            except ValueError:
                pass
        value: object = await self._json("POST", ORIGIN + "/paywall-api/api/zephr", payload=payload)
        if not isinstance(value, dict):
            raise NRCError(
                "nrc.drift", "NRC's article access decision has an unknown structure.", "recon"
            )
        decision = cast(Json, value)
        subject = decision.get("subject")
        entitlement = (
            "granted"
            if subject in {"allow", "topbanner"}
            else "denied"
            if decision.get("paywallId")
            else "unknown"
        )
        has_text = any(b["kind"] != "caption" for b in article["blocks"])
        complete = entitlement == "granted" and has_text
        return {
            "authentication": self.access["authentication"],
            "entitlement": entitlement,
            "text": "full" if complete else "none",
            "complete": complete,
            "checked_at": _now(),
            "evidence": [
                "NRC login-status",
                f"NRC Zephr subject: {subject if subject in {'allow', 'paywall', 'topbanner'} else 'unknown'}",
            ],
            "reason": None
            if complete
            else "no_editorial_text"
            if entitlement == "granted"
            else "entitlement_denied"
            if entitlement == "denied"
            else "entitlement_unknown",
        }

    async def article(self, article_id: str, *, refresh: bool = False) -> Json:
        if not re.fullmatch(r"a[0-9]+", article_id):
            raise NRCError("nrc.argument", "An NRC article identity must be a followed by digits.")
        cached = self.cached_article(article_id)
        if (
            cached
            and cached.get("metadata_complete")
            and not refresh
            and cached.get("access", {}).get("entitlement") == "granted"
        ):
            return cached
        await self._authenticate()
        # The ordinary article handler resolves its stable suffix and redirects to
        # its canonical date/slug; this was observed against the real NRC server.
        url = cached.get("url") if cached else None
        if not isinstance(url, str):
            url = f"{ORIGIN}/nieuws/2000/01/01/artikel-{article_id}"
        response = await self._request("GET", url)
        if "html" not in response.headers.get("content-type", "").lower():
            raise NRCError("nrc.drift", "NRC returned a non-HTML article response.", "recon")
        article, tree, metadata = parse_article(response.text, response.url, article_id)
        article["occurrences"] = cached.get("occurrences", []) if cached else []
        if cached and cached.get("print_title"):
            article["print_title"] = cached["print_title"]
        article["access"] = await self._entitlement(article, tree, metadata)
        self.access["last_article"] = {"article_id": article_id, **article["access"]}
        if article["access"]["entitlement"] != "granted":
            # SSR is not the rendered access boundary: never return an entire body
            # merely because its hidden HTML happened to contain it.
            article["blocks"] = []
            article["version_id"] = None
        self._authorize_pdf(article)
        article["retrieved_at"] = _now()
        self._state["articles"][article_id] = article
        self._persist()
        return copy.deepcopy(article)

    async def download(self, url: str, destination: Path) -> None:
        url = safe_url(url)
        # Source URLs are private module-issued references, never arbitrary callers.
        if "/de/data/" in urlsplit(url).path:
            await self._authenticate()
            if self.access["authentication"] != "authenticated":
                raise NRCError(
                    "nrc.auth", "NRC export requires an authenticated account.", "reauthenticate"
                )
        temporary: Path | None = None
        response: Response | None = None
        async with self._request_lock:
            try:
                response = await self._redirected("GET", url, stream=True)
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if content_type not in {
                    "application/pdf",
                    "audio/mpeg",
                    "audio/mp3",
                    "audio/x-mpeg",
                    "application/octet-stream",
                }:
                    raise NRCError(
                        "nrc.drift", "NRC returned an unexpected download format.", "recon"
                    )
                destination.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=destination.parent, prefix=".nrc-download-", delete=False
                ) as handle:
                    temporary = Path(handle.name)
                    size = 0
                    async for chunk in cast(AsyncIterator[bytes], response.aiter_content()):
                        if chunk:
                            handle.write(chunk)
                            size += len(chunk)
                    expected = response.headers.get("content-length")
                    if not size or (expected and expected.isdigit() and size != int(expected)):
                        raise NRCError(
                            "nrc.network", "The NRC download ended before completion.", "retry"
                        )
                    handle.flush()
                    os.fsync(handle.fileno())
                temporary.replace(destination)
            except RequestException:
                raise NRCError(
                    "nrc.network", "The NRC download could not be completed.", "retry"
                ) from None
            except OSError as exc:
                raise NRCError(
                    "nrc.storage",
                    "The downloaded NRC copy could not be saved.",
                    reason="io_failure",
                ) from exc
            finally:
                if response is not None:
                    await response.aclose()
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._session.close()
