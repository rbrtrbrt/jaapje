"""Pure parsing of recorded, sanitized Passend Lezen/Dedicon responses (no network)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from providers.passend_lezen.module import source_parsing as parsing
from providers.passend_lezen.module.source_models import (
    AccessError,
    AuthenticationError,
    EditionFormat,
    EditionRef,
    Secret,
    SourceError,
)
from providers.passend_lezen.module.source_parsing import PUBLICATIONS

FIXTURES = Path(__file__).parent / "fixtures"
MIDDLEWARE: dict[str, Any] = json.loads((FIXTURES / "middleware.json").read_text())
AS_OF = datetime(2026, 2, 3, 12, 0, tzinfo=UTC)


def payload(name: str) -> Any:
    return copy.deepcopy(MIDDLEWARE[name])


def ekt(name: str) -> str:
    return (FIXTURES / "ekt" / name).read_text()


def nrc_editions() -> tuple[EditionRef, ...]:
    return parsing.parse_editions(parsing.envelope(payload("allowed_editions_nrc")), PUBLICATIONS["nrc"])


def nrc_contents():
    ncc = parsing.parse_ncc(ekt("ncc.html"))
    smils = {name: parsing.parse_smil(ekt(name)) for name in ncc.smil_files}
    return parsing.build_contents(nrc_editions()[0], ncc, smils)


def test_envelope_returns_data_only_for_application_success() -> None:
    assert parsing.envelope(payload("plain_success")) == {}
    with pytest.raises(SourceError) as error:
        parsing.envelope(payload("parameter_missing"))
    assert error.value.reason == "query_parameter_required"


def test_envelope_maps_expired_and_anonymous_sessions_to_authentication_errors() -> None:
    for name in ("session_expired", "not_logged_in"):
        with pytest.raises(AuthenticationError):
            parsing.envelope(payload(name))


def test_envelope_maps_task_denial_to_access_error() -> None:
    with pytest.raises(AccessError) as error:
        parsing.envelope(payload("access_denied"))
    assert error.value.reason == "access_denied"



def test_quota_error_never_exposes_private_upstream_code() -> None:
    from providers.passend_lezen.module.source_models import QuotaError

    private = "https://resources.dedicon.nl/private-capability?token=SECRET"
    with pytest.raises(QuotaError) as error:
        parsing.envelope({"status": "error", "errors": [{"code": private, "message": "quota limit"}]})
    assert error.value.reason == "usage_limit"
    assert private not in str(error.value.envelope())

def test_envelope_rejects_unknown_structures_as_source_drift() -> None:
    for value in ([], {"status": "success"}, {"status": "weird", "errors": []}, "text"):
        with pytest.raises(SourceError):
            parsing.envelope(value)


def test_login_success_yields_redacted_token_and_expiry() -> None:
    grant = parsing.parse_login(parsing.envelope(payload("login_success")))
    assert isinstance(grant.token, Secret)
    assert "SYNTHETIC" not in repr(grant) and "SYNTHETIC" not in str(grant.token)
    assert grant.token.reveal().startswith('{"body"')
    assert grant.expires_at == datetime.fromtimestamp(1794841577, UTC)


@pytest.mark.parametrize(("name", "reason"), [("login_failed", "credentials_rejected"), ("login_two_factor", "two_factor_required")])
def test_login_refusals_are_authentication_errors_without_source_message(name: str, reason: str) -> None:
    with pytest.raises(AuthenticationError) as error:
        parsing.parse_login(parsing.envelope(payload(name)))
    assert error.value.reason == reason
    assert "synthetisch" not in str(error.value)


def test_search_items_keep_same_title_records_distinct() -> None:
    items = parsing.parse_search_items(parsing.envelope(payload("search_page_1")))
    assert [item.record_id for item in items] == ["2.10001", "2.10002"]
    assert items[0].title == items[1].title
    assert items[0].item_ids == ("a900001", "a900001s", "b900001")
    assert items[0].genres == ("Psychologische roman",)
    assert items[1].archived and items[1].in_production


def test_facets_parse_options_and_total_without_counting_total_as_a_facet() -> None:
    facets, total = parsing.parse_facets(parsing.envelope(payload("facets")))
    assert total == 62
    fields = {facet.field: facet for facet in facets}
    assert "total__available" not in fields
    assert [(o.value, o.count) for o in fields["types__voice"].options] == [("v", 30), ("m", 25)]


def test_search_parameters_encode_facets_as_or_lists_per_field_and_orders() -> None:
    params = parsing.search_parameters(
        "de prins",
        {"genres__book": ["Psychologische roman"], "types__voice": ["v", "m"]},
        parsing.SortOrder.TITLE_DESC,
        3,
    )
    assert params == {
        "query@search": "de prins",
        "genres@book": '["Psychologische roman"]',
        "types@voice": '["v","m"]',
        "sort__booktitle": "desc",
        "page@pagination": "3",
    }
    assert "sort__relevance" in parsing.search_parameters("x", {}, parsing.SortOrder.RELEVANCE, 1)


def test_search_parameters_reject_unknown_facets_and_bad_pages() -> None:
    with pytest.raises(ValueError, match="unsupported facet"):
        parsing.search_parameters("x", {"mood__book": ["blij"]}, parsing.SortOrder.RELEVANCE, 1)
    with pytest.raises(ValueError):
        parsing.search_parameters("x", {"genres__book": []}, parsing.SortOrder.RELEVANCE, 1)
    with pytest.raises(ValueError):
        parsing.search_parameters("x", {}, parsing.SortOrder.RELEVANCE, 0)


def test_variants_distinguish_digital_streaming_from_physical_cd() -> None:
    streaming, cd = parsing.parse_variants(parsing.envelope(payload("variants_book")))
    assert (streaming.item_id, streaming.category_code, streaming.downloadable) == ("a900001s", "as", True)
    assert streaming.duration_seconds == 99 * 60
    assert (cd.category_code, cd.downloadable, cd.returnable) == ("dc", False, False)


def test_book_page_yields_metadata_and_the_variants_query() -> None:
    page = parsing.parse_book_page((FIXTURES / "book_detail.html").read_text())
    assert (page.title, page.author) == ("Het synthetische boek", "Auteur Een")
    assert page.description == "Een verzonnen beschrijving van het boek."
    assert ("ISBN", "9780000000002") in page.properties
    assert all(label != "Genre" for label, _ in page.properties)
    assert page.variants_query == {"id__book": "3000001", "recordid__book": "2.10001"}


def test_book_page_without_variants_context_is_source_drift() -> None:
    with pytest.raises(SourceError):
        parsing.parse_book_page("<html><body><h1>x</h1></body></html>")


def test_loans_parse_dates_and_capabilities() -> None:
    (loan,) = parsing.parse_loans(parsing.envelope(payload("loans_shelf")))
    assert (loan.item_id, loan.website_id, loan.category_code) == ("a900003s", "a900003", "as")
    assert (loan.loaned_on, loan.due_on) == (date(2026, 10, 20), date(2026, 12, 19))
    assert loan.downloadable and loan.returnable
    (history,) = parsing.parse_loans(parsing.envelope(payload("loan_history")))
    assert history.due_on is None


def test_listed_titles_accept_the_unverified_wish_shape_tolerantly() -> None:
    (item,) = parsing.parse_listed_titles(parsing.envelope(payload("loans_shelf")))
    assert (item.item_id, item.website_id) == ("a900003s", "a900003")
    assert parsing.parse_listed_titles(parsing.envelope(payload("empty_list"))) == ()


def test_account_state_normalizes_membership_keys() -> None:
    state = parsing.parse_account_state(parsing.envelope(payload("account_state")))
    assert state.shelf == (("a900003s", "a900003"),)
    assert ("KT627", "dx") in state.subscriptions and ("KT057STREAMING", "as") in state.subscriptions


def test_subscriptions_map_formats_and_parse_listed_editions() -> None:
    nrc, trouw = parsing.parse_subscriptions(parsing.envelope(payload("subscriptions_editions")))
    assert (nrc.service_id, nrc.format, nrc.category_code) == ("KT627", EditionFormat.EKT, "dx")
    assert nrc.editions[0].edition_date == date(2026, 2, 3)
    assert trouw.format is EditionFormat.SPOKEN and trouw.editions[0].edition_date is None


def test_subscription_and_direct_discovery_share_publication_and_text_version() -> None:
    subscription = parsing.parse_subscriptions(parsing.envelope(payload("subscriptions_editions")))[0]
    direct = nrc_editions()[0]
    assert subscription.editions[0] == direct
    ncc = parsing.parse_ncc(ekt("ncc.html"))
    smils = {name: parsing.parse_smil(ekt(name)) for name in ncc.smil_files}
    subscribed_contents = parsing.build_contents(subscription.editions[0], ncc, smils)
    direct_contents = parsing.build_contents(direct, ncc, smils)
    article = rendered()["0"]["articles"][0]
    subscribed_text = parsing.article_from_render(subscribed_contents, subscribed_contents.groups[0], article)
    direct_text = parsing.article_from_render(direct_contents, direct_contents.groups[0], article)
    assert subscribed_text.version_id == direct_text.version_id


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("NRC, dinsdag 3 februari 2026", date(2026, 2, 3)),
        ("Trouw, zaterdag 14 november 2026", date(2026, 11, 14)),
        ("Trouw, nummer 46, 2026", None),
        ("NRC, maandag 31 februari 2026", None),
    ],
)
def test_edition_labels_parse_only_real_dutch_dates(label: str, expected: date | None) -> None:
    assert parsing.edition_date(label) == expected


def test_latest_discovery_picks_newest_listed_edition() -> None:
    result = parsing.select_edition(nrc_editions(), PUBLICATIONS["nrc"], "latest", None, AS_OF)
    assert result.status == "found" and result.edition is not None
    assert result.edition.item_id == "t627030226"


def test_exact_discovery_distinguishes_found_absent_and_unknown() -> None:
    listed = nrc_editions()
    nrc = PUBLICATIONS["nrc"]
    assert parsing.select_edition(listed, nrc, "exact", date(2026, 1, 31), AS_OF).status == "found"
    sunday = parsing.select_edition(listed, nrc, "exact", date(2026, 2, 1), AS_OF)
    assert (sunday.status, sunday.reason, sunday.edition) == ("absent", "not_listed_within_index_window", None)
    newer = parsing.select_edition(listed, nrc, "exact", date(2026, 2, 4), AS_OF)
    assert (newer.status, newer.reason) == ("absent", "newer_than_latest_listed")
    older = parsing.select_edition(listed, nrc, "exact", date(2025, 12, 1), AS_OF)
    assert (older.status, older.reason) == ("unknown", "older_than_index_window")


def test_empty_or_unparseable_index_is_unknown_not_absent() -> None:
    nrc = PUBLICATIONS["nrc"]
    empty = parsing.select_edition((), nrc, "latest", None, AS_OF)
    assert (empty.status, empty.reason) == ("unknown", "empty_index")
    odd = parsing.parse_editions(parsing.envelope(payload("allowed_editions_unparseable")), nrc)
    result = parsing.select_edition(odd, nrc, "exact", date(2026, 2, 2), AS_OF)
    assert (result.status, result.reason) == ("unknown", "unparseable_index_entries")


def test_capability_keeps_reader_and_manifest_urls_secret_and_on_dedicon_hosts() -> None:
    capability = parsing.parse_capability(parsing.envelope(payload("ekt_playlink")))
    assert "dedicon" not in repr(capability)
    assert capability.ncc_url.reveal().endswith("/ncc.html")
    with pytest.raises(SourceError):
        parsing.parse_capability(parsing.envelope(payload("ekt_playlink_foreign_host")))


@pytest.mark.parametrize("kind", ["reader", "download"])
def test_invalid_capability_port_is_a_sanitized_source_error(kind: str) -> None:
    if kind == "reader":
        parser = parsing.parse_capability
        value = {"url": "https://apps.dedicon.nl:PRIVATE-CAPABILITY/player/?url=https://resources.dedicon.nl/contentEKT/x/ncc.html"}
    else:
        parser = parsing.parse_download_link
        value = {"url": "https://resources.dedicon.nl:PRIVATE-CAPABILITY/dnl/index.php?token=0123456789abcdef0123456789abcdef"}
    with pytest.raises(SourceError) as error:
        parser(value)
    assert error.value.reason == "unsupported_capability"
    assert "PRIVATE-CAPABILITY" not in str(error.value)


def test_ncc_parse_reads_identity_and_headings() -> None:
    ncc = parsing.parse_ncc(ekt("ncc.html"))
    assert (ncc.identifier, ncc.declared_date, ncc.multimedia_type) == ("627030226", date(2026, 2, 3), "textOnly")
    assert ncc.smil_files == ("d1e20.smil", "d1e52.smil", "bpl_colofon.smil")
    assert [h.level for h in ncc.headings] == [1, 2, 2, 1, 2, 1, 2]


def test_contents_preserve_groups_page_labels_articles_and_colophon() -> None:
    contents = nrc_contents()
    first, opinion, colophon = contents.groups
    assert (first.section, first.page_label) == ("Binnenland", "002")
    assert [a.anchor for a in first.articles] == ["d1e23", "d1e46"]
    assert first.articles[1].content_file == "d1e20-content.html"
    assert (opinion.label, opinion.page_label) == ("Opinie 017", "017")
    assert colophon.colophon and [a.anchor for a in contents.articles] == ["d1e23", "d1e46", "d1e55"]


def test_contents_reject_manifest_of_another_issue() -> None:
    ncc = parsing.parse_ncc(ekt("ncc.html"))
    smils = {name: parsing.parse_smil(ekt(name)) for name in ncc.smil_files}
    wrong = EditionRef("nrc", EditionFormat.EKT, "t627020226", "NRC, maandag 2 februari 2026", date(2026, 2, 2))
    with pytest.raises(SourceError) as error:
        parsing.build_contents(wrong, ncc, smils)
    assert error.value.reason == "edition_identity_mismatch"


def test_contents_reject_headings_without_smil_text_reference() -> None:
    ncc = parsing.parse_ncc(ekt("ncc.html"))
    smils = {name: parsing.parse_smil(ekt(name)) for name in ncc.smil_files}
    smils["d1e52.smil"] = {}
    with pytest.raises(SourceError) as error:
        parsing.build_contents(nrc_editions()[0], ncc, smils)
    assert error.value.reason == "navigation_reference_missing"


def rendered() -> dict[str, Any]:
    return json.loads(ekt("rendered_groups.json"))


def test_rendered_article_becomes_ordered_typed_blocks_with_version_hash() -> None:
    contents = nrc_contents()
    group = contents.groups[0]
    article = parsing.article_from_render(contents, group, rendered()["0"]["articles"][1])
    kinds = [(block.kind, block.source_role) for block in article.blocks]
    assert kinds == [
        ("headline", "articleTitle"),
        ("dateline", "location"),
        ("lead", "lead"),
        ("byline", "author"),
        ("paragraph", "word"),
        ("heading", "bridgehead"),
        ("paragraph", "word"),
        ("caption", "media-caption"),
        ("credit", "media-producer"),
    ]
    assert article.blocks[2].text == "De dijk is verzonnen."
    assert article.blocks[0].block_id == "d1e46:b000"
    assert article.version_id.startswith("sha256:") and article.unknown_roles == ()
    assert (article.edition_item_id, article.group_label) == ("t627030226", "Binnenland 002")
    again = parsing.article_from_render(contents, group, rendered()["0"]["articles"][1])
    assert again.version_id == article.version_id


def test_articles_with_repeated_fragments_keep_distinct_file_and_anchor_identity() -> None:
    from dataclasses import replace

    from providers.passend_lezen.module.source_models import ArticleRef

    contents = nrc_contents()
    group = replace(contents.groups[0], articles=(
        ArticleRef("first", "First", "one-content.html", "shared"),
        ArticleRef("second", "Second", "two-content.html", "shared"),
    ))
    first = rendered()["0"]["articles"][0]
    first.update({"anchor": "first", "content_file": "one-content.html", "fragment": "shared"})
    second = copy.deepcopy(first)
    second.update({"anchor": "second", "content_file": "two-content.html"})
    texts = [parsing.article_from_render(contents, group, item) for item in (first, second)]
    assert [text.anchor for text in texts] == ["first", "second"]
    assert texts[0].version_id != texts[1].version_id


def test_changed_text_changes_version_and_unknown_roles_are_preserved_as_other() -> None:
    contents = nrc_contents()
    payload_ = rendered()["1"]["articles"][0]
    article = parsing.article_from_render(contents, contents.groups[1], payload_)
    assert article.blocks[0].kind == "subheadline"
    assert article.blocks[-1].kind == "other" and article.unknown_roles == ("pullquote",)
    payload_["blocks"][2]["text"] = "Andere mening."
    payload_["full_text"] = "Column Een verzonnen opinie Andere mening. Een citaat."
    changed = parsing.article_from_render(contents, contents.groups[1], payload_)
    assert changed.version_id != article.version_id


def test_rendered_article_with_text_outside_blocks_is_incomplete() -> None:
    contents = nrc_contents()
    payload_ = rendered()["0"]["articles"][0]
    payload_["full_text"] += " Verborgen extra tekst."
    with pytest.raises(SourceError) as error:
        parsing.article_from_render(contents, contents.groups[0], payload_)
    assert error.value.reason == "incomplete_text"


def test_rendered_article_for_wrong_fragment_or_without_container_fails() -> None:
    contents = nrc_contents()
    payload_ = rendered()["0"]["articles"][0]
    payload_["error"] = "no_article_container"
    with pytest.raises(SourceError):
        parsing.article_from_render(contents, contents.groups[0], payload_)
    other = rendered()["1"]["articles"][0]
    with pytest.raises(SourceError):
        parsing.article_from_render(contents, contents.groups[0], other)


def test_download_link_and_wizard_token_must_agree() -> None:
    link = parsing.parse_download_link(parsing.envelope(payload("downloadlink")))
    assert "0123" not in repr(link)
    page = (FIXTURES / "dnl_index.html").read_text()
    parsing.check_wizard_page(page, link)
    with pytest.raises(SourceError):
        parsing.check_wizard_page(page.replace("0123456789abcdef", "fedcba9876543210"), link)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"status":0,"bookId":"a1","errorCode":0,"errorMessage":""}', (0, 0, "")),
        ('{"status":100,"errorCode":0,"errorMessage":""}', (100, 0, "")),
        ('{"status":"not found"}', None),
        ('{"status":40,"errorCode":7,"errorMessage":"limiet"}', (40, 7, "limiet")),
    ],
)
def test_download_status_parsing(body: str, expected: tuple[int, int, str] | None) -> None:
    status = parsing.parse_download_status(json.loads(body))
    assert (None if status is None else (status.percent, status.error_code, status.message)) == expected
