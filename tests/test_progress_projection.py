import asyncio
from concurrent.futures import Future
from datetime import UTC, datetime
 
import pytest

from jaapje.content_host import ContentKind
from jaapje.memory import (
    BookProgressSnapshot,
    EditionProgressSnapshot,
    MemoryStore,
    MemoryWorker,
    ProjectionResult,
)
from jaapje.progress_projection import HistoryMemoryProjection
from providers.passend_lezen.module.projection import HistorySnapshot

NOW = datetime(2026, 11, 16, 12, tzinfo=UTC)


def book(seconds=90.0, *, completion="partial", revision=1):
    return {"identity": {"entity_id": "pl_book_edition_a", "entity_type": "book",
            "owner_id": "pl_book_edition_a", "label": "Een boek", "author": "Een Auteur",
            "source_version": "source_v1", "artifact_id": "art_a"},
            "seconds": seconds, "anchor": None, "completion": completion,
            "origin": "playback", "updated_at": NOW.isoformat(), "revision": revision}


def snapshot(revision, *rows):
    return HistorySnapshot(revision, NOW, tuple(rows), ())


def test_newer_backward_seek_projects_but_out_of_order_snapshot_cannot_restore_old_position():
    projected = []
    bridge = HistoryMemoryProjection(projected.append, current_book=lambda: "pl_book_edition_a",
                                     focus=lambda: ContentKind.BOOK, clock=lambda: NOW)
    bridge.accept(snapshot(1, book()))
    bridge.accept(snapshot(2, book(20, revision=2)))
    bridge.accept(snapshot(1, book()))
    assert [item.anchor.position_seconds for item in projected] == [90.0, 20]
    current = bridge.current_progress()
    assert current.books[0].anchor.position_seconds == 20
    assert current.focus == "book"


def test_current_book_comes_from_actual_provider_identity_not_latest_history_timestamp():
    older = book(30)
    newer = book(55)
    newer["identity"] = {**newer["identity"], "entity_id": "pl_other_edition", "label": "Ander boek"}
    newer["updated_at"] = "2026-11-16T13:00:00+00:00"
    bridge = HistoryMemoryProjection(lambda _: None, current_book=lambda: "pl_book_edition_a",
                                     focus=lambda: ContentKind.MUSIC, clock=lambda: NOW)
    bridge.accept(snapshot(2, older, newer))
    current = bridge.current_progress()
    assert [item.book_id for item in current.books] == ["pl_book_edition_a"]
    assert current.focus == "music"


def test_unheard_correction_projects_no_old_audio_anchor_and_keeps_provider_correction_identity():
    projected = []
    row = book(None, completion="unheard", revision=4)
    row["identity"] = {**row["identity"], "artifact_id": None, "source_version": None, "author": None}
    row.update(origin="user_mark", correction_id="correction_4")
    bridge = HistoryMemoryProjection(projected.append, current_book=lambda: None,
                                     focus=lambda: None, clock=lambda: NOW)
    bridge.accept(snapshot(4, row))
    value = projected[0]
    assert isinstance(value, BookProgressSnapshot)
    assert value.state == "unheard"
    assert value.anchor is None
    assert value.artifact_id is None
    assert value.source_version is None
    assert value.author is None
    assert value.origin == "correction"
    assert value.correction_id == "correction_4"


def test_article_identity_stays_edition_scoped_and_unknown_edition_version_is_not_invented():
    projected = []
    rows = []
    for edition in ["edition_a", "edition_b"]:
        rows.append({"identity": {"entity_id": f"{edition}_fragment_1", "entity_type": "article",
                     "owner_id": edition, "edition_id": edition, "edition_version": None,
                     "label": "Artikel", "publication": "Trouw", "format": "ekt",
                     "edition_date": "2026-11-16", "source_version": "article_v1", "artifact_id": "audio_a"},
                     "seconds": 10.0, "anchor": None, "completion": "partial", "origin": "playback",
                     "updated_at": NOW.isoformat(), "revision": 2})
    bridge = HistoryMemoryProjection(projected.append, current_book=lambda: None,
                                     focus=lambda: ContentKind.NEWSPAPER, clock=lambda: NOW)
    bridge.accept(snapshot(2, *rows))
    assert len(projected) == 2
    assert all(isinstance(value, EditionProgressSnapshot) for value in projected)
    assert {value.edition_id for value in projected} == {"edition_a", "edition_b"}
    assert {value.articles[0].article_id for value in projected} == {"edition_a_fragment_1", "edition_b_fragment_1"}
    assert all(value.source_version is None for value in projected)


def test_projection_sink_failure_does_not_escape_into_provider_history_or_leak_private_error():
    def failed(_):
        raise OSError("private licensed text and capability URL")
    bridge = HistoryMemoryProjection(failed, current_book=lambda: None,
                                     focus=lambda: None, clock=lambda: NOW)
    bridge.accept(snapshot(1, book()))
    assert bridge.health_snapshot()["failures"] == 1
    assert "private" not in str(bridge.health_snapshot())
    assert bridge.current_progress().known is False


def test_chapter_completion_preserves_exact_scope_without_claiming_whole_book_completion():
    row = book(180, completion="completed")
    row["identity"].update(entity_id="chapter_two", entity_type="node",
                           owner_id="pl_book_edition_a", label="Hoofdstuk twee", author=None)
    bridge = HistoryMemoryProjection(lambda _: None, current_book=lambda: "chapter_two",
                                     focus=lambda: ContentKind.BOOK, clock=lambda: NOW)
    bridge.accept(snapshot(1, row))
    current = bridge.current_progress()
    assert current.known
    chapter = current.books[0]
    assert chapter.book_id == "chapter_two"
    assert chapter.scope == "chapter"
    assert chapter.owner_book_id == "pl_book_edition_a"
    assert chapter.title == "Hoofdstuk twee"
    assert chapter.state == "in_progress"
    assert chapter.anchor.node_id == "chapter_two"
    assert chapter.anchor.node_label == "Hoofdstuk twee"
    assert chapter.anchor.position_seconds == 180


def test_failed_future_result_is_visible_and_same_canonical_snapshot_can_retry():
    submitted = []
    futures = []

    def submit(item):
        submitted.append(item)
        future = Future()
        futures.append(future)
        return future

    bridge = HistoryMemoryProjection(submit, current_book=lambda: "pl_book_edition_a",
                                     focus=lambda: ContentKind.BOOK, clock=lambda: NOW)
    original = snapshot(1, book())
    bridge.accept(original)
    futures[0].set_result(ProjectionResult(status="unavailable"))
    assert bridge.current_progress().known is False
    assert bridge.health_snapshot()["failures"] == 1
    bridge.accept(original)
    assert len(futures) == 2
    futures[1].set_result(ProjectionResult(status="applied"))
    assert bridge.current_progress().known
    assert submitted[1].anchor.position_seconds == 90


def test_newer_snapshot_regenerates_missing_projection_with_unchanged_canonical_progress():
    stored = {}

    def submit(item):
        stored[item.book_id] = item

    bridge = HistoryMemoryProjection(submit, current_book=lambda: "pl_book_edition_a",
                                     focus=lambda: ContentKind.BOOK, clock=lambda: NOW)
    bridge.accept(snapshot(1, book()))
    del stored["pl_book_edition_a"]
    bridge.accept(snapshot(2, book()))
    assert stored["pl_book_edition_a"].anchor.position_seconds == 90
    assert stored["pl_book_edition_a"].source_version == "source_v1"


@pytest.mark.parametrize("corrected_first", [True, False])
def test_edition_keeps_correction_provenance_independent_of_article_order(corrected_first):
    def article(identifier, origin, revision):
        return {
            "identity": {"entity_id": identifier, "entity_type": "article", "owner_id": "edition_a",
                         "edition_id": "edition_a", "edition_version": None, "label": identifier,
                         "publication": "Trouw", "format": "ekt", "edition_date": "2026-11-16",
                         "source_version": "article_v1", "artifact_id": identifier + "_audio"},
            "completion": "completed", "seconds": 60, "origin": origin,
            "updated_at": NOW.isoformat(), "revision": revision,
            "correction_id": "explicit_correction_2" if origin == "user_mark" else None,
        }
    corrected, played = article("corrected", "user_mark", 2), article("heard", "playback", 1)
    bridge = HistoryMemoryProjection(lambda _: None, current_book=lambda: None,
                                     focus=lambda: ContentKind.NEWSPAPER, clock=lambda: NOW)
    bridge.accept(snapshot(2, *( [corrected, played] if corrected_first else [played, corrected])))
    edition = bridge.current_progress().newspapers[0]
    assert edition.origin == "correction"
    assert edition.correction_id == "explicit_correction_2"
    assert {row.article_id for row in edition.articles} == {"corrected", "heard"}


def test_real_memory_worker_success_keeps_canonical_progress_known(tmp_path):
    async def scenario():
        worker = MemoryWorker(MemoryStore(tmp_path / "memory"), clock=lambda: NOW)
        futures = []

        def submit(item):
            result = worker.submit_progress(item)
            futures.append(result)
            return result

        try:
            await worker.initialize()
            bridge = HistoryMemoryProjection(submit, current_book=lambda: "pl_book_edition_a",
                                             focus=lambda: ContentKind.BOOK, clock=lambda: NOW)
            bridge.accept(snapshot(1, book()))
            result = await asyncio.wrap_future(futures[0])
            assert not result.failed
            assert bridge.current_progress().known
            assert bridge.current_progress().books[0].anchor.position_seconds == 90
        finally:
            await worker.close()
    asyncio.run(scenario())
