"""Consumer-visible selectors and state races across the seven-tool interface."""

import asyncio
import copy

from providers.nrc.tests.test_service import finish, provider


async def play(reader, ids, **kwargs):
    return await finish(
        reader,
        await reader.call("nrc_listen", {"mode": "play", "target": {"article_ids": ids}, **kwargs}),
    )


def test_cancel_before_worker_starts_publishes_terminal_event(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            accepted = await reader.call(
                "nrc_browse", {"action": "show", "target": {"article_ids": ["a1"]}}
            )
            await reader.call(
                "nrc_control", {"command": "cancel_job", "job_id": accepted["job_id"]}
            )
            event = await asyncio.wait_for(reader.events.get(), 1)
            assert event["job_id"] == accepted["job_id"]
            assert event["result"]["reason"] == "cancelled"
            assert reader.jobs[accepted["job_id"]]["state"] == "cancelled"
            assert reader.source.requests == 0
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_server_cancel_fences_not_yet_committed_listen(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            accepted = await reader.call(
                "nrc_listen",
                {"mode": "play", "target": {"article_ids": ["a1"]}},
                function_call_id="fc-cancel",
            )
            reader.cancel_calls(("fc-cancel",))
            await asyncio.sleep(0)
            assert not reader.is_playing
            assert reader.pending is None
            assert reader.jobs[accepted["job_id"]]["state"] == "cancelled"
            assert reader.media.assets() == []
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_failed_replacement_preserves_previous_current_and_queue(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await play(reader, ["a1", "a2"])
            prior = reader.current["queue_item_id"]
            remainder = [item["queue_item_id"] for item in reader.queue]
            reader.media.fail = True
            await play(reader, ["a3"])
            assert not reader.is_playing
            assert reader.current["queue_item_id"] == prior
            assert [item["queue_item_id"] for item in reader.queue] == remainder
            await reader.call("nrc_control", {"command": "resume"})
            assert reader.is_playing
            assert reader.current["article_id"] == "a1"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_restoring_interruption_normalizes_inflight_items_and_plan_policy(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        gate = asyncio.Event()
        original = reader.media.prepare

        async def prepare(article, narration, **kwargs):
            if article["article_id"] == "a2":
                await gate.wait()
            return await original(article, narration, **kwargs)

        reader.media.prepare = prepare
        try:
            await play(reader, ["a1", "a2"], after_article="continue", skip=["completed"])
            await asyncio.sleep(0)
            reader.player.seconds = 5
            reader.interrupt()
            assert reader.interruption["items"][1]["state"] == "preparing"
            gate.set()
            await reader.advance_task
            reader.after_article = "stop"
            reader.skip_policy = []
            await reader.call(
                "nrc_control", {"command": "resume", "position": {"kind": "interruption"}}
            )
            assert reader.queue[0]["state"] == "ready"
            assert reader.after_article == "continue"
            assert reader.skip_policy == ["completed"]
            reader.player.seconds = 20
            reader.player.is_playing = False
            reader._ended()
            assert reader.current["article_id"] == "a2"
            assert reader.is_playing
        finally:
            gate.set()
            await reader.close()

    asyncio.run(scenario())


def test_contents_ordinal_and_explicit_selection_can_be_opened(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            contents = await finish(
                reader,
                await reader.call(
                    "nrc_browse",
                    {
                        "action": "show",
                        "view": "contents",
                        "target": {
                            "query": {"edition": {"mode": "exact", "dates": ["2025-09-04"]}}
                        },
                    },
                ),
            )
            opened = await finish(
                reader,
                await reader.call(
                    "nrc_browse",
                    {
                        "action": "open",
                        "target": {"list_id": contents["list"]["list_id"], "ordinals": [1]},
                    },
                ),
            )
            assert opened["status"] == "ready"
            assert reader.browse["section"] == "Weekend"
            shown = await finish(
                reader,
                await reader.call(
                    "nrc_browse",
                    {"action": "show", "view": "articles", "target": {"article_ids": ["a1", "a2"]}},
                ),
            )
            opened = await finish(
                reader,
                await reader.call(
                    "nrc_browse",
                    {
                        "action": "open",
                        "target": {"selection_id": shown["selection"]["selection_id"]},
                    },
                ),
            )
            assert opened["status"] == "ready"
            assert reader.browse["article_id"] is None
            assert reader.browse["selection_id"] == shown["selection"]["selection_id"]
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_exact_ordinal_does_not_inherit_unknown_other_candidates(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            selection = reader._selection(
                [reader.source.articles["a1"]],
                coverage={"complete": True, "matched": 1, "unknown": 2, "inaccessible": 1},
            )
            choices = reader._window(
                [reader._menu_article(reader.source.articles["a1"])],
                limit=5,
                selection_id=selection["selection_id"],
            )
            result = await finish(
                reader,
                await reader.call(
                    "nrc_listen",
                    {"mode": "play", "target": {"list_id": choices["list_id"], "ordinals": [1]}},
                ),
            )
            assert result["status"] == "ready"
            assert reader.current["article_id"] == "a1"
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_remote_query_freezes_omitted_edition_before_worker_runs(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        observed = []
        original = reader.source.editions

        async def editions(selector, anchor_date=None):
            observed.append(copy.deepcopy(selector))
            return await original(selector, anchor_date)

        reader.source.editions = editions
        try:
            reader.browse["edition_date"] = "2025-09-04"
            result = await reader.call(
                "nrc_browse", {"action": "show", "target": {"query": {"sections": ["Weekend"]}}}
            )
            reader.browse["edition_date"] = "2026-10-17"
            await finish(reader, result)
            assert observed == [{"mode": "exact", "dates": ["2025-09-04"]}]
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_filtered_query_candidates_cannot_mutate_unfiltered_history(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        gate, started = asyncio.Event(), asyncio.Event()
        original = reader.source.article

        async def article(aid, **kwargs):
            started.set()
            await gate.wait()
            return await original(aid, **kwargs)

        reader.source.article = article
        query = {
            "edition": {"mode": "exact", "dates": ["2025-09-04"]},
            "filters": {"authors": ["Een Auteur"]},
        }
        try:
            job = await reader.call("nrc_browse", {"action": "show", "target": {"query": query}})
            await asyncio.wait_for(started.wait(), 1)
            result = await reader.call(
                "nrc_history", {"action": "mark", "state": "completed", "target": {"query": query}}
            )
            assert result["status"] == "unavailable"
            assert reader.journal.rows("history") == []
            gate.set()
            await finish(reader, job)
        finally:
            gate.set()
            await reader.close()

    asyncio.run(scenario())


def test_phrase_seek_uses_pinned_text_and_rejects_fresh_version_alignment(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await play(reader, ["a1"], narration={"source": "gemini"})
            artifact = reader.current["artifact"]
            artifact["alignment"] = [{"block_id": "b1", "seconds": 0}]
            artifact["transcript"] = {
                "blocks": copy.deepcopy(reader.source.articles["a1"]["blocks"])
            }
            reader.source.articles["a1"]["version_id"] = "v2"
            reader.source.articles["a1"]["blocks"][0]["text"] = "Gewijzigde tekst."
            result = await reader.call(
                "nrc_control",
                {"command": "seek", "position": {"kind": "phrase", "text": "begin tekst"}},
            )
            assert result["status"] == "ready"
            result = await finish(
                reader,
                await reader.call(
                    "nrc_inspect",
                    {
                        "target": {"context": "playing"},
                        "include": ["body"],
                        "locate": {"kind": "at_position", "anchor": "playing"},
                    },
                ),
            )
            assert result["failures"][0]["reason"] == "content_version_changed"
            assert result["articles"] == []
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_saved_listen_restores_policy_and_advances_from_a_completed_anchor(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await play(reader, ["a1", "a2"], after_article="stop", speed=1.5)
            reader.player.seconds = 20
            reader.player.is_playing = False
            reader._ended()
            assert reader.journal.get("plan", "last")["article_id"] == "a1"
            result = await finish(
                reader,
                await reader.call(
                    "nrc_listen",
                    {
                        "mode": "play",
                        "target": {"context": "last_listened"},
                        "position": {"kind": "saved"},
                    },
                ),
            )
            assert result["status"] == "ready"
            assert reader.current["article_id"] == "a2"
            assert reader.player.seconds == 0
            assert reader.after_article == "stop"
            assert reader.speed == 1.5
            assert result["skipped"] == [{"article_id": "a1", "reason": "saved_at_end"}]
        finally:
            await reader.close()

    asyncio.run(scenario())


def test_forgetting_last_active_article_does_not_name_unplayed_remainder_last_listened(tmp_path):
    async def scenario():
        reader = provider(tmp_path)
        try:
            await play(reader, ["a1", "a2"])
            await reader.call("nrc_control", {"command": "pause"})
            await reader.call(
                "nrc_history", {"action": "forget", "target": {"article_ids": ["a1"]}}
            )
            result = await reader.call(
                "nrc_listen", {"mode": "play", "target": {"context": "last_listened"}}
            )
            assert result["reason"] == "no_listening_history"
            assert reader.journal.get("plan", "last")["articles"][0]["article_id"] == "a2"
            assert not reader.is_playing
        finally:
            await reader.close()

    asyncio.run(scenario())
