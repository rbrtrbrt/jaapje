"""Durable history stays scoped across live playback and saved-plan transitions."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from providers.nrc.tests.test_service import finish, provider


async def play(reader, article_ids, **extra):
    return await finish(
        reader,
        await reader.call(
            "nrc_listen", {"target": {"article_ids": article_ids}, "mode": "play", **extra}
        ),
    )


def article_ids(saved):
    return [article["article_id"] for article in saved["articles"]]


@pytest.mark.parametrize("action", ["forget", "unheard"])
@pytest.mark.parametrize("removed", ["a1", "a2"])
def test_history_mutation_trims_mixed_plans_without_losing_other_member(
    tmp_path: Path, action: str, removed: str
):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await play(reader, ["a1", "a2"])
            reader.player.seconds = 7
            await reader.call("nrc_control", {"command": "pause"})
            bookmark = await reader.call(
                "nrc_history", {"action": "bookmark", "target": {"context": "playing"}}
            )
            args = {"action": "forget", "target": {"article_ids": [removed]}}
            if action == "unheard":
                args.update(action="mark", state="unheard")
            result = await reader.call("nrc_history", args)
            assert result["operation_committed"]
            remaining = "a2" if removed == "a1" else "a1"
            for saved in (
                reader.journal.get("plan", "last"),
                reader.journal.get("bookmark", bookmark["bookmark_id"]),
            ):
                assert article_ids(saved) == [remaining]
                assert [item["article_id"] for item in saved["items"]] == [remaining]
                if removed == "a1":
                    assert saved["article_id"] is None
                    assert saved["artifact_id"] is None
                    assert saved["seconds"] is None
                    assert saved["item"] is None
                else:
                    assert saved["article_id"] == "a1"
                    assert saved["seconds"] == 7
                if saved.get("selection"):
                    assert article_ids(saved["selection"]) == [remaining]
            await reader.call("nrc_control", {"command": "pause"})
            await reader.call("nrc_control", {"command": "settings", "speed": 1.2})
            assert article_ids(reader.journal.get("plan", "last")) == [remaining]
        finally:
            await reader.close()
        reopened = provider(tmp_path)
        try:
            assert article_ids(reopened.journal.get("plan", "last")) == [remaining]
            assert article_ids(reopened.journal.get("bookmark", bookmark["bookmark_id"])) == [
                remaining
            ]
            if action == "forget":
                assert reopened.journal.get("history", removed) is None
            else:
                assert reopened.journal.get("history", removed)["state"] == "unheard"
        finally:
            await reopened.close()

    asyncio.run(scenario())


def test_new_actual_playback_can_restore_forgotten_identity(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await play(reader, ["a1"])
            await reader.call("nrc_control", {"command": "pause"})
            await reader.call(
                "nrc_history", {"action": "forget", "target": {"article_ids": ["a1"]}}
            )
            await reader.call("nrc_control", {"command": "pause"})
            assert reader.journal.get("plan", "last") is None
            await play(reader, ["a1"])
            assert reader.journal.get("plan", "last")["article_id"] == "a1"
            assert reader.journal.get("history", "a1")["state"] == "partial"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_idle_append_does_not_create_or_replace_last_listened(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await finish(
                reader,
                await reader.call(
                    "nrc_listen", {"target": {"article_ids": ["a2"]}, "mode": "append"}
                ),
            )
            assert reader.journal.get("plan", "last") is None
            await play(reader, ["a1"], after_article="stop")
            reader.player.seconds = 20
            reader.player.is_playing = False
            reader._ended()
            await finish(
                reader,
                await reader.call(
                    "nrc_listen", {"target": {"article_ids": ["a3"]}, "mode": "append"}
                ),
            )
            assert reader.journal.get("plan", "last")["article_id"] == "a1"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_finish_then_stop_retains_last_active_identity_and_remainder(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await play(reader, ["a1", "a2"], after_article="stop")
            reader.player.seconds = 20
            reader.player.is_playing = False
            reader._ended()
            await reader.call("nrc_control", {"command": "stop"})
            saved = reader.journal.get("plan", "last")
            assert saved["article_id"] == "a1"
            assert saved["seconds"] == 20
            assert article_ids(saved) == ["a1", "a2"]
            assert reader.journal.get("history", "a1")["state"] == "completed"
        finally:
            await reader.close()
        reopened = provider(tmp_path)
        try:
            saved = reopened.journal.get("plan", "last")
            assert saved["article_id"] == "a1"
            assert article_ids(saved) == ["a1", "a2"]
        finally:
            await reopened.close()

    asyncio.run(scenario())


def test_all_idle_bookmarks_are_discoverable_through_history_cursor(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            expected = set()
            for _ in range(6):
                result = await reader.call(
                    "nrc_history", {"action": "bookmark", "target": {"article_ids": ["a1"]}}
                )
                expected.add(result["bookmark_id"])
            args = {"action": "show"}
            found = []
            while True:
                result = await reader.call("nrc_history", args)
                assert result["total"] == 0
                assert result["bookmark_total"] == 6
                found.extend(bookmark["bookmark_id"] for bookmark in result["bookmarks"])
                if not result["next_cursor"]:
                    break
                args["cursor"] = result["next_cursor"]
            assert len(found) == 6
            assert set(found) == expected
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_confirmation_rejects_changed_history_and_is_consumed(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            target = {"article_ids": ["a1", "a2"]}
            await reader.call(
                "nrc_history", {"action": "mark", "target": target, "state": "completed"}
            )
            preview = await reader.call("nrc_history", {"action": "forget", "target": target})
            await reader.call(
                "nrc_history",
                {"action": "mark", "target": {"article_ids": ["a1"]}, "state": "unheard"},
            )
            args = {
                "action": "forget",
                "target": target,
                "confirmation_id": preview["confirmation_id"],
            }
            rejected = await reader.call("nrc_history", args)
            assert rejected["reason"] == "confirmation_expired_or_changed"
            assert reader.journal.get("history", "a1")["state"] == "unheard"
            assert reader.journal.get("history", "a2")["state"] == "completed"
            repeated = await reader.call("nrc_history", args)
            assert repeated["reason"] == "confirmation_expired_or_changed"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_excerpt_completion_remains_partial_and_artifact_bound(tmp_path: Path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await play(reader, ["a1"])
            reader.current["artifact"]["whole"] = False
            reader.current["artifact"]["artifact_id"] = "excerpt_a1"
            reader.current["artifact_id"] = "excerpt_a1"
            reader.player.seconds = 8
            record = reader._history_record(completed=True)
            assert record["state"] == "partial"
            assert record["artifact_id"] == "excerpt_a1"
            assert record["seconds"] == 8
            assert record["whole"] is False
        finally:
            await reader.close()

    asyncio.run(scenario())
