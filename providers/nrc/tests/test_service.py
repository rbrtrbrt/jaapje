"""Reading-state transitions across remote preparation and immediate local controls."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path

from providers.nrc.module.contracts import Unavailable
from providers.nrc.module.service import NRCProvider


class Source:
    def __init__(self):
        self.access = {"authentication": "authenticated"}
        self.discovery = {"complete": True}
        self.articles = {
            f"a{i}": {
                "article_id": f"a{i}",
                "title": f"Artikel {i}",
                "version_id": "v1",
                "authors": ["Een Auteur"],
                "genre": "column",
                "topics": ["politiek"],
                "url": f"https://www.nrc.nl/nieuws/artikel-a{i}",
                "blocks": [
                    {"block_id": "b1", "kind": "paragraph", "text": "begin " + "tekst " * 400}
                ],
                "access": {"complete": True},
                "audio": {"available": True, "duration_seconds": 20},
                "occurrences": [
                    {"edition_date": "2025-09-04", "section": "Weekend", "page_id": "101"}
                ],
            }
            for i in range(1, 4)
        }
        self.paper = {
            "edition_date": "2025-09-04",
            "sections": [{"name": "Weekend", "article_ids": list(self.articles)}],
            "articles": list(self.articles.values()),
            "pages": [],
            "exclusions": [],
        }
        self.requests = 0

    def cached_article(self, aid):
        return copy.deepcopy(self.articles.get(aid))

    def cached_edition(self, date):
        return copy.deepcopy(self.paper) if date == "2025-09-04" else None

    async def editions(self, selector, anchor_date=None):
        self.requests += 1
        return [{"edition_date": "2025-09-04"}]

    async def edition(self, date):
        self.requests += 1
        return copy.deepcopy(self.paper)

    async def article(self, aid, **kwargs):
        self.requests += 1
        return self.cached_article(aid)

    async def close(self):
        pass


class Media:
    def __init__(self):
        self.gate = asyncio.Event()
        self.gate.set()
        self.records = {}
        self.fail = False

    async def prepare(self, article, narration, **kwargs):
        await self.gate.wait()
        if self.fail:
            raise Unavailable("no_native_audio")
        artifact = {
            "artifact_id": "artifact_" + article["article_id"],
            "article_id": article["article_id"],
            "source": narration["source"],
            "narration": narration,
            "version_id": "v1",
            "duration_seconds": 20,
            "bytes": 100,
            "complete": True,
            "whole": True,
            "path": "/private/not-exposed.wav",
            "alignment": [],
        }
        self.records[artifact["artifact_id"]] = artifact
        return artifact

    def find(self, aid, narration=None):
        return next((row for row in self.records.values() if row["article_id"] == aid), None)

    def get(self, aid):
        return self.records.get(aid)

    def assets(self):
        return list(self.records.values())

    def delete(self, aid):
        return self.records.pop(aid, None) is not None

    async def close(self):
        pass


class Player:
    def __init__(self):
        self.hal = None
        self.is_playing = False
        self.seconds = 0
        self.artifact = None
        self.on_end = None
        self.on_progress = None

    def start(self, artifact, *, seconds=0, speed=1, volume=1):
        self.artifact = artifact
        self.seconds = seconds
        self.is_playing = True

    def pause(self):
        self.is_playing = False
        return self.seconds

    stop = pause

    def resume(self):
        self.is_playing = self.artifact is not None

    def seek(self, seconds):
        self.seconds = min(20, max(0, seconds))
        return self.seconds

    def settings(self, **kwargs):
        pass

    def snapshot(self):
        return {
            "state": "playing" if self.is_playing else "paused",
            "seconds": self.seconds,
            "duration_seconds": 20,
            "artifact_id": self.artifact["artifact_id"] if self.artifact else None,
        }

    async def close(self):
        self.is_playing = False


def provider(tmp_path):
    return NRCProvider(Source(), Media(), Player(), tmp_path)


async def finish(reader, result):
    if result.get("status") == "accepted":
        await reader.tasks[result["job_id"]]
        return reader.jobs[result["job_id"]]["result"]
    return result


def test_stop_fences_late_preparation_and_does_not_clear_old_queue(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await finish(
                reader,
                await reader.call(
                    "nrc_listen", {"target": {"article_ids": ["a1", "a2"]}, "mode": "play"}
                ),
            )
            old_queue = reader.queue[0]["queue_item_id"]
            reader.media.gate.clear()
            result = await reader.call(
                "nrc_listen", {"target": {"article_ids": ["a3"]}, "mode": "play"}
            )
            assert not reader.is_playing
            await reader.call("nrc_control", {"command": "stop"})
            reader.media.gate.set()
            outcome = await finish(reader, result)
            assert outcome["reason"] == "superseded"
            assert not reader.is_playing
            assert reader.current["article_id"] == "a1"
            assert reader.queue[0]["queue_item_id"] == old_queue
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_pause_keeps_pending_ready_until_explicit_resume(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            reader.media.gate.clear()
            job = await reader.call(
                "nrc_listen", {"target": {"article_ids": ["a1"]}, "mode": "play"}
            )
            await reader.call("nrc_control", {"command": "pause"})
            reader.media.gate.set()
            await finish(reader, job)
            assert reader.pending["ready"]
            assert not reader.is_playing
            await reader.call("nrc_control", {"command": "resume"})
            assert reader.is_playing
            assert reader.current["article_id"] == "a1"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_revision_fence_precedes_pause_but_stop_is_always_safe(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await finish(
                reader,
                await reader.call(
                    "nrc_listen", {"target": {"article_ids": ["a1"]}, "mode": "play"}
                ),
            )
            result = await reader.call(
                "nrc_listen",
                {
                    "target": {"article_ids": ["a2"]},
                    "mode": "play",
                    "expected_playback_revision": 0,
                },
            )
            assert result["reason"] == "state_changed"
            assert reader.is_playing
            await reader.call("nrc_control", {"command": "stop", "expected_playback_revision": 0})
            assert not reader.is_playing
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_spoken_choice_ordinals_survive_detour_and_mask(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            found = await finish(
                reader,
                await reader.call(
                    "nrc_browse",
                    {
                        "action": "show",
                        "target": {"article_ids": ["a1", "a2", "a3"]},
                        "view": "articles",
                    },
                ),
            )
            lid = found["list"]["list_id"]
            await finish(
                reader,
                await reader.call(
                    "nrc_browse", {"action": "open", "target": {"article_ids": ["a3"]}}
                ),
            )
            masked = await reader.call(
                "nrc_browse", {"action": "show", "list_id": lid, "exclude_article_ids": ["a1"]}
            )
            assert [row["ordinal"] for row in masked["list"]["items"]] == [2, 3]
            await finish(
                reader,
                await reader.call(
                    "nrc_listen", {"mode": "play", "target": {"list_id": lid, "ordinals": [2]}}
                ),
            )
            assert reader.current["article_id"] == "a2"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_failed_preparation_keeps_queue_head_unheard(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            reader.media.fail = True
            await finish(
                reader,
                await reader.call(
                    "nrc_listen", {"mode": "play", "target": {"article_ids": ["a1", "a2"]}}
                ),
            )
            assert reader.waiting
            assert [item["article_id"] for item in reader.queue] == ["a1", "a2"]
            assert reader.journal.get("history", "a1") is None
            assert not reader.is_playing
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_idle_bookmark_survives_restart_without_invented_time(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        await finish(
            reader,
            await reader.call("nrc_browse", {"action": "open", "target": {"article_ids": ["a2"]}}),
        )
        result = await reader.call(
            "nrc_history", {"action": "bookmark", "target": {"context": "browse"}}
        )
        assert result["bookmark"]["seconds"] is None
        bid = result["bookmark_id"]
        await reader.close()
        reader = provider(tmp_path)
        try:
            outcome = await finish(
                reader,
                await reader.call(
                    "nrc_listen",
                    {"mode": "play", "target": {"bookmark_id": bid}, "position": {"kind": "saved"}},
                ),
            )
            assert outcome["status"] == "ready"
            assert reader.current["article_id"] == "a2"
            assert reader.player.seconds == 0
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_inspect_continuation_keeps_exact_text_and_does_not_steal_context(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await finish(
                reader,
                await reader.call(
                    "nrc_browse", {"action": "open", "target": {"article_ids": ["a3"]}}
                ),
            )
            args = {"target": {"article_ids": ["a1"]}, "include": ["body"], "max_chars": 1000}
            fragments = []
            while True:
                result = await finish(reader, await reader.call("nrc_inspect", args))
                assert "error" not in result, result
                fragments.extend(
                    block["text"] for row in result["articles"] for block in row.get("blocks", [])
                )
                if not result["next_cursor"]:
                    break
                args["cursor"] = result["next_cursor"]
            assert "".join(fragments) == reader.source.articles["a1"]["blocks"][0]["text"]
            assert reader.browse["article_id"] == "a3"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_forgetting_and_deletion_are_scoped_and_confirmation_single_use(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            target = {"article_ids": ["a1", "a2"]}
            await reader.call(
                "nrc_history", {"action": "mark", "target": target, "state": "completed"}
            )
            args = {"action": "forget", "target": target}
            preview = await reader.call("nrc_history", args)
            assert preview["status"] == "confirmation_required"
            assert reader.journal.get("history", "a1")["state"] == "completed"
            args["confirmation_id"] = preview["confirmation_id"]
            deleted = await reader.call("nrc_history", args)
            assert deleted["forgotten_article_ids"] == ["a1", "a2"]
            assert reader.journal.get("history", "a1") is None
            repeated = await reader.call("nrc_history", args)
            assert repeated["reason"] == "confirmation_expired_or_changed"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_inspecting_and_library_status_never_expose_paths_or_full_body(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await finish(
                reader,
                await reader.call(
                    "nrc_listen", {"target": {"article_ids": ["a1"]}, "mode": "play"}
                ),
            )
            result = await reader.call("nrc_status", {"include": ["playback", "assets"]})
            assert "private/not-exposed" not in str(result)
            assert "tekst tekst tekst" not in str(result)
            assert reader.source.requests == 1
        finally:
            await reader.close()

    asyncio.run(scenario())
