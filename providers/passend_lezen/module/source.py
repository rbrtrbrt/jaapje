"""Authenticated, browser-independent Passend Lezen source adapter.

Talks to the website's JSON middleware (`middleware.passendlezen.nl`) and Dedicon's
resources with one `httpx.AsyncClient`. The login token is sent only to the middleware;
Dedicon capability URLs are kept in `Secret`s and never returned. Every remote write is
reconciled by re-reading remote state; HTTP success alone never counts as committed.
EKT article text is the one exception to browser independence: it comes from the
authorized reader rendered by an injected `ReaderRenderer` (see `source_reader.py`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self, cast

import httpx

from . import source_parsing as parsing
from .daisy_package import prepare_daisy
from .ports import BookPackage
from .source_daisy import ensure_private_directory
from .source_models import (
    AccessError,
    AccountState,
    ArticleText,
    AuthenticationError,
    BookDetail,
    BookVariant,
    DaisyArtifact,
    EditionContents,
    EditionDiscovery,
    EditionFormat,
    EditionRef,
    ListedTitle,
    Loan,
    MutationKind,
    MutationResult,
    NetworkError,
    Outcome,
    PassendLezenError,
    Publication,
    QuotaError,
    SearchPage,
    Secret,
    SortOrder,
    SourceError,
    StorageError,
    Subscription,
)
from .source_reader import GroupRequest, ReaderRenderer

LOG = logging.getLogger("providers.passend_lezen.source")


class _CapabilityRedactor(logging.Filter):
    """httpx logs every request URL at INFO; Dedicon paths and query strings are capabilities."""

    _HOSTS = frozenset({parsing.READER_HOST, parsing.RESOURCE_HOST})

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any(
            isinstance(arg, httpx.URL) and arg.host in self._HOSTS for arg in record.args
        ):
            record.args = tuple(
                f"https://{arg.host}/<redacted>" if isinstance(arg, httpx.URL) and arg.host in self._HOSTS else arg
                for arg in record.args
            )
        return True


logging.getLogger("httpx").addFilter(_CapabilityRedactor())

APPLICATION_ID = "f3b130a9-bb8d-11ea-be08-0278bc6af4d6"  # the website's public client id
_DNL_ROOT = "https://resources.dedicon.nl/dnl/"
_MAX_ZIP_BYTES = 4 * 1024**3
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_RETRYABLE_AUTH = {"session_expired", "session_rejected", "access_denied"}
_UNKNOWN_WRITE = {"server_error", "source_drift", "response_too_large"}
_RECORD = re.compile(r"\d+\.\d+")

Attempt = Literal["accepted", "rejected", "unknown"]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _publication(value: str | Publication) -> Publication:
    if isinstance(value, Publication):
        return value
    publication = parsing.PUBLICATIONS.get(value.strip().lower())
    if publication is None:
        raise ValueError(f"Unknown publication {value!r}; known: {sorted(parsing.PUBLICATIONS)}")
    return publication


def _medium(category_code: str) -> str:
    # Mirrors the website: spoken streaming variants are requested as medium `st`.
    return {"as": "st", "dc": "dc"}.get(category_code, category_code)


class PassendLezenSource:
    """One account session. Methods are coroutine-safe; authentication is serialized."""

    def __init__(
        self,
        email: Secret | None,
        password: Secret | None,
        *,
        http: httpx.AsyncClient | None = None,
        reader: ReaderRenderer | None = None,
        clock: Callable[[], datetime] = _utc_now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        refresh_margin: timedelta = timedelta(minutes=10),
        monotonic: Callable[[], float] = time.monotonic,
        resource_concurrency: int = 4,
        request_timeout: float = 120.0,
    ) -> None:
        self._email = email
        self._password = password
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, read=120.0),
            follow_redirects=False,
            headers={"User-Agent": "Jaapje/1.0 (+assistive reader)"},
        )
        self._reader = reader
        self._clock = clock
        self._sleep = sleep
        self._monotonic = monotonic
        self._refresh_margin = refresh_margin
        self._request_timeout = request_timeout
        self._resources = asyncio.Semaphore(resource_concurrency)
        self._auth_lock = asyncio.Lock()
        self._grant: parsing.LoginGrant | None = None

    def __repr__(self) -> str:
        return f"PassendLezenSource(authenticated={self._grant is not None})"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        self._grant = None
        await self._http.aclose()

    # ------------------------------------------------------------------
    # Transport

    async def _send(
        self,
        method: str,
        url: str,
        *,
        what: str,
        params: Mapping[str, str] | None = None,
        body: object = None,
        form: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        try:
            async with asyncio.timeout(self._request_timeout):
                async with self._http.stream(
                    method,
                    url,
                    params=dict(params) if params else None,
                    json=body if form is None and body is not None else None,
                    data=dict(form) if form is not None else None,
                    headers=dict(headers or {}),
                ) as incoming:
                    content = bytearray()
                    async for chunk in incoming.aiter_bytes():
                        if len(content) + len(chunk) > _MAX_RESPONSE_BYTES:
                            raise SourceError("The source response exceeds its byte limit.", reason="response_too_large")
                        content.extend(chunk)
                    response = httpx.Response(
                        incoming.status_code,
                        headers={k: v for k, v in incoming.headers.items() if k.lower() not in {"content-encoding", "content-length"}},
                        content=bytes(content),
                        request=incoming.request,
                    )
        except (TimeoutError, httpx.TimeoutException):
            raise NetworkError(f"The {what} request timed out.", reason="timeout", retry="later") from None
        except httpx.HTTPError:
            # httpx messages embed URLs, which can be capabilities.
            raise NetworkError(f"The {what} request could not be completed.", reason="transport", retry="later") from None
        LOG.debug("%s %s -> HTTP %d", method, what, response.status_code)
        return response

    async def _api(
        self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: object = None, auth: bool
    ) -> object:
        headers = {
            "Content-Type": "application/json",
            "Origin": parsing.SITE_ROOT,
            "Referer": parsing.SITE_ROOT + "/",
        }
        if auth:
            if self._grant is None:
                raise AuthenticationError("Not signed in to Passend Lezen.", reason="not_authenticated")
            headers["webanizr-auth-website"] = self._grant.token.reveal()
        response = await self._send(
            method, parsing.API_ROOT + path, what=path, params=params, body=body, headers=headers
        )
        if response.status_code == 429:
            raise NetworkError("Passend Lezen is limiting requests.", reason="rate_limited", retry="later")
        try:
            payload: object = response.json()
        except ValueError:
            if response.status_code >= 500:
                raise SourceError("Passend Lezen had a server error.", reason="server_error", retry="later") from None
            raise parsing.drift("non-JSON response") from None
        if response.status_code >= 500:
            raise SourceError("Passend Lezen had a server error.", reason="server_error", retry="later")
        return parsing.envelope(payload)

    async def authenticate(self, *, force: bool = False) -> None:
        """Sign in (or refresh by signing in again; the website has no refresh endpoint)."""
        # Unconfigured providers remain constructible; only authenticated work is unavailable.
        async with self._auth_lock:
            if self._email is None or self._password is None:
                raise AuthenticationError("Passend Lezen credentials are not configured.", reason="not_configured")
            if (
                not force
                and self._grant is not None
                and self._grant.expires_at - self._refresh_margin > self._clock()
            ):
                return
            self._grant = None
            data = await self._api(
                "POST",
                "/passendlezen/login",
                body={
                    "username__authentication": self._email.reveal(),
                    "password__authentication": self._password.reveal(),
                    "datamodeltype__userpasslogin": "passendlezenlogin",
                    "uuid__application": APPLICATION_ID,
                    "usermode__login": "website",
                },
                auth=False,
            )
            grant = parsing.parse_login(data)
            if grant.expires_at <= self._clock():
                raise AuthenticationError("Passend Lezen issued an expired session.", reason="session_expired")
            self._grant = grant
            LOG.info("Signed in to Passend Lezen; session valid until %s", grant.expires_at.isoformat())

    async def _read(self, path: str, params: Mapping[str, str] | None = None) -> object:
        """Authenticated idempotent read, re-signing in once if the session was rejected."""
        await self.authenticate()
        try:
            return await self._api("GET", path, params=params, auth=True)
        except (AuthenticationError, AccessError) as error:
            if error.reason not in _RETRYABLE_AUTH:
                raise
        await self.authenticate(force=True)
        return await self._api("GET", path, params=params, auth=True)

    async def _attempt(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: object) -> tuple[Attempt, str]:
        """Send one write exactly once; never retried, whatever happens."""
        await self.authenticate()
        try:
            await self._api(method, path, params=params, body=body, auth=True)
        except NetworkError as error:
            return "unknown", error.reason
        except SourceError as error:
            if error.reason in _UNKNOWN_WRITE:
                return "unknown", error.reason
            return "rejected", error.reason
        except PassendLezenError as error:
            return "rejected", error.reason
        return "accepted", "accepted"

    async def _mutate(
        self,
        kind: MutationKind,
        target: str,
        desired: bool,
        probe: Callable[[], Awaitable[bool]],
        write: Callable[[], Awaitable[tuple[Attempt, str]]],
    ) -> MutationResult:
        before = await probe()  # a failed pre-read performs no write
        if before == desired:
            return MutationResult(kind, target, "not_committed", before, before, "already_in_desired_state")
        attempt, detail = await write()
        try:
            after = await probe()
        except PassendLezenError as error:
            LOG.warning("Reconciliation of %s failed: %s", kind, error.reason)
            return MutationResult(kind, target, "unknown", before, None, f"{attempt}:{detail}; reconciliation_failed")
        outcome: Outcome
        if after == desired:
            outcome = "committed"
        elif attempt == "rejected":
            outcome = "not_committed"
        else:
            outcome = "unknown"
        LOG.info("%s reconciled as %s (%s)", kind, outcome, attempt)
        return MutationResult(kind, target, outcome, before, after, f"{attempt}:{detail}")

    # ------------------------------------------------------------------
    # Catalogue

    async def search_books(
        self,
        query: str,
        *,
        facets: Mapping[str, Sequence[str]] | None = None,
        order: SortOrder = SortOrder.RELEVANCE,
        page: int = 1,
    ) -> SearchPage:
        selected = dict(facets or {})
        params = parsing.search_parameters(query, selected, order, page)
        count_params = parsing.search_parameters(query, selected, SortOrder.RELEVANCE, 1)
        items = parsing.parse_search_items(
            await self._api("GET", "/collection/overview/new", params=params, auth=False)
        )
        facet_list, total = parsing.parse_facets(
            await self._api("GET", "/collection/facetedoptions/count", params=count_params, auth=False)
        )
        size = parsing.SEARCH_PAGE_SIZE
        exhausted = (page * size >= total) if total is not None else len(items) < size
        return SearchPage(
            query=query.strip(),
            filters=tuple((k, tuple(v)) for k, v in selected.items()),
            order=order,
            page=page,
            items=items,
            total=total,
            page_size=size,
            facets=facet_list,
            exhausted=exhausted,
        )

    async def book_detail(self, record_id: str) -> BookDetail:
        if not _RECORD.fullmatch(record_id):
            raise ValueError("A catalogue record id looks like '2.77420'.")
        response = await self._send(
            "GET", f"{parsing.SITE_ROOT}/zoeken/boeken/{record_id}", what="catalogue detail page"
        )
        if response.status_code == 404:
            raise SourceError("The catalogue record does not exist.", reason="not_found")
        if response.status_code != 200:
            raise SourceError("The catalogue page could not be read.", reason="server_error", retry="later")
        page = parsing.parse_book_page(response.text)
        if page.variants_query.get("recordid__book") != record_id:
            raise parsing.drift("catalogue detail page identity")
        variants = parsing.parse_variants(
            await self._api("GET", "/collection/book/variants", params=page.variants_query, auth=False)
        )
        return BookDetail(record_id, page.title, page.author, page.description, page.properties, variants)

    # ------------------------------------------------------------------
    # Account collections

    async def account_state(self) -> AccountState:
        return parsing.parse_account_state(await self._read("/user/books/loansandreservations"))

    async def list_loans(self) -> tuple[Loan, ...]:
        return parsing.parse_loans(
            await self._read(
                "/user/books/loans", {"productform": "AL", "listtype": "Shelf", "hideproductform": "RW"}
            )
        )

    async def list_loan_history(self) -> tuple[Loan, ...]:
        return parsing.parse_loans(
            await self._read("/user/books/loans", {"listtype": "LoanHistory", "productform": "*"})
        )

    async def list_wishes(self) -> tuple[ListedTitle, ...]:
        return parsing.parse_listed_titles(await self._read("/user/books/wishes"))

    async def list_reservations(self) -> tuple[ListedTitle, ...]:
        return parsing.parse_listed_titles(await self._read("/user/books/reservations"))

    async def list_subscriptions(self) -> tuple[Subscription, ...]:
        # An anonymous edition list is an empty *success*, so the account state (which
        # does report a rejected session) vouches for the session and expected services.
        # The account state names spoken services `KT057streaming`; the index says `kt057`.
        def key(service: str, category: str) -> tuple[str, str]:
            return service.upper().removesuffix("STREAMING"), category.lower()

        expected = {key(service, category) for service, category in (await self.account_state()).subscriptions}
        subscriptions = parsing.parse_subscriptions(
            await self._read("/user/subscriptions/editions", {"format": "dtbook"})
        )
        if {key(s.service_id, s.category_code) for s in subscriptions} != expected:
            raise SourceError(
                "The subscription index disagrees with the account state.", reason="subscription_index_incomplete"
            )
        return subscriptions

    # ------------------------------------------------------------------
    # Lending mutations

    def _shelf_probe(self, item_id: str) -> Callable[[], Awaitable[bool]]:
        async def probe() -> bool:
            return any(item_id in pair for pair in (await self.account_state()).shelf)

        return probe

    def _list_probe(self, listing: Callable[[], Awaitable[tuple[ListedTitle, ...]]], variant: BookVariant) -> Callable[[], Awaitable[bool]]:
        async def probe() -> bool:
            return any(
                t.category_code.lower() in {variant.category_code.lower(), _medium(variant.category_code).lower()}
                and (t.item_id == variant.item_id or (variant.website_id and t.website_id == variant.website_id))
                for t in await listing()
            )

        return probe

    @staticmethod
    def _require_spoken(variant: BookVariant) -> None:
        if variant.category_code != "as" or not variant.digital:
            raise ValueError("Only digital spoken (streaming) book variants can be lent through this adapter.")

    async def borrow(self, variant: BookVariant) -> MutationResult:
        self._require_spoken(variant)
        return await self._mutate(
            "borrow",
            variant.item_id,
            True,
            self._shelf_probe(variant.item_id),
            lambda: self._attempt(
                "POST",
                "/checkout/customer/new",
                params={"ItemId": variant.item_id, "ProdCat": variant.category_code},
                body={},
            ),
        )

    async def return_loan(self, loan: Loan) -> MutationResult:
        if not loan.returnable:
            raise ValueError("This loan is not returnable through the website.")
        return await self._mutate(
            "return",
            loan.item_id,
            False,
            self._shelf_probe(loan.item_id),
            lambda: self._attempt(
                "PUT",
                "/checkout/customer/return",
                params={"LoisId": loan.item_id, "ProdCat": loan.category_code, "LoanType": "Shelf", "BookType": ""},
                body={},
            ),
        )

    async def renew(self, loan: Loan) -> MutationResult:
        """The website exposes no renewal request; never emulate it by return + borrow."""
        return MutationResult("renew", loan.item_id, "not_committed", None, None, "unsupported_capability")

    async def _title_list_write(
        self,
        kind: MutationKind,
        variant: BookVariant,
        desired: bool,
        listing: Callable[[], Awaitable[tuple[ListedTitle, ...]]],
        path: str,
    ) -> MutationResult:
        return await self._mutate(
            kind,
            variant.item_id,
            desired,
            self._list_probe(listing, variant),
            lambda: self._attempt(
                "PUT", path, body={"ItemId": variant.item_id, "Medium": _medium(variant.category_code)}
            ),
        )

    async def add_wish(self, variant: BookVariant) -> MutationResult:
        return await self._title_list_write("wish_add", variant, True, self.list_wishes, "/book/reserve/wish")

    async def remove_wish(self, variant: BookVariant) -> MutationResult:
        return await self._title_list_write("wish_remove", variant, False, self.list_wishes, "/book/reserve/cancel")

    async def reserve(self, variant: BookVariant) -> MutationResult:
        if not variant.in_production and variant.available:
            raise ValueError("Only titles still in production can be reserved; borrow available titles.")
        return await self._title_list_write(
            "reserve", variant, True, self.list_reservations, "/book/reserve/reservation"
        )

    async def cancel_reservation(self, variant: BookVariant) -> MutationResult:
        return await self._title_list_write(
            "cancel_reservation", variant, False, self.list_reservations, "/book/reserve/cancel"
        )

    def _subscription_probe(self, publication: Publication) -> Callable[[], Awaitable[bool]]:
        key = (publication.service_code.upper(), publication.category_code.lower())

        async def probe() -> bool:
            return key in (await self.account_state()).subscriptions

        return probe

    async def subscribe(self, publication: str | Publication) -> MutationResult:
        offer = _publication(publication)
        return await self._mutate(
            "subscribe",
            offer.service_code,
            True,
            self._subscription_probe(offer),
            lambda: self._attempt(
                "PUT",
                "/website/subscription/subscribe",
                body={"code__service": offer.service_code, "category__product": offer.category_code},
            ),
        )

    async def unsubscribe(self, publication: str | Publication) -> MutationResult:
        offer = _publication(publication)
        return await self._mutate(
            "unsubscribe",
            offer.service_code,
            False,
            self._subscription_probe(offer),
            lambda: self._attempt(
                "PUT",
                "/website/subscription/cancel",
                body={"code__service": offer.service_code.upper(), "category__product": offer.category_code.lower()},
            ),
        )

    # ------------------------------------------------------------------
    # Personal DAISY download

    async def download_daisy(
        self,
        loan: Loan,
        directory: Path,
        *,
        conditions_accepted: bool,
        poll_interval: float = 3.0,
        prepare_timeout: float = 1800.0,
        start_grace: float = 60.0,
    ) -> BookPackage:
        """Download and unpack one personal book; the caller owns its validation gate.

        `conditions_accepted` records that the user accepted the wizard's conditions
        (personal use, personal watermark, 60 titles/month). After preparation starts the
        source may count the download even if this method later fails.
        """
        if not conditions_accepted:
            raise AccessError("The personal download conditions were not accepted.", reason="conditions_not_accepted")
        if not loan.downloadable:
            raise AccessError("This loan offers no personal download.", reason="no_download")
        # The shelf's streaming ID is for lending. Dedicon accepts it when
        # issuing a wizard URL but fails to build the ZIP for that ID.
        if not loan.website_id:
            raise parsing.drift("download book identity")
        ensure_private_directory(directory)
        link = parsing.parse_download_link(
            await self._read(
                "/user/books/downloadlink",
                {
                    "loisid__book": loan.website_id,
                    "category__product": loan.category_code,
                    "lecturekind__product": loan.product_type or "AL",
                },
            )
        )
        page = await self._send("GET", link.page_url.reveal(), what="download wizard")
        if page.status_code != 200:
            raise SourceError("The download wizard is unavailable.", reason="server_error", retry="later")
        parsing.check_wizard_page(page.text, link)
        token = link.token.reveal()
        xhr = {"Referer": link.page_url.reveal(), "X-Requested-With": "XMLHttpRequest"}
        create = asyncio.create_task(
            self._send("GET", _DNL_ROOT + "createZip.php", what="download preparation", params={"id": token}, headers=xhr)
        )
        try:
            await self._await_preparation(token, loan.website_id, xhr, create, poll_interval, prepare_timeout, start_grace)
        finally:
            if not create.done():
                create.cancel()
            with contextlib.suppress(BaseException):
                await create
        staging = directory / f".staging-{uuid.uuid4().hex}.zip"
        try:
            download = await self._fetch_zip(token, link.page_url, staging)
            cancel = threading.Event()
            worker = asyncio.create_task(asyncio.to_thread(prepare_daisy, download, directory, cancel=cancel))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # The staging owner must not discard the directory under a live extractor.
                cancel.set()
                while not worker.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait((worker,))
                if not worker.cancelled():
                    worker.exception()
                raise
        finally:
            staging.unlink(missing_ok=True)

    async def _await_preparation(
        self,
        token: str,
        website_id: str,
        xhr: Mapping[str, str],
        create: asyncio.Task[httpx.Response],
        poll_interval: float,
        prepare_timeout: float,
        start_grace: float,
    ) -> None:
        started = self._monotonic()
        while True:
            await self._sleep(poll_interval)
            response = await self._send(
                "GET",
                _DNL_ROOT + "status.php",
                what="download status",
                params={"id": token, "stamp": str(int(self._clock().timestamp() * 1000))},
                headers=xhr,
            )
            if response.status_code != 200:
                raise SourceError("Dedicon did not report download progress.", reason="status_unavailable", retry="later")
            try:
                status = parsing.parse_download_status(response.json())
            except ValueError:
                raise parsing.drift("download status") from None
            if status is None:
                raise SourceError("The download preparation is unknown to Dedicon.", reason="preparation_unknown")
            if status.error_code:
                if re.search(r"limiet|maximaal|quota|limit|60", status.message, re.I):
                    raise QuotaError("The monthly download limit was reached.", reason="download_limit")
                raise SourceError("Dedicon could not prepare the download.", reason="preparation_failed", retry="later")
            if status.book_id is not None and status.book_id != website_id:
                raise parsing.drift("download book identity")
            if status.percent == 100:
                return
            elapsed = self._monotonic() - started
            failed_start = create.done() and not create.cancelled() and (
                create.exception() is not None or create.result().status_code >= 400
            )
            if failed_start and status.percent == 0 and elapsed >= start_grace:
                raise SourceError("Dedicon did not start preparing the download.", reason="preparation_failed", retry="later")
            if elapsed >= prepare_timeout:
                raise SourceError("The download preparation did not finish in time.", reason="preparation_timeout", retry="later")

    async def _fetch_zip(self, token: str, page_url: Secret, staging: Path) -> DaisyArtifact:
        try:
            descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise StorageError("The private book store is not writable.", reason="io_failure") from error
        written = 0
        digest = hashlib.sha256()
        try:
            with os.fdopen(descriptor, "wb") as output:
                try:
                    async with self._http.stream(
                        "POST",
                        _DNL_ROOT + "download.php",
                        params={"id": token},
                        data={"Download": "Start download"},
                        headers={"Referer": page_url.reveal()},
                        timeout=httpx.Timeout(60.0, read=300.0),
                    ) as response:
                        if response.status_code != 200:
                            raise SourceError("Dedicon refused the prepared download.", reason="download_refused", retry="later")
                        async for chunk in response.aiter_bytes(1024 * 1024):
                            if written == 0 and not chunk.startswith(b"PK"):
                                raise SourceError("Dedicon did not deliver a ZIP archive.", reason="not_a_zip")
                            written += len(chunk)
                            if written > _MAX_ZIP_BYTES:
                                raise SourceError("The download is implausibly large.", reason="oversized")
                            output.write(chunk)
                            digest.update(chunk)
                except httpx.HTTPError:
                    raise NetworkError("The book download was interrupted.", reason="transport", retry="later") from None
        except OSError as error:
            raise StorageError("The private book store could not be written.", reason="io_failure") from error
        if written == 0:
            raise SourceError("Dedicon delivered an empty download.", reason="not_a_zip")
        LOG.info("Downloaded personal DAISY package (%d bytes); extracting", written)
        return DaisyArtifact(staging, written, digest.hexdigest())

    # ------------------------------------------------------------------
    # Newspapers

    async def discover_newspaper_editions(
        self,
        publication: str | Publication,
        *,
        format: str = "ekt",
        mode: Literal["latest", "exact"] = "latest",
        on: date | None = None,
    ) -> EditionDiscovery:
        """Fresh authoritative index read. Raised errors mean failed discovery, never absence."""
        offer = _publication(publication)
        if format != offer.format.value:
            raise ValueError("Only the daily electronic (EKT) editions are discoverable here.")
        if (mode == "exact") != (on is not None):
            raise ValueError("Exact discovery needs a date; latest discovery takes none.")
        data = await self._read(
            "/borrower/periodical/allowed/editions", {"format": "Daisy 2.02", "perCode": offer.service_code}
        )
        return parsing.select_edition(parsing.parse_editions(data, offer), offer, mode, on, self._clock())

    async def _capability(self, edition: EditionRef) -> parsing.ReaderCapability:
        if edition.format is not EditionFormat.EKT:
            raise ValueError("Only EKT editions have a text reader.")
        return parsing.parse_capability(await self._read("/user/books/ekt/playlink", {"loisid__book": edition.item_id}))

    async def _resource(self, base: str, name: str) -> str:
        async with self._resources:
            response = await self._send("GET", base + name, what="edition resource")
        if response.status_code != 200:
            raise SourceError("An edition file could not be read.", reason="resource_unavailable", retry="later")
        return response.text

    async def edition_contents(self, edition: EditionRef) -> EditionContents:
        capability = await self._capability(edition)
        manifest = capability.ncc_url.reveal()
        base = manifest[: manifest.rindex("/") + 1]
        ncc = parsing.parse_ncc(await self._resource(base, "ncc.html"))
        files = ncc.smil_files
        texts = await asyncio.gather(*(self._resource(base, name) for name in files))
        smils = {name: parsing.parse_smil(text) for name, text in zip(files, texts, strict=True)}
        return parsing.build_contents(edition, ncc, smils)

    async def article_text(
        self, contents: EditionContents, anchors: Sequence[str] | None = None
    ) -> tuple[ArticleText, ...]:
        """Complete typed text of the requested articles (default: every non-colophon article)."""
        if self._reader is None:
            raise SourceError("No authorized reader renderer is configured.", reason="renderer_unavailable")
        wanted = list(anchors) if anchors is not None else [a.anchor for a in contents.articles]
        known = {a.anchor for g in contents.groups for a in g.articles}
        unknown = [a for a in wanted if a not in known]
        if unknown or len(set(wanted)) != len(wanted) or not wanted:
            raise ValueError("Article anchors must be unique members of these contents.")
        requests: list[GroupRequest] = []
        for index, group in enumerate(contents.groups):
            selected = tuple(a.anchor for a in group.articles if a.anchor in wanted)
            if selected:
                requests.append(GroupRequest(index, group.label, group.articles, selected))
        capability = await self._capability(contents.edition)
        rendered = await self._reader.render(capability.reader_url, len(contents.groups), requests)
        if len(rendered) != len(requests):
            raise SourceError("The reader skipped navigation groups.", reason="incomplete_text")
        by_anchor: dict[str, ArticleText] = {}
        for request, result in zip(requests, rendered, strict=True):
            group = contents.groups[request.index]
            articles: object = result.get("articles")
            if not isinstance(articles, list):
                raise SourceError("The reader skipped articles.", reason="incomplete_text")
            checked = cast(list[Mapping[str, Any]], articles)
            if len(checked) != len(request.selected):
                raise SourceError("The reader skipped articles.", reason="incomplete_text")
            for article in checked:
                text = parsing.article_from_render(contents, group, article)
                by_anchor[text.anchor] = text
        missing = [a for a in wanted if a not in by_anchor]
        if missing:
            raise SourceError("The reader skipped articles.", reason="incomplete_text")
        return tuple(by_anchor[a] for a in wanted)


def credentials_from_env(env: Mapping[str, str]) -> tuple[Secret, Secret]:
    """Read PASSEND_LEZEN_EMAIL/PASSWORD without echoing them in any error."""
    email = env.get("PASSEND_LEZEN_EMAIL", "")
    password = env.get("PASSEND_LEZEN_PASSWORD", "")
    if not email or not password:
        raise AuthenticationError("Passend Lezen credentials are not configured.", reason="missing_credentials")
    return Secret(email), Secret(password)
