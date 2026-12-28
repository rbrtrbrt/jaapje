"""PassendLezenSource against a fake transport serving recorded, sanitized responses."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import logging
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from providers.passend_lezen.module.source import PassendLezenSource
from providers.passend_lezen.module.source_models import (
    AccessError,
    AuthenticationError,
    BookVariant,
    EditionFormat,
    EditionRef,
    Loan,
    NetworkError,
    QuotaError,
    Secret,
    SortOrder,
    SourceError,
)
from providers.passend_lezen.module.source_reader import GroupRequest
from providers.passend_lezen.tests.source_test_audio import tiny_mp3

FIXTURES = Path(__file__).parent / "fixtures"
MIDDLEWARE: dict[str, Any] = json.loads((FIXTURES / "middleware.json").read_text())
TOKEN = MIDDLEWARE["login_success"]["data"]["result@login"]["token__login"]
NOW = datetime(2026, 2, 3, 12, 0, tzinfo=UTC)
EMAIL, PASSWORD = "lezer@example.invalid", "geheim-wachtwoord"
API = "/headless/api/v2.0.0"
EKT_BASE = "/contentEKT/bpl/000000/627030226/0000dead/"


def body(name: str) -> Any:
    return copy.deepcopy(MIDDLEWARE[name])


Handler = Callable[[httpx.Request], httpx.Response]


@dataclass
class Site:
    """Routes by (method, path); each route is a list consumed in order (last one repeats)."""

    routes: dict[tuple[str, str], list[Handler | Exception]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def on(self, method: str, path: str, *replies: Handler | Exception | dict[str, Any] | str, status: int = 200) -> None:
        handlers: list[Handler | Exception] = []
        for reply in replies:
            if isinstance(reply, Exception) or callable(reply):
                handlers.append(reply)
            elif isinstance(reply, str):
                handlers.append(lambda _r, text=reply, code=status: httpx.Response(code, text=text))
            else:
                handlers.append(lambda _r, value=reply, code=status: httpx.Response(code, json=value))
        self.routes[(method, path)] = handlers

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handlers = self.routes.get((request.method, request.url.path))
        if not handlers:
            raise AssertionError(f"unexpected request {request.method} {request.url.path}")
        handler = handlers.pop(0) if len(handlers) > 1 else handlers[0]
        if isinstance(handler, Exception):
            raise handler
        return handler(request)

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]


class Clock:
    def __init__(self) -> None:
        self.now = NOW
        self.mono = 0.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    async def sleep(self, seconds: float) -> None:
        self.mono += seconds
        self.now += timedelta(seconds=seconds)
        await asyncio.sleep(0)


def make_source(site: Site, clock: Clock | None = None, reader: Any = None) -> PassendLezenSource:
    clock = clock or Clock()
    return PassendLezenSource(
        Secret(EMAIL),
        Secret(PASSWORD),
        http=httpx.AsyncClient(transport=httpx.MockTransport(site)),
        reader=reader,
        clock=clock,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def logged_in_site() -> Site:
    site = Site()
    site.on("POST", API + "/passendlezen/login", body("login_success"))
    return site


def account(*, shelf: Sequence[tuple[str, str]] = (), subscriptions: Sequence[tuple[str, str]] = ()) -> dict[str, Any]:
    value = body("account_state")
    value["data"]["list@bookshelf"] = [
        {"loisid@book": item, "strippedloisid@book": website, "status@checkout": "Processed"} for item, website in shelf
    ]
    value["data"]["list@subscriptions"] = [{"id@service": s, "category@product": c} for s, c in subscriptions]
    return value


VARIANT = BookVariant(
    "a900001s", "a900001", "Streaming", "as", True, False, True, True, True, True, False,
    "Nederlandse stem", "Vrouwelijk", "1:39", 5940, "", "",
)
LOAN = Loan("a900001s", "a900001", "Boek", "Auteur", "as", "AL", date(2026, 2, 1), date(2026, 4, 1), True, True, True, "/x")


# --- authentication -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("email", "password"),
    [(None, None), (Secret(EMAIL), None), (None, Secret(PASSWORD))],
    ids=["absent", "email_only", "password_only"],
)
@pytest.mark.parametrize("operation", ["authenticate", "account", "contents", "article", "borrow"])
async def test_unconfigured_credentials_refuse_authenticated_work_before_http_or_reader(
    email: Secret | None, password: Secret | None, operation: str, caplog: pytest.LogCaptureFixture
) -> None:
    from providers.passend_lezen.module.source_models import (
        ArticleRef,
        EditionContents,
        EditionGroup,
    )

    site = Site()
    reader = FakeReader(rendered())
    contents = EditionContents(
        EDITION, "627030226", "NRC", date(2026, 2, 3), "textOnly",
        (EditionGroup("group", "Group", "Group", None, False,
                      (ArticleRef("d1e23", "Title", "one-content.html", "d1e23"),)),),
    )
    async with PassendLezenSource(
        email, password, http=httpx.AsyncClient(transport=httpx.MockTransport(site)), reader=reader, clock=Clock()
    ) as source:
        with pytest.raises(AuthenticationError) as error:
            if operation == "authenticate":
                await source.authenticate()
            elif operation == "account":
                await source.account_state()
            elif operation == "contents":
                await source.edition_contents(EDITION)
            elif operation == "article":
                await source.article_text(contents)
            else:
                await source.borrow(VARIANT)
    assert error.value.kind.value == "authentication" and error.value.reason == "not_configured"
    assert site.requests == [] and reader.calls == []
    diagnostic = str(error.value.envelope()) + caplog.text
    assert EMAIL not in diagnostic and PASSWORD not in diagnostic


async def test_public_catalogue_and_local_capability_metadata_remain_available_without_credentials() -> None:
    site = Site()
    site.on("GET", API + "/collection/overview/new", body("search_page_1"))
    site.on("GET", API + "/collection/facetedoptions/count", body("facets"))
    site.on("GET", "/zoeken/boeken/2.10001", (FIXTURES / "book_detail.html").read_text())
    site.on("GET", API + "/collection/book/variants", body("variants_book"))
    async with PassendLezenSource(None, None, http=httpx.AsyncClient(transport=httpx.MockTransport(site))) as source:
        page = await source.search_books("synthetisch")
        detail = await source.book_detail("2.10001")
        renewal = await source.renew(LOAN)
        status = repr(source)
    assert page.items[0].record_id == detail.record_id == "2.10001"
    assert renewal.detail == "unsupported_capability" and "authenticated=False" in status
    assert not site.calls("POST", API + "/passendlezen/login")


async def test_login_token_is_sent_only_to_middleware_and_reused_until_near_expiry() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", body("account_state"))
    source = make_source(site)
    await source.account_state()
    await source.account_state()
    (login,) = site.calls("POST", API + "/passendlezen/login")
    sent = json.loads(login.content)
    assert sent["username__authentication"] == EMAIL and sent["usermode__login"] == "website"
    reads = site.calls("GET", API + "/user/books/loansandreservations")
    assert all(r.headers["webanizr-auth-website"] == TOKEN for r in reads)
    assert "webanizr-auth-website" not in login.headers


async def test_session_is_refreshed_by_signing_in_again_before_expiry() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", body("account_state"))
    clock = Clock()
    source = make_source(site, clock)
    await source.account_state()
    clock.now = datetime.fromtimestamp(1794841577, UTC) - timedelta(minutes=5)
    await source.account_state()
    assert len(site.calls("POST", API + "/passendlezen/login")) == 2


@pytest.mark.parametrize("rejection", ["not_logged_in", "session_expired", "access_denied"])
async def test_rejected_session_triggers_exactly_one_relogin_for_reads(rejection: str) -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", body(rejection), body("account_state"))
    source = make_source(site)
    state = await source.account_state()
    assert state.shelf == (("a900003s", "a900003"),)
    assert len(site.calls("POST", API + "/passendlezen/login")) == 2


async def test_persistent_rejection_surfaces_without_looping() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", body("not_logged_in"))
    with pytest.raises(AuthenticationError):
        await make_source(site).account_state()
    assert len(site.calls("GET", API + "/user/books/loansandreservations")) == 2


async def test_rejected_credentials_never_echo_secrets() -> None:
    site = Site()
    site.on("POST", API + "/passendlezen/login", body("login_failed"))
    source = make_source(site)
    with pytest.raises(AuthenticationError) as error:
        await source.authenticate()
    assert EMAIL not in str(error.value.envelope()) and PASSWORD not in repr(source)


async def test_transport_failures_become_network_errors_without_urls() -> None:
    site = Site()
    site.on("POST", API + "/passendlezen/login", httpx.ConnectError("boom https://resources.dedicon.nl/secret"))
    with pytest.raises(NetworkError) as error:
        await make_source(site).authenticate()
    assert "dedicon" not in str(error.value) and error.value.__cause__ is None


async def test_chunked_source_response_is_stopped_at_byte_limit_and_closed() -> None:
    class Oversized(httpx.AsyncByteStream):
        yielded = 0
        closed = False

        async def __aiter__(self):
            for _ in range(160):
                self.yielded += 1
                yield b"x" * (64 * 1024)

        async def aclose(self) -> None:
            self.closed = True

    stream = Oversized()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=stream)))
    async with PassendLezenSource(Secret(EMAIL), Secret(PASSWORD), http=client) as source:
        with pytest.raises(SourceError) as error:
            await source.book_detail("2.10001")
    assert error.value.reason == "response_too_large"
    assert stream.yielded <= 129 and stream.closed


async def test_trickling_response_cannot_extend_absolute_request_deadline() -> None:
    class Trickle(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            for _ in range(100):
                await asyncio.sleep(0.01)
                yield b"x"

        async def aclose(self) -> None:
            self.closed = True

    stream = Trickle()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=stream)))
    async with PassendLezenSource(Secret(EMAIL), Secret(PASSWORD), http=client, request_timeout=0.03) as source:
        with pytest.raises(NetworkError) as error:
            await source.book_detail("2.10001")
    assert error.value.reason == "timeout" and stream.closed


# --- catalogue -----------------------------------------------------------------------


async def test_search_sends_facets_order_and_page_and_reports_exhaustion() -> None:
    site = Site()
    site.on("GET", API + "/collection/overview/new", body("search_page_1"))
    site.on("GET", API + "/collection/facetedoptions/count", body("facets"))
    source = make_source(site)
    page = await source.search_books(
        "synthetisch", facets={"genres__book": ["Psychologische roman"]}, order=SortOrder.YEAR_DESC, page=3
    )
    (search,) = site.calls("GET", API + "/collection/overview/new")
    assert search.url.params["page@pagination"] == "3" and search.url.params["sort__year"] == "desc"
    assert search.url.params["genres@book"] == '["Psychologische roman"]'
    (count,) = site.calls("GET", API + "/collection/facetedoptions/count")
    assert "page@pagination" not in count.url.params
    assert (page.total, page.exhausted, len(page.items)) == (62, True, 2)
    first = await source.search_books("synthetisch")
    assert not first.exhausted
    assert not site.calls("POST", API + "/passendlezen/login")


async def test_book_detail_reads_public_page_then_variants() -> None:
    site = Site()
    site.on("GET", "/zoeken/boeken/2.10001", (FIXTURES / "book_detail.html").read_text())
    site.on("GET", API + "/collection/book/variants", body("variants_book"))
    detail = await make_source(site).book_detail("2.10001")
    (variants,) = site.calls("GET", API + "/collection/book/variants")
    assert dict(variants.url.params) == {"id__book": "3000001", "recordid__book": "2.10001"}
    assert detail.title == "Het synthetische boek" and detail.variants[0].item_id == "a900001s"


async def test_book_detail_for_a_different_record_is_drift() -> None:
    site = Site()
    site.on("GET", "/zoeken/boeken/2.99999", (FIXTURES / "book_detail.html").read_text())
    with pytest.raises(SourceError):
        await make_source(site).book_detail("2.99999")


# --- collections ---------------------------------------------------------------------


async def test_lists_parse_loans_history_wishes_and_reservations() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loans", lambda r: httpx.Response(200, json=body("loan_history" if r.url.params["listtype"] == "LoanHistory" else "loans_shelf")))
    site.on("GET", API + "/user/books/wishes", body("empty_list"))
    site.on("GET", API + "/user/books/reservations", body("empty_list"))
    source = make_source(site)
    assert (await source.list_loans())[0].item_id == "a900003s"
    assert (await source.list_loan_history())[0].website_id == "a900004"
    assert await source.list_wishes() == () and await source.list_reservations() == ()


async def test_subscriptions_are_cross_checked_against_the_account_state() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account(subscriptions=[("KT627", "dx"), ("KT057streaming", "as")]))
    site.on("GET", API + "/user/subscriptions/editions", body("subscriptions_editions"))
    subscriptions = await make_source(site).list_subscriptions()
    assert [s.service_id for s in subscriptions] == ["KT627", "KT057"]


async def test_anonymous_looking_empty_subscription_index_is_not_trusted() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account(subscriptions=[("KT627", "dx")]))
    site.on("GET", API + "/user/subscriptions/editions", body("empty_list"))
    with pytest.raises(SourceError) as error:
        await make_source(site).list_subscriptions()
    assert error.value.reason == "subscription_index_incomplete"


# --- reconciled mutations ----------------------------------------------------------------


async def test_borrow_is_committed_only_when_the_reread_shows_the_loan() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account(), account(shelf=[("a900001s", "a900001")]))
    site.on("POST", API + "/checkout/customer/new", body("checkout_accepted"))
    result = await make_source(site).borrow(VARIANT)
    assert (result.outcome, result.present_before, result.present_after) == ("committed", False, True)
    (write,) = site.calls("POST", API + "/checkout/customer/new")
    assert dict(write.url.params) == {"ItemId": "a900001s", "ProdCat": "as"}


async def test_borrow_of_existing_loan_writes_nothing() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account(shelf=[("a900001s", "a900001")]))
    result = await make_source(site).borrow(VARIANT)
    assert (result.outcome, result.detail) == ("not_committed", "already_in_desired_state")
    assert not site.calls("POST", API + "/checkout/customer/new")


async def test_accepted_borrow_that_does_not_appear_is_unknown() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account())
    site.on("POST", API + "/checkout/customer/new", body("checkout_accepted"))
    assert (await make_source(site).borrow(VARIANT)).outcome == "unknown"


@pytest.mark.parametrize(("after", "outcome"), [((), "unknown"), ((("a900001s", "a900001"),), "committed")])
async def test_interrupted_borrow_is_reconciled_and_never_repeated(after: tuple[tuple[str, str], ...], outcome: str) -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account(), account(shelf=after))
    site.on("POST", API + "/checkout/customer/new", httpx.ReadTimeout("lost"))
    result = await make_source(site).borrow(VARIANT)
    assert result.outcome == outcome
    assert len(site.calls("POST", API + "/checkout/customer/new")) == 1


async def test_server_error_during_borrow_is_unknown_even_with_an_application_error_body() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account())
    site.on("POST", API + "/checkout/customer/new", body("parameter_missing"), status=500)
    result = await make_source(site).borrow(VARIANT)
    assert result.outcome == "unknown"
    assert len(site.calls("POST", API + "/checkout/customer/new")) == 1


async def test_oversized_write_response_preserves_uncertainty_without_retry() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account())
    site.on("POST", API + "/checkout/customer/new", lambda _r: httpx.Response(200, content=b"x" * (8 * 1024 * 1024 + 1)))
    result = await make_source(site).borrow(VARIANT)
    assert result.outcome == "unknown"
    assert len(site.calls("POST", API + "/checkout/customer/new")) == 1


async def test_rejected_return_is_not_committed() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account(shelf=[("a900001s", "a900001")]))
    site.on("PUT", API + "/checkout/customer/return", body("checkin_not_possible"), status=403)
    result = await make_source(site).return_loan(LOAN)
    assert (result.outcome, result.present_after) == ("not_committed", True)
    assert "runtime.checkout.checkin.notpossible" in result.detail
    (write,) = site.calls("PUT", API + "/checkout/customer/return")
    assert dict(write.url.params) == {"LoisId": "a900001s", "ProdCat": "as", "LoanType": "Shelf", "BookType": ""}


async def test_failed_reconciliation_reports_unknown() -> None:
    site = logged_in_site()
    site.on(
        "GET",
        API + "/user/books/loansandreservations",
        account(shelf=[("a900001s", "a900001")]),
        httpx.ConnectError("down"),
    )
    site.on("PUT", API + "/checkout/customer/return", body("plain_success"))
    result = await make_source(site).return_loan(LOAN)
    assert (result.outcome, result.present_after) == ("unknown", None)


async def test_renew_is_an_honest_unsupported_capability_without_requests() -> None:
    site = Site()
    result = await make_source(site).renew(LOAN)
    assert (result.outcome, result.detail) == ("not_committed", "unsupported_capability")
    assert site.requests == []


async def test_wish_uses_website_body_and_reconciles_against_wish_list() -> None:
    site = logged_in_site()
    listed = body("loans_shelf")
    listed["data"][0]["loisid__book"] = "a900001s"
    site.on("GET", API + "/user/books/wishes", body("empty_list"), listed)
    site.on("PUT", API + "/book/reserve/wish", body("plain_success"))
    result = await make_source(site).add_wish(VARIANT)
    assert result.outcome == "committed"
    (write,) = site.calls("PUT", API + "/book/reserve/wish")
    assert json.loads(write.content) == {"ItemId": "a900001s", "Medium": "st"}


async def test_physical_wish_cannot_satisfy_digital_variant_reconciliation() -> None:
    site = logged_in_site()
    physical = body("loans_shelf")
    physical["data"][0].update({"loisid__book": "a900001", "loisidwebsite__book": "a900001", "categorycode__product": "dc"})
    site.on("GET", API + "/user/books/wishes", physical)
    site.on("PUT", API + "/book/reserve/wish", body("plain_success"))
    result = await make_source(site).add_wish(VARIANT)
    assert result.present_before is False and result.present_after is False
    assert result.outcome == "unknown"
    assert len(site.calls("PUT", API + "/book/reserve/wish")) == 1


async def test_subscribe_and_unsubscribe_use_service_codes_and_account_state() -> None:
    site = logged_in_site()
    site.on("GET", API + "/user/books/loansandreservations", account(), account(subscriptions=[("KT616", "dx")]))
    site.on("PUT", API + "/website/subscription/subscribe", body("plain_success"))
    source = make_source(site)
    assert (await source.subscribe("trouw")).outcome == "committed"
    (write,) = site.calls("PUT", API + "/website/subscription/subscribe")
    assert json.loads(write.content) == {"code__service": "KT616", "category__product": "dx"}
    site.on("GET", API + "/user/books/loansandreservations", account(subscriptions=[("KT616", "dx")]), account())
    site.on("PUT", API + "/website/subscription/cancel", body("plain_success"))
    assert (await source.unsubscribe("trouw")).outcome == "committed"


async def test_physical_variants_cannot_be_borrowed() -> None:
    cd = BookVariant("a900001", "a900001", "Daisy-cd", "dc", True, False, False, False, False, True, False, "", "", "", None, "", "")
    with pytest.raises(ValueError):
        await make_source(Site()).borrow(cd)


# --- newspapers -------------------------------------------------------------------------


async def test_discovery_reads_the_publication_index_with_service_code() -> None:
    site = logged_in_site()
    site.on("GET", API + "/borrower/periodical/allowed/editions", body("allowed_editions_nrc"))
    source = make_source(site)
    latest = await source.discover_newspaper_editions("NRC")
    assert latest.status == "found" and latest.edition is not None and latest.edition.item_id == "t627030226"
    (call, *_) = site.calls("GET", API + "/borrower/periodical/allowed/editions")
    assert dict(call.url.params) == {"format": "Daisy 2.02", "perCode": "KT627"}
    absent = await source.discover_newspaper_editions("nrc", mode="exact", on=date(2026, 2, 1))
    assert absent.status == "absent" and absent.as_of == NOW


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("down"), "server error"],
)
async def test_failed_discovery_raises_instead_of_reporting_absence(failure: Exception | str) -> None:
    site = logged_in_site()
    site.on("GET", API + "/borrower/periodical/allowed/editions", failure, status=502)
    with pytest.raises((NetworkError, SourceError)):
        await make_source(site).discover_newspaper_editions("trouw", mode="exact", on=date(2026, 2, 3))


async def test_empty_index_is_unknown_availability() -> None:
    site = logged_in_site()
    site.on("GET", API + "/borrower/periodical/allowed/editions", body("empty_list"))
    result = await make_source(site).discover_newspaper_editions("trouw")
    assert (result.status, result.reason) == ("unknown", "empty_index")


def ekt_site() -> Site:
    site = logged_in_site()
    site.on("GET", API + "/user/books/ekt/playlink", body("ekt_playlink"))
    for name in ("ncc.html", "d1e20.smil", "d1e52.smil", "bpl_colofon.smil"):
        site.on("GET", EKT_BASE + name, (FIXTURES / "ekt" / name).read_text())
    return site


EDITION = EditionRef("nrc", EditionFormat.EKT, "t627030226", "NRC, dinsdag 3 februari 2026", date(2026, 2, 3))


async def test_edition_contents_fetch_manifest_without_middleware_token() -> None:
    site = ekt_site()
    contents = await make_source(site).edition_contents(EDITION)
    assert [g.label for g in contents.groups] == ["Binnenland 002", "Opinie 017", "Colofon elektronische versie"]
    resources = [r for r in site.requests if r.url.host == "resources.dedicon.nl"]
    assert len(resources) == 4 and all("webanizr-auth-website" not in r.headers for r in resources)
    assert "dedicon" not in repr(contents)


@dataclass
class FakeReader:
    payload: dict[str, Any]
    calls: list[tuple[Secret, int, list[GroupRequest]]] = field(default_factory=list)
    drop: bool = False

    async def render(self, reader_url: Secret, toc_size: int, groups: Sequence[GroupRequest]) -> list[Mapping[str, Any]]:
        self.calls.append((reader_url, toc_size, list(groups)))
        results: list[Mapping[str, Any]] = []
        for group in groups:
            articles = [a for a in self.payload[str(group.index)]["articles"] if a["anchor"] in group.selected]
            results.append({"articles": articles[:-1] if self.drop else articles})
        return results


def rendered() -> dict[str, Any]:
    return json.loads((FIXTURES / "ekt" / "rendered_groups.json").read_text())


async def test_article_text_renders_only_requested_groups_through_the_reader() -> None:
    reader = FakeReader(rendered())
    source = make_source(ekt_site(), reader=reader)
    contents = await source.edition_contents(EDITION)
    texts = await source.article_text(contents, ["d1e55", "d1e46"])
    assert [t.anchor for t in texts] == ["d1e55", "d1e46"]
    ((url, toc_size, groups),) = reader.calls
    assert isinstance(url, Secret) and toc_size == 3
    assert groups == [
        GroupRequest(0, "Binnenland 002", contents.groups[0].articles, ("d1e46",)),
        GroupRequest(1, "Opinie 017", contents.groups[1].articles, ("d1e55",)),
    ]
    everything = await source.article_text(contents)
    assert [t.anchor for t in everything] == ["d1e23", "d1e46", "d1e55"]


async def test_reader_receives_full_identity_for_repeated_fragment_articles() -> None:
    from dataclasses import replace

    from providers.passend_lezen.module.source_models import ArticleRef

    payload = rendered()
    first, second = payload["0"]["articles"]
    first.update(anchor="first", content_file="one-content.html", fragment="shared")
    second.update(anchor="second", content_file="two-content.html", fragment="shared")
    reader = FakeReader(payload)
    source = make_source(ekt_site(), reader=reader)
    contents = await source.edition_contents(EDITION)
    refs = (
        ArticleRef("first", "First", "one-content.html", "shared"),
        ArticleRef("second", "Second", "two-content.html", "shared"),
    )
    group = replace(contents.groups[0], articles=refs)
    contents = replace(contents, groups=(group,))
    texts = await source.article_text(contents)
    assert [text.anchor for text in texts] == ["first", "second"]
    assert reader.calls[0][2][0].articles == refs


async def test_article_text_fails_when_the_reader_skips_an_article() -> None:
    source = make_source(ekt_site(), reader=FakeReader(rendered(), drop=True))
    contents = await source.edition_contents(EDITION)
    with pytest.raises(SourceError) as error:
        await source.article_text(contents)
    assert error.value.reason == "incomplete_text"


async def test_article_text_rejects_anchors_outside_the_contents() -> None:
    source = make_source(ekt_site(), reader=FakeReader(rendered()))
    contents = await source.edition_contents(EDITION)
    with pytest.raises(ValueError):
        await source.article_text(contents, ["d1e999"])


async def test_no_secret_reaches_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    source = make_source(ekt_site(), reader=FakeReader(rendered()))
    contents = await source.edition_contents(EDITION)
    await source.article_text(contents)
    text = caplog.text
    assert "SYNTHETIC-TOKEN" not in text and "0000dead" not in text and EMAIL not in text


# --- personal DAISY download ---------------------------------------------------------


def tiny_daisy() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("ncc.html"), '<html><head><meta name="dc:title" content="Boek"/></head><body><h1 id="h"><a href="a.smil#p">1</a></h1></body></html>')
        archive.writestr(zipfile.ZipInfo("a.smil"), '<smil><body><par id="p"><text src="ncc.html#h"/><audio src="a.mp3"/></par></body></smil>')
        archive.writestr(zipfile.ZipInfo("a.mp3"), tiny_mp3())
    return buffer.getvalue()


def test_download_fixture_uses_fixed_zip_timestamps() -> None:
    with zipfile.ZipFile(io.BytesIO(tiny_daisy())) as archive:
        assert {info.date_time for info in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}


def download_site(*statuses: str, create_status: int = 200, archive: bytes | None = None) -> Site:
    site = logged_in_site()
    site.on("GET", API + "/user/books/downloadlink", body("downloadlink"))
    site.on("GET", "/dnl/index.php", (FIXTURES / "dnl_index.html").read_text())
    site.on("GET", "/dnl/createZip.php", lambda _r: httpx.Response(create_status, text=""))
    site.on("GET", "/dnl/status.php", *(lambda _r, s=s: httpx.Response(200, text=s) for s in statuses))
    site.on("POST", "/dnl/download.php", lambda _r: httpx.Response(200, content=archive if archive is not None else tiny_daisy()))
    return site


def private(tmp_path: Path) -> Path:
    directory = tmp_path / "books"
    directory.mkdir(mode=0o700)
    return directory


async def test_download_extracts_original_audio_and_discards_zip_before_playback(tmp_path: Path) -> None:
    import hashlib

    site = download_site('{"status":0,"errorCode":0}', '{"status":50,"errorCode":0}', '{"status":100,"errorCode":0}')
    directory = private(tmp_path)
    artifact = await make_source(site).download_daisy(LOAN, directory, conditions_accepted=True)
    assert set(artifact.files) == {p.name for p in directory.iterdir()}
    assert "daisy-playback.json" in artifact.files and not list(directory.glob("*.zip"))
    assert (directory / "audio-000001.mp3").read_bytes() == tiny_mp3()
    assert artifact.source_version == hashlib.sha256(tiny_daisy()).hexdigest()
    assert artifact.validation is not None
    await artifact.validation.check_first(directory, 0)
    await artifact.validation.finish(directory, lambda done, total: None)
    (link,) = site.calls("GET", API + "/user/books/downloadlink")
    assert dict(link.url.params) == {"loisid__book": "a900001", "category__product": "as", "lecturekind__product": "AL"}
    (download,) = site.calls("POST", "/dnl/download.php")
    assert download.url.params["id"] == "0123456789abcdef0123456789abcdef"
    assert "dedicon" not in repr(artifact) and "0123456789abcdef" not in repr(artifact)


async def test_download_does_not_guess_a_missing_website_id(tmp_path: Path) -> None:
    from dataclasses import replace

    site = Site()
    with pytest.raises(SourceError) as error:
        await make_source(site).download_daisy(replace(LOAN, website_id=""), private(tmp_path), conditions_accepted=True)
    assert error.value.reason == "source_drift"
    assert not site.requests


@pytest.mark.parametrize(
    ("code", "payload"),
    [
        (500, {"status": 100, "errorCode": 0}),
        (200, {"status": 100, "errorCode": 0, "bookId": "a900002"}),
        (200, {"status": 101, "errorCode": 0}),
    ],
)
async def test_unverified_preparation_cannot_authorize_delivery(tmp_path: Path, code: int, payload: dict) -> None:
    site = download_site()
    site.on("GET", "/dnl/status.php", payload, status=code)
    with pytest.raises(SourceError):
        await make_source(site).download_daisy(LOAN, private(tmp_path), conditions_accepted=True)
    assert not site.calls("POST", "/dnl/download.php")


async def test_download_requires_accepted_conditions_before_any_request(tmp_path: Path) -> None:
    site = Site()
    with pytest.raises(AccessError):
        await make_source(site).download_daisy(LOAN, private(tmp_path), conditions_accepted=False)
    assert site.requests == []


async def test_stalled_preparation_after_failed_start_is_a_source_failure(tmp_path: Path) -> None:
    site = download_site('{"status":0,"errorCode":0}', create_status=500)
    with pytest.raises(SourceError) as error:
        await make_source(site).download_daisy(LOAN, private(tmp_path), conditions_accepted=True, start_grace=30)
    assert error.value.reason == "preparation_failed"
    assert not site.calls("POST", "/dnl/download.php")


async def test_limit_message_from_the_wizard_is_a_quota_error(tmp_path: Path) -> None:
    site = download_site('{"status":0,"errorCode":3,"errorMessage":"Maximaal 60 titels per maand"}')
    with pytest.raises(QuotaError):
        await make_source(site).download_daisy(LOAN, private(tmp_path), conditions_accepted=True)


async def test_non_zip_delivery_leaves_no_file(tmp_path: Path) -> None:
    directory = private(tmp_path)
    site = download_site('{"status":100,"errorCode":0}', archive=b"<html>verlopen</html>")
    with pytest.raises(SourceError) as error:
        await make_source(site).download_daisy(LOAN, directory, conditions_accepted=True)
    assert error.value.reason == "not_a_zip" and list(directory.iterdir()) == []


async def test_corrupt_delivery_is_not_published(tmp_path: Path) -> None:
    directory = private(tmp_path)
    damaged = bytearray(tiny_daisy())
    damaged[60] ^= 0xFF
    from providers.passend_lezen.module.contracts import PLError

    site = download_site('{"status":100,"errorCode":0}', archive=bytes(damaged))
    with pytest.raises(PLError) as error:
        await make_source(site).download_daisy(LOAN, directory, conditions_accepted=True)
    assert error.value.reason == "invalid_artifact"
    assert list(directory.iterdir()) == []
