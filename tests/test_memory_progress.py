import asyncio
import math
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from jaapje.memory import (
    ArticleProgress,
    BookProgressSnapshot,
    CurrentProgress,
    EditionProgressSnapshot,
    MemoryStore,
    MemoryWorker,
    ProgressAnchor,
)
from jaapje.tools import create_registry, declarations

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)
TODAY = date(2026, 10, 19)
HEMEL = "books/De ontdekking van de hemel_Harry Mulisch.md"


def tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name != ".lock"
    }


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "memory"


@pytest.fixture
def store(root: Path) -> MemoryStore:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    return store


def book(revision: int = 1, **changes: object) -> BookProgressSnapshot:
    snapshot = BookProgressSnapshot(
        provider="passend_lezen",
        revision=revision,
        book_id="b-100",
        edition_id="e-1",
        artifact_id="a-1",
        source_version="v1",
        title="De ontdekking van de hemel",
        author="Harry Mulisch",
        state="in_progress",
        anchor=ProgressAnchor(position_seconds=125.5, node_id="n3", node_label="Hoofdstuk 3"),
        listened_at=NOW,
    )
    return replace(snapshot, **changes)  # type: ignore[arg-type]


def article(article_id: str = "f1", state: str = "finished") -> ArticleProgress:
    return ArticleProgress(
        article_id=article_id,
        source_version="s1",
        artifact_id=f"audio-{article_id}",
        title=f"Artikel {article_id}",
        state=state,  # type: ignore[arg-type]
    )


def edition(revision: int = 1, **changes: object) -> EditionProgressSnapshot:
    snapshot = EditionProgressSnapshot(
        provider="passend_lezen",
        revision=revision,
        publication="Trouw",
        format="ekt",
        edition_id="trouw-2026-10-19",
        edition_date=TODAY,
        source_version="s1",
        articles=(article(),),
        listened_at=NOW,
    )
    return replace(snapshot, **changes)  # type: ignore[arg-type]


def test_no_model_facing_progress_writer_is_registered_or_declared() -> None:
    names = {
        declaration.name
        for tool in declarations()
        for declaration in tool.function_declarations or []
    }
    registry = create_registry(MemoryWorker(MemoryStore(Path("/nonexistent/memory"))))

    for name in ("updateBookProgress", "setNewspaperProgress", "get_weather", "get_news"):
        assert name not in names
        assert registry.get(name) is None


def test_base_tools_expose_only_time_and_the_closed_memory_surface() -> None:
    names = {
        declaration.name
        for tool in declarations()
        for declaration in tool.function_declarations or []
    }
    expected = {
        "get_time", "setPreference", "setPersonality", "readMemory",
        "setPersonFact", "addNote", "removeNote",
    }
    assert names == expected
    registry = create_registry(MemoryWorker(MemoryStore(Path("/nonexistent/memory"))))
    assert all(registry.get(name) is not None for name in expected)
    assert registry.get("nrc_browse") is None


def test_book_snapshot_creates_one_record_holding_exact_provider_identity(
    store: MemoryStore, root: Path
) -> None:
    result = store.apply_progress_snapshot(book(), NOW)

    assert (result.status, result.record) == ("applied", HEMEL)
    text = (root / HEMEL).read_text()
    for line in (
        "- book_id: b-100",
        "- edition_id: e-1",
        "- artifact_id: a-1",
        "- source_version: v1",
        "- revision: 1",
        "- node_label: Hoofdstuk 3",
        "- position_seconds: 125.5",
    ):
        assert line in text
    assert store.session_context(NOW).conflicts == frozenset()


def test_same_title_and_author_in_another_edition_stays_a_separate_record(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(), NOW)
    other = store.apply_progress_snapshot(book(2, edition_id="e-2", artifact_id="a-9"), NOW)

    assert other.status == "applied"
    assert other.record == "books/De ontdekking van de hemel_Harry Mulisch_e-2.md"
    assert "- edition_id: e-1" in (root / HEMEL).read_text()


def test_book_discovery_labels_encode_path_separators_without_changing_identity(
    store: MemoryStore, root: Path
) -> None:
    snapshot = book(title="Hemel/aarde", author="A\\B", edition_id="../other")

    result = store.apply_progress_snapshot(snapshot, NOW)

    assert result.status == "applied"
    assert result.record == "books/Hemel%2Faarde_A%5CB.md"
    text = (root / result.record).read_text()
    assert "- edition_id: ../other\n" in text
    assert "- title: Hemel/aarde\n" in text



def test_unknown_book_author_is_preserved_without_inventing_a_name(
    store: MemoryStore, root: Path
) -> None:
    snapshot = book(author=None)

    result = store.apply_progress_snapshot(snapshot, NOW)

    assert result.status == "applied"
    prompt = store.session_context(NOW, CurrentProgress(books=(snapshot,))).prompt
    assert "auteur onbekend" in prompt
    assert "van None" not in prompt
    assert "- author:" not in (root / result.record).read_text()


def test_unversioned_newspaper_edition_keeps_exact_article_versions_without_invention(
    store: MemoryStore, root: Path
) -> None:
    assert store.apply_progress_snapshot(edition(1, source_version=None), NOW).status == "applied"
    updated = replace(article(), source_version="s2", artifact_id="new-audio")

    assert store.apply_progress_snapshot(
        edition(2, source_version=None, articles=(updated,)), NOW
    ).status == "applied"

    text = (root / "newspapers.md").read_text()
    assert "- source_version:" not in text
    assert "| f1 | s2 | new-audio |" in text


def test_unheard_correction_without_artifact_clears_old_completion_and_position(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(1, state="completed"), NOW)
    path = root / HEMEL
    path.write_text(path.read_text() + "Mijn aantekening.\n")
    correction = book(
        2, state="unheard", artifact_id=None, source_version=None, anchor=None,
        origin="correction", correction_id="unheard-1",
    )

    result = store.apply_progress_snapshot(correction, NOW)

    assert result.status == "applied"
    text = path.read_text()
    assert "- state: unheard\n" in text
    assert "- position_seconds:" not in text and "- node_" not in text
    assert "- artifact_id:" not in text and "- source_version:" not in text
    assert "- correction_id: unheard-1\n" in text
    assert text.endswith("Mijn aantekening.\n")
    prompt = store.session_context(NOW, CurrentProgress(books=(correction,))).prompt
    assert "niet beluisterd; positie onbekend" in prompt
    assert "gecorrigeerd, niet per se beluisterd" in prompt


def test_raw_book_identity_edit_rebuilds_from_exact_artifact_not_discovery_labels(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(1), NOW)
    path = root / HEMEL
    path.write_text(path.read_text().replace("- book_id: b-100", "- book_id: caregiver") + "Eigen tekst.\n")

    result = store.apply_progress_snapshot(book(2), NOW)

    assert (result.status, result.record) == ("rebuilt", HEMEL)
    assert len(list((root / "books").iterdir())) == 1
    assert "- book_id: b-100\n" in path.read_text()
    assert path.read_text().endswith("Eigen tekst.\n")

def test_stale_equal_and_out_of_order_revisions_change_nothing(
    store: MemoryStore, root: Path
) -> None:
    assert store.apply_progress_snapshot(book(5), NOW).status == "applied"
    before = tree(root)

    assert store.apply_progress_snapshot(book(5), NOW).status == "unchanged"
    assert store.apply_progress_snapshot(book(4, state="completed"), NOW).status == "stale"
    differing = book(5, anchor=ProgressAnchor(position_seconds=1))
    assert store.apply_progress_snapshot(differing, NOW).status == "conflict"
    assert tree(root) == before


def test_newer_revision_with_an_earlier_position_is_a_genuine_backward_seek(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(1), NOW)

    seek = book(2, anchor=ProgressAnchor(position_seconds=10, node_label="Hoofdstuk 1"))
    assert store.apply_progress_snapshot(seek, NOW).status == "applied"

    text = (root / HEMEL).read_text()
    assert "- position_seconds: 10\n" in text
    assert "Hoofdstuk 3" not in text


def test_unknown_anchors_are_omitted_rather_than_invented(store: MemoryStore, root: Path) -> None:
    store.apply_progress_snapshot(book(anchor=ProgressAnchor()), NOW)

    text = (root / HEMEL).read_text()
    assert "position_seconds" not in text and "node_" not in text


def test_same_artifact_with_another_source_version_is_rejected_as_cross_version(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(1), NOW)
    before = tree(root)

    assert store.apply_progress_snapshot(book(2, source_version="v2"), NOW).status == (
        "cross_version"
    )
    assert tree(root) == before
    new_artifact = book(3, artifact_id="a-2", source_version="v2")
    assert store.apply_progress_snapshot(new_artifact, NOW).status == "applied"
    assert "- artifact_id: a-2" in (root / HEMEL).read_text()


def test_annotations_around_the_managed_block_are_preserved_byte_for_byte(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(1), NOW)
    path = root / HEMEL
    head, tail = "# Mijn boek\r\nMooi begin!  \n\n", "\nAantekening: lees samen met Wim.\n  - !!! eigen\n"
    path.write_bytes(head.encode() + path.read_bytes().split(b"\n", 2)[2] + tail.encode())

    assert store.apply_progress_snapshot(book(2, state="completed"), NOW).status == "applied"

    data = path.read_bytes()
    assert data.startswith(head.encode()) and data.endswith(tail.encode())
    assert b"- state: completed" in data


def test_raw_edit_of_a_managed_field_is_a_surfaced_conflict_then_rebuilt(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(7), NOW)
    path = root / HEMEL
    path.write_text(path.read_text().replace("- revision: 7", "- revision: 99") + "Notitie.\n")

    assert store.session_context(NOW).conflicts == {"progress_edited:books"}

    rebuilt = store.apply_progress_snapshot(book(8), NOW)
    assert (rebuilt.status, rebuilt.reason) == ("rebuilt", "edited_projection")
    assert "- revision: 8" in path.read_text() and path.read_text().endswith("Notitie.\n")
    assert store.session_context(NOW).conflicts == frozenset()


def test_unterminated_managed_block_is_never_rewritten(store: MemoryStore, root: Path) -> None:
    store.apply_progress_snapshot(book(1), NOW)
    path = root / HEMEL
    path.write_text(path.read_text().replace("<!-- /jaapje:voortgang -->\n", ""))

    assert "progress_malformed:books" in store.session_context(NOW).conflicts
    before = tree(root)
    assert store.apply_progress_snapshot(book(2), NOW).status == "conflict"
    assert tree(root) == before


def test_deleted_projection_is_rebuilt_from_the_next_snapshot(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(3), NOW)
    (root / HEMEL).unlink()

    assert store.apply_progress_snapshot(book(4), NOW).status == "applied"
    assert "- revision: 4" in (root / HEMEL).read_text()


@pytest.mark.parametrize(
    "snapshot",
    [
        book(schema=2),
        book(-1),
        book(listened_at=datetime(2026, 10, 19, 8, 30)),
        book(title="Twee\nregels"),
        book(book_id=""),
        book(artifact_id="a|b"),
        book(anchor=ProgressAnchor(position_seconds=math.nan)),
        book(anchor=ProgressAnchor(position_seconds=-1)),
        book(origin="correction"),
        book(correction_id="c-1"),
    ],
)
def test_invalid_snapshots_are_rejected_without_writing(
    store: MemoryStore, root: Path, snapshot: BookProgressSnapshot
) -> None:
    before = tree(root)

    assert store.apply_progress_snapshot(snapshot, NOW).status == "invalid"
    assert tree(root) == before


def test_correction_provenance_is_projected_and_not_called_listening(
    store: MemoryStore, root: Path
) -> None:
    correction = book(2, state="completed", origin="correction", correction_id="corr-1")
    store.apply_progress_snapshot(correction, NOW)

    text = (root / HEMEL).read_text()
    assert "- origin: correction" in text and "- correction_id: corr-1" in text
    prompt = store.session_context(NOW, CurrentProgress(books=(correction,))).prompt
    assert "gecorrigeerd, niet per se beluisterd" in prompt


def test_editions_formats_and_repeated_fragment_ids_stay_distinct(
    store: MemoryStore, root: Path
) -> None:
    assert store.apply_progress_snapshot(edition(1), NOW).status == "applied"
    spoken = edition(2, format="spoken", edition_id="trouw-spoken-43")
    nrc = edition(3, publication="NRC", edition_id="nrc-2026-10-19")
    assert store.apply_progress_snapshot(spoken, NOW).status == "applied"
    assert store.apply_progress_snapshot(nrc, NOW).status == "applied"

    text = (root / "newspapers.md").read_text()
    assert text.count("| f1 | s1 |") == 3
    for heading in ("## Trouw 2026-10-19 (ekt)", "## Trouw 2026-10-19 (spoken)", "## NRC"):
        assert heading in text
    assert store.apply_progress_snapshot(edition(1), NOW).status == "unchanged"


def test_article_artifact_cannot_change_source_version_within_an_edition(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(edition(1), NOW)
    before = tree(root)
    changed = replace(article(), source_version="s2")

    result = store.apply_progress_snapshot(edition(2, articles=(changed,)), NOW)

    assert result.status == "cross_version"
    assert tree(root) == before
    regenerated = replace(changed, artifact_id="new-audio")
    assert store.apply_progress_snapshot(edition(3, articles=(regenerated,)), NOW).status == "applied"


@pytest.mark.parametrize(
    ("now", "accepted", "rejected"),
    [
        # 23:30 local on the day DST ends (CET, UTC+1): still 25 October.
        (datetime(2026, 10, 25, 22, 30, tzinfo=UTC), date(2026, 10, 19), date(2026, 10, 18)),
        # 00:30 local on 26 October: the horizon moved past 19 October.
        (datetime(2026, 10, 25, 23, 30, tzinfo=UTC), date(2026, 10, 26), date(2026, 10, 19)),
        # Spring forward: 00:30 CEST on 30 March is 22:30 UTC on 29 March.
        (datetime(2026, 3, 29, 22, 30, tzinfo=UTC), date(2026, 3, 30), date(2026, 3, 31)),
    ],
)
def test_newspaper_horizon_is_seven_amsterdam_calendar_days_across_dst_and_midnight(
    store: MemoryStore, root: Path, now: datetime, accepted: date, rejected: date
) -> None:
    assert store.apply_progress_snapshot(edition(1, edition_date=accepted), now).status == "applied"
    before = tree(root)

    result = store.apply_progress_snapshot(edition(2, edition_date=rejected), now)

    assert result.status == "out_of_window"
    assert tree(root) == before


def test_pruning_removes_only_old_managed_blocks_and_keeps_annotations(
    store: MemoryStore, root: Path
) -> None:
    old = edition(1, edition_id="trouw-2026-10-13", edition_date=date(2026, 10, 13))
    store.apply_progress_snapshot(old, NOW)
    path = root / "newspapers.md"
    path.write_text(path.read_text() + "\nMijn aantekening bij de krant.\n")

    later = datetime(2026, 10, 20, 8, tzinfo=UTC)
    current = edition(2, edition_id="trouw-2026-10-20", edition_date=date(2026, 10, 20))
    assert store.apply_progress_snapshot(current, later).status == "applied"

    text = path.read_text()
    assert "2026-10-13" not in text
    assert "## Trouw 2026-10-20 (ekt)" in text
    assert "Mijn aantekening bij de krant.\n" in text
    assert text.startswith("# Kranten\n")


def test_summaries_come_from_trusted_current_progress_never_from_record_files(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(1), NOW)
    (root / "books" / "Zzz nieuwste_Iemand.md").write_text("# Laatst gewijzigd\n")

    unknown = store.session_context(NOW).prompt
    assert "Huidig boek: onbekend" in unknown
    assert "Krant van vandaag (2026-10-19): onbekend" in unknown

    current = CurrentProgress(books=(book(1),), newspapers=(edition(1),), focus="book")
    prompt = store.session_context(NOW, current).prompt
    assert (
        '- Huidig boek: "De ontdekking van de hemel" van Harry Mulisch: Hoofdstuk 3, '
        "brontijd 2:05; laatst bijgewerkt 2026-10-19 10:30."
    ) in prompt
    assert "- Krant van vandaag (2026-10-19): Trouw (ekt): 1 artikel(en) uitgeluisterd." in prompt
    assert "bied dan aan verder te gaan met het boek; begin pas nadat hij ja zegt" in prompt
    assert "- revision:" not in prompt  # unpinned book body is not seeded

    none = store.session_context(NOW, CurrentProgress()).prompt
    assert "- Huidig boek: geen boek in gebruik." in none
    tie = store.session_context(NOW, CurrentProgress(books=(book(1), book(2, book_id="x")))).prompt
    assert "Huidig boek onduidelijk" in tie


def test_pinned_book_bodies_stay_on_demand_while_trusted_summary_is_always_present(
    store: MemoryStore, root: Path
) -> None:
    store.apply_progress_snapshot(book(), NOW)
    path = root / HEMEL
    path.write_text(path.read_text() + "Privé-aantekening over dit boek.\n")
    pinned = root / "books" / f"_{path.name}"
    path.rename(pinned)

    prompt = store.session_context(NOW, CurrentProgress(books=(book(),))).prompt

    assert '- Huidig boek: "De ontdekking van de hemel"' in prompt
    assert "Privé-aantekening" not in prompt
    assert "- artifact_id:" not in prompt
    assert "Privé-aantekening" in store.read(f"books/{pinned.name}").data["text"]


def test_projection_failure_is_visible_in_health_and_never_raises(root: Path) -> None:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    (root / "books").rename(root / "books-old")
    (root / "books").symlink_to(root / "books-old")
    worker = MemoryWorker(store, clock=lambda: NOW)

    async def scenario() -> tuple[str, dict[str, object]]:
        try:
            result = await asyncio.wrap_future(worker.submit_progress(book()))
            return result.status, worker.snapshot()
        finally:
            await worker.close()

    status, health = asyncio.run(scenario())

    assert status == "unavailable"
    assert health["state"] == "degraded"
    assert health["failures"] == {"projection": "unsafe_path"}
    assert health["projection_failures"] == 1


def test_worker_rebuilds_summaries_from_the_progress_source_on_every_connection(
    store: MemoryStore,
) -> None:
    worker = MemoryWorker(store, clock=lambda: NOW)
    states = iter([CurrentProgress(), CurrentProgress(books=(book(),))])
    worker.set_progress_source(lambda: next(states))
    provide = worker.instruction_provider("Basis")

    async def scenario() -> tuple[str, str]:
        try:
            return await provide(), await provide()
        finally:
            await worker.close()

    first, second = asyncio.run(scenario())

    assert "- Huidig boek: geen boek in gebruik." in first
    assert '- Huidig boek: "De ontdekking van de hemel"' in second


def test_failing_progress_source_degrades_to_unknown_summaries(store: MemoryStore) -> None:
    worker = MemoryWorker(store, clock=lambda: NOW)

    def broken() -> CurrentProgress:
        raise RuntimeError("provider down")

    worker.set_progress_source(broken)

    async def scenario() -> str:
        try:
            return await worker.instruction_provider("Basis")()
        finally:
            await worker.close()

    assert "Huidig boek: onbekend" in asyncio.run(scenario())


@pytest.mark.parametrize("edit", ["title", "revision"])
def test_raw_projection_edit_never_allows_delayed_or_cross_version_snapshot_to_roll_back(
    store: MemoryStore, root: Path, edit: str
) -> None:
    store.apply_progress_snapshot(book(7), NOW)
    path = root / HEMEL
    text = path.read_text()
    text = text.replace("- title: De ontdekking van de hemel", "- title: Bewerkte titel") if edit == "title" else text.replace("- revision: 7", "- revision: 99")
    path.write_text(text + "Eigen aantekening.\n")
    before = tree(root)

    assert store.apply_progress_snapshot(book(4), NOW).status == "stale"
    assert tree(root) == before
    assert store.apply_progress_snapshot(book(8, source_version="another-source"), NOW).status == "cross_version"
    assert tree(root) == before
    assert store.apply_progress_snapshot(book(8), NOW).status == "rebuilt"
    assert "- revision: 8\n" in path.read_text()
    assert path.read_text().endswith("Eigen aantekening.\n")


@pytest.mark.parametrize("loss", ["file", "corrupt", "directory"])
def test_initialized_projection_ordering_state_loss_refuses_only_projection(
    store: MemoryStore, root: Path, loss: str
) -> None:
    import shutil

    store.apply_progress_snapshot(book(7), NOW)
    state = root / ".state" / "progress.md"
    if loss == "corrupt":
        state.write_bytes(b"# \xff damaged")
    elif loss == "directory":
        shutil.rmtree(root / ".state")
    else:
        state.unlink()
    before = (root / HEMEL).read_bytes()
    restarted = MemoryStore(root)

    result = restarted.apply_progress_snapshot(book(8), NOW)

    assert result.status == "unavailable"
    assert result.reason in {"progress_state_missing", "progress_state_corrupt"}
    assert (root / HEMEL).read_bytes() == before
    assert restarted.read(HEMEL).status == "ok"


def test_raw_newspaper_identity_edit_recovers_exact_article_artifacts_without_duplicates(
    store: MemoryStore, root: Path
) -> None:
    original = edition(7)
    assert store.apply_progress_snapshot(original, NOW).status == "applied"
    path = root / "newspapers.md"
    data = path.read_bytes().replace(
        f"- edition_id: {original.edition_id}".encode(), b"- edition_id: caregiver"
    )
    annotation = b"\r\nEigen aantekening.  \r\n"
    path.write_bytes(data + annotation)

    result = store.apply_progress_snapshot(edition(8), NOW)

    assert result.status == "rebuilt"
    updated = path.read_bytes()
    assert updated.count(b"<!-- jaapje:voortgang -->") == 1
    assert f"- edition_id: {original.edition_id}".encode() in updated
    assert b"- edition_id: caregiver" not in updated
    assert updated.endswith(annotation)


def test_chapter_progress_preserves_exact_scope_owner_and_node_identity(
    store: MemoryStore, root: Path
) -> None:
    chapter = book(
        scope="chapter", owner_book_id="owner-book", book_id="node-3", edition_id="owner-book",
        title="Derde fragment", author=None,
        anchor=ProgressAnchor(node_id="node-3", position_seconds=12),
    )

    result = store.apply_progress_snapshot(chapter, NOW)

    assert result.status == "applied"
    text = (root / result.record).read_text()
    for line in (
        "- scope: chapter", "- owner_book_id: owner-book", "- book_id: node-3",
        "- edition_id: owner-book", "- node_id: node-3", "- title: Derde fragment",
    ):
        assert line in text
    prompt = store.session_context(NOW, CurrentProgress(books=(chapter,))).prompt
    assert 'hoofdstuk/fragment "Derde fragment"' in prompt
    assert "owner-book" in prompt


def test_completed_chapter_never_reports_the_whole_book_completed(store: MemoryStore) -> None:
    chapter = book(scope="chapter", owner_book_id="owner-book", state="completed")

    prompt = store.session_context(NOW, CurrentProgress(books=(chapter,))).prompt

    assert "fragment afgerond" in prompt
    assert "voortgang van het hele boek onbekend" in prompt
    assert ": uit;" not in prompt


@pytest.mark.parametrize(
    "scope,owner",
    [("chapter", None), ("chapter", ""), ("chapter", "owner\ninjected"), ("article", "owner")],
)
def test_invalid_chapter_scope_or_missing_owner_never_creates_a_projection(
    store: MemoryStore, root: Path, scope: str, owner: str | None
) -> None:
    before = tree(root)

    result = store.apply_progress_snapshot(book(scope=scope, owner_book_id=owner), NOW)

    assert result.status == "invalid"
    assert tree(root) == before


def test_book_and_chapter_scope_have_independent_records_and_revision_ordering(
    store: MemoryStore, root: Path
) -> None:
    assert store.apply_progress_snapshot(book(7), NOW).status == "applied"
    chapter = book(1, scope="chapter", owner_book_id="owner-book", artifact_id="chapter-artifact")

    projected = store.apply_progress_snapshot(chapter, NOW)

    assert projected.status == "applied"
    assert projected.record != HEMEL
    assert "- revision: 7\n" in (root / HEMEL).read_text()
    assert store.apply_progress_snapshot(book(8), NOW).status == "applied"
    assert store.apply_progress_snapshot(chapter, NOW).status == "unchanged"
    assert "- revision: 1\n" in (root / projected.record).read_text()
