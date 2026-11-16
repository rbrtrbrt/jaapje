"""Behaviour of the eight tools through PassendLezenProvider.call with hermetic fakes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

import pytest

from jaapje.content_host import ContentHost, ContentUnavailable, StartOutcome
from jaapje.content_runtime import ProviderHostAdapter
from providers.passend_lezen.module.artifacts import ArtifactStore, require_ssd_root
from providers.passend_lezen.module.ports import (
    HostLink,
    Invocation,
    SourceEntity,
    SourceKey,
    TextBlock,
)
from providers.passend_lezen.module.projection import SnapshotPublisher
from providers.passend_lezen.module.references import entity_id
from providers.passend_lezen.module.retention import RetentionConfig
from providers.passend_lezen.module.service import PassendLezenProvider, ProviderConfig
from providers.passend_lezen.module.state import HistoryStore
from providers.passend_lezen.tests.pl_fakes import (
    FakeClock,
    FakeNarrator,
    FakePlayer,
    FakeSource,
    RecordingHost,
    book,
    newspaper,
)

TODAY = date(2026, 11, 16)


@dataclass
class Rig:
    root: Path
    source: FakeSource
    narrator: FakeNarrator
    player: FakePlayer
    host: RecordingHost
    clock: FakeClock
    snapshots: list
    provider: PassendLezenProvider | None = None

    def build(self, *, tts: bool = True, inline: float = 0.2, cap_bytes: int = 50_000_000,
              offline: bool = True, reserved_voice: str | None = None,
              default_voice: str = "Kore", default_profile: str = "nieuws",
              publication_voices: dict[str, str] | None = None,
              host: HostLink | None = None) -> PassendLezenProvider:
        root = require_ssd_root(self.root, None)
        clock = self.clock
        history = HistoryStore(
            root / "history", clock=clock, publisher=SnapshotPublisher(self.snapshots.append)
        )
        self.provider = PassendLezenProvider(
            source=self.source,
            narrator=self.narrator,
            player=self.player,
            artifacts=ArtifactStore(root, clock=clock),
            history=history,
            retention=RetentionConfig(cap_bytes=cap_bytes),
            disk_usage=lambda _path: (10**12, 10**9, 10**11),
            host=host or self.host,
            clock=clock,
            config=ProviderConfig(
                tts_authorized=tts, default_voice=default_voice, default_profile=default_profile,
                reserved_voice=reserved_voice, publication_voices=publication_voices,
                inline_seconds=inline, offline_authorized=offline,
            ),
        )
        return self.provider

    async def call(self, tool: str, args: dict, **invocation) -> dict:
        assert self.provider is not None
        return await self.provider.call(tool, args, invocation=Invocation(**invocation))

    async def settle(self, result: dict) -> dict:
        """Await an accepted job's completion event, or return an inline result."""
        if result.get("status") != "accepted":
            return result
        assert self.provider is not None
        while True:
            event = await asyncio.wait_for(self.provider.events.get(), 2)
            if event.get("job_id") == result["job_id"]:
                return event["result"]


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    root = tmp_path / "ssd"
    root.mkdir()
    source = FakeSource()
    source.books = {
        "b1": book("b1", "De Avond", author="Reve"),
        "b2": book("b2", "De Avond (bewerking)", author="Reve"),
        "b3": book("b3", "Max Havelaar", author="Multatuli"),
    }
    newspaper(
        source,
        "Trouw",
        TODAY,
        [("a1", "Kabinet valt", "Voorpagina"), ("a2", "Opinie: zorg", "Opinie 17"), ("a3", "Sport", "Sport")],
    )
    newspaper(source, "Trouw", date(2026, 11, 15), [("a1", "Ander verhaal", "Voorpagina")])
    source.subscriptions.add(("Trouw", "ekt"))
    return Rig(root, source, FakeNarrator(), FakePlayer(), RecordingHost(), FakeClock(), [])


def latest_trouw(**extra) -> dict:
    return {
        "query": {
            "kind": "newspapers",
            "collection": "editions",
            "unit": "edition",
            "publications": ["Trouw"],
            "format": "ekt",
            "edition": {"mode": "latest"},
            **extra,
        }
    }


def book_query(title: str) -> dict:
    return {"query": {"kind": "books", "collection": "catalogue", "search": {"title": title}}}


# ------------------------------------------------------------------ resolution and consent


async def test_ambiguous_title_returns_frozen_choices_without_any_effect(rig: Rig):
    rig.build()
    result = await rig.call(
        "pl_listen", {"target": book_query("de avond"), "mode": "play", "acquire": {"borrow_if_needed": True}}
    )
    assert result["status"] == "needs_clarification"
    assert result["reason"] == "ambiguous_target"
    assert [row["ordinal"] for row in result["choices"]["items"]] == [1, 2]
    assert not any(call.startswith("lending") for call in rig.source.calls)
    assert "download_book" not in rig.source.calls
    assert rig.player.starts == []


async def test_spoken_ordinal_resolves_against_the_frozen_list_even_after_source_drift(rig: Rig):
    provider = rig.build()
    first = await rig.call("pl_browse", {"action": "show", "target": book_query("de avond")})
    first = await rig.settle(first)
    list_id = first["choices"]["list_id"]
    second_label = first["choices"]["items"][1]["label"]
    rig.source.books = dict(reversed(list(rig.source.books.items())))
    result = await rig.settle(
        await rig.call(
            "pl_listen",
            {"target": {"list_id": list_id, "ordinals": [2]}, "mode": "play", "acquire": {"borrow_if_needed": True}},
        )
    )
    assert result["status"] == "ready", result
    assert provider.reader.current is not None
    assert provider.reader.current.label == second_label


async def test_expired_list_reference_fails_instead_of_searching_again(rig: Rig):
    rig.build()
    shown = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": book_query("avond")}))
    rig.clock.advance(3 * 3600)
    calls_before = list(rig.source.calls)
    result = await rig.call(
        "pl_listen", {"target": {"list_id": shown["choices"]["list_id"], "ordinals": [1]}, "mode": "play"}
    )
    result = await rig.settle(result)
    assert result["status"] == "unavailable"
    assert result["reason"] == "expired_reference"
    assert rig.source.calls == calls_before


async def test_borrowing_requires_an_explicit_grant_before_any_write(rig: Rig):
    rig.build()
    result = await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    assert result["status"] == "needs_clarification"
    assert result["reason"] == "acquisition_required"
    assert result["required_acquisitions"][0]["action"] == "borrow"
    assert not any(call.startswith("lending") for call in rig.source.calls)


async def test_granted_borrow_downloads_whole_book_and_starts_with_committed_effects(rig: Rig):
    provider = rig.build()
    result = await rig.settle(
        await rig.call(
            "pl_listen", {"target": book_query("havelaar"), "mode": "play", "acquire": {"borrow_if_needed": True}}
        )
    )
    assert result["status"] == "ready", result
    kinds = {(e["kind"], e["state"]) for e in result["effects"]}
    assert ("borrow", "committed") in kinds
    assert ("artifact_published", "committed") in kinds
    assert rig.player.playing
    assert provider.reader.current is not None and provider.reader.current.kind == "book"


async def test_unissued_identity_is_rejected_without_a_remote_write(rig: Rig):
    rig.build()
    failed = await rig.settle(
        await rig.call("pl_lending", {"action": "borrow", "target": {"ids": [entity_id(rig.source.books["b3"].key)]}})
    )
    assert failed["status"] == "unavailable"
    assert failed["reason"] == "expired_reference"
    assert not any(call.startswith("lending") for call in rig.source.calls)


async def test_uncertain_borrow_fences_conflicting_work_until_reconcile(rig: Rig):
    rig.build()
    shown = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": book_query("havelaar")}))
    book_id = shown["choices"]["items"][0]["id"]
    rig.source.uncertain.add("borrow")
    failed = await rig.settle(await rig.call("pl_lending", {"action": "borrow", "target": {"ids": [book_id]}}))
    assert failed["error"]["code"] == "outcome_unknown"
    assert failed["effects"][0]["state"] == "unknown"
    operation_id = failed["error"]["operation_id"]
    writes = rig.source.calls.count("lending:borrow")
    fenced = await rig.settle(await rig.call("pl_lending", {"action": "borrow", "target": {"ids": [book_id]}}))
    assert fenced["error"]["code"] == "state_changed"
    assert rig.source.calls.count("lending:borrow") == writes
    reconciled = await rig.settle(await rig.call("pl_lending", {"action": "reconcile", "operation_id": operation_id}))
    assert reconciled["reconciled"][0]["remote_state"] == "borrowed"
    assert rig.source.calls.count("lending:borrow") == writes
    again = await rig.settle(await rig.call("pl_lending", {"action": "borrow", "target": {"ids": [book_id]}}))
    assert again["effects"][0]["detail"] == "already_in_desired_state"


async def test_bulk_return_needs_a_single_use_confirmation_bound_to_the_collection(rig: Rig):
    rig.build()
    shown = await rig.settle(
        await rig.call(
            "pl_browse",
            {"action": "show", "target": {"query": {"kind": "books", "collection": "catalogue", "match": "all", "search": {"title": "avond"}}}},
        )
    )
    ids = [row["id"] for row in shown["choices"]["items"]]
    rig.source.loans |= {rig.source.books["b1"].key, rig.source.books["b2"].key}
    preview = await rig.settle(await rig.call("pl_lending", {"action": "return", "target": {"ids": ids}}))
    assert preview["status"] == "confirmation_required"
    assert preview["count"] == 2
    assert rig.source.loans  # nothing returned yet
    done = await rig.settle(await rig.call("pl_lending", {"confirmation_id": preview["confirmation_id"]}))
    assert done["status"] == "ready", done
    assert not rig.source.loans
    reused = await rig.settle(await rig.call("pl_lending", {"confirmation_id": preview["confirmation_id"]}))
    assert reused["status"] == "unavailable" and reused["reason"] == "expired_reference"


async def test_changed_scope_expires_a_bound_confirmation(rig: Rig):
    rig.build()
    shown = await rig.settle(
        await rig.call(
            "pl_browse",
            {"action": "show", "target": {"query": {"kind": "books", "collection": "catalogue", "match": "all", "search": {"title": "avond"}}}},
        )
    )
    ids = [row["id"] for row in shown["choices"]["items"]]
    preview = await rig.settle(await rig.call("pl_lending", {"action": "borrow", "target": {"ids": ids}}))
    other = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": book_query("havelaar")}))
    await rig.settle(await rig.call("pl_lending", {"action": "borrow", "target": {"ids": [other["choices"]["items"][0]["id"]]}}))
    result = await rig.settle(await rig.call("pl_lending", {"confirmation_id": preview["confirmation_id"]}))
    assert result["status"] == "needs_clarification" and result["reason"] == "state_changed"
    assert rig.source.calls.count("lending:borrow") == 1


class NewspaperNarrator(FakeNarrator):
    @property
    def voices(self) -> tuple[str, ...]:
        return ("Charon", "Kore", "Sulafat")

    @property
    def profiles(self) -> tuple[str, ...]:
        return ("nieuws", "neutral")


@pytest.fixture
def voice_rig(rig: Rig) -> Rig:
    rig.narrator = NewspaperNarrator()
    return rig


# ------------------------------------------------------------------ newspapers


@pytest.mark.parametrize(("tool", "operation"), [
    ("pl_listen", {"mode": "play", "acquire": {"subscribe_if_needed": True}}),
    ("pl_library", {"action": "prepare", "acquire": {"subscribe_if_needed": True}}),
    ("pl_library", {"action": "refresh"}),
    ("pl_library", {"action": "estimate"}),
])
async def test_reserved_assistant_voice_is_refused_before_source_or_paid_effects(
    voice_rig: Rig, tool: str, operation: dict,
):
    rig = voice_rig
    provider = rig.build()
    provider.config = replace(provider.config, reserved_voice="Charon")
    rig.source.subscriptions.clear()
    result = await rig.settle(await rig.call(tool, {
        **operation, "target": latest_trouw(),
        "narration": {"kind": "tts", "voice_id": "Charon"},
    }))
    assert result["status"] == "unavailable" and result["reason"] == "reserved_assistant_voice", result
    assert result["voice_id"] == "Charon"
    assert result["effects"] == []
    assert rig.source.calls == []
    assert rig.narrator.requests == [] and rig.player.starts == []


@pytest.mark.parametrize("tool", ["pl_listen", "pl_library"])
@pytest.mark.parametrize("voice", [None, "Sulafat"])
async def test_distinct_default_and_explicit_newspaper_voices_reach_narrator(
    voice_rig: Rig, tool: str, voice: str | None,
):
    rig = voice_rig
    rig.build(reserved_voice="Charon", default_profile="neutral")
    args = {"target": latest_trouw(), **({"mode": "play"} if tool == "pl_listen" else {"action": "prepare"})}
    if voice is not None:
        args["narration"] = {"kind": "tts", "voice_id": voice}
    result = await rig.settle(await rig.call(tool, args))
    assert result["status"] == "ready", result
    assert rig.narrator.requests
    assert all(request.voice_id == (voice or "Kore") for request in rig.narrator.requests)
    assert all(request.profile_id == "neutral" for request in rig.narrator.requests)
    assert rig.player.playing is (tool == "pl_listen")


async def test_reserved_implicit_default_refuses_acquisition_and_synthesis(voice_rig: Rig):
    rig = voice_rig
    rig.build(reserved_voice="Charon", default_voice="Charon")
    rig.source.subscriptions.clear()
    result = await rig.settle(await rig.call("pl_listen", {
        "target": latest_trouw(), "mode": "play", "acquire": {"subscribe_if_needed": True},
    }))
    assert result["status"] == "unavailable" and result["reason"] == "reserved_assistant_voice", result
    assert result["effects"] == []
    assert not any(call.startswith(("access:", "lending:", "text:")) for call in rig.source.calls)
    assert rig.narrator.requests == [] and rig.player.starts == []


@pytest.mark.parametrize("mode", ["play", "append"])
async def test_restored_reserved_newspaper_current_or_queue_cannot_resume_or_change_history(
    voice_rig: Rig, mode: str,
):
    rig = voice_rig
    legacy = rig.build(default_voice="Charon")
    await rig.settle(await rig.call("pl_library", {"action": "prepare", "target": latest_trouw()}))
    started = await rig.settle(await rig.call("pl_listen", {"mode": mode, "target": latest_trouw()}))
    assert started["status"] == "ready", started
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    if mode == "play":
        rig.player.tick(3.0)
        await rig.call("pl_control", {"command": "pause"})
    await legacy.close()
    rig.player = FakePlayer()
    restored = rig.build(reserved_voice="Charon")
    history_before = restored.history.records()
    artifacts_before = restored.artifacts.records()
    calls_before = list(rig.source.calls)
    requests_before = list(rig.narrator.requests)
    result = await rig.call("pl_control", {"command": "resume"})
    assert result["status"] == "unavailable" and result["reason"] == "reserved_assistant_voice", result
    assert rig.player.starts == [] and not rig.player.playing
    assert restored.history.records() == history_before
    assert restored.artifacts.records() == artifacts_before
    assert rig.source.calls == calls_before and rig.narrator.requests == requests_before


@pytest.mark.parametrize("tool", ["pl_listen", "pl_library"])
async def test_exact_cached_reserved_newspaper_voice_cannot_override_new_host_default(
    voice_rig: Rig, tool: str,
):
    rig = voice_rig
    legacy = rig.build(default_voice="Charon")
    prepared = await rig.settle(await rig.call("pl_library", {
        "action": "prepare", "target": latest_trouw(),
    }))
    artifact_id = prepared["items"][0]["artifact"]["artifact_id"]
    await legacy.close()
    provider = rig.build(reserved_voice="Charon")
    before = list(rig.source.calls)
    requests = list(rig.narrator.requests)
    artifacts = provider.artifacts.records()
    result = await rig.settle(await rig.call(tool, {
        "target": {"ids": [artifact_id]}, "access": "local_only",
        **({"mode": "play"} if tool == "pl_listen" else {"action": "prepare"}),
    }))
    assert result["status"] == "unavailable" and result["reason"] == "reserved_assistant_voice", result
    assert provider.artifacts.records() == artifacts
    assert provider.history.records() == []
    assert rig.source.calls == before and rig.narrator.requests == requests
    assert not rig.player.playing


async def test_new_default_newspaper_listen_keeps_old_reserved_artifact_and_separates_rendition(voice_rig: Rig):
    rig = voice_rig
    provider = rig.build(default_voice="Charon")
    prepared = await rig.settle(await rig.call("pl_library", {
        "action": "prepare", "target": latest_trouw(),
    }))
    original = prepared["items"][0]["artifact"]["artifact_id"]
    provider.config = replace(provider.config, default_voice="Kore", reserved_voice="Charon")
    result = await rig.settle(await rig.call("pl_listen", {
        "target": latest_trouw(), "mode": "play", "position": {"kind": "start"},
    }))
    assert result["status"] == "ready", result
    current = provider.reader.current
    assert current is not None and current.artifact_id != original
    assert rig.player.starts[-1][0] == current.artifact_id
    assert rig.narrator.requests[-1].voice_id == "Kore"
    old = provider.artifacts.get(original)
    new = provider.artifacts.get(current.artifact_id)
    assert old is not None and "|Charon|" in old.narration
    assert new is not None and "|Kore|" in new.narration


async def test_reserved_synthetic_voice_does_not_restrict_recorded_book_narrators(voice_rig: Rig):
    rig = voice_rig
    provider = rig.build(reserved_voice="Charon", default_voice="Charon")
    rig.source.loans.add(rig.source.books["b3"].key)
    result = await rig.settle(await rig.call("pl_listen", {
        "target": book_query("havelaar"), "mode": "play", "narration": {"kind": "recorded"},
    }))
    assert result["status"] == "ready", result
    assert rig.player.playing and rig.narrator.requests == []
    assert provider.reader.current.narration == {"kind": "recorded"}


@pytest.mark.parametrize("tool", ["pl_listen", "pl_library"])
@pytest.mark.parametrize(("publication", "expected_voice"), [("Trouw", "Kore"), ("NRC", "Sulafat")])
async def test_canonical_newspaper_publication_selects_its_own_fixed_voice(
    voice_rig: Rig, tool: str, publication: str, expected_voice: str,
):
    rig = voice_rig
    newspaper(rig.source, "NRC", TODAY, [("n1", "NRC-bericht", "Voorpagina")])
    rig.source.subscriptions.add(("NRC", "ekt"))
    rig.build(reserved_voice="Charon", publication_voices={"Trouw": "Kore", "NRC": "Sulafat"})
    result = await rig.settle(await rig.call(tool, {
        "target": latest_trouw(publications=[publication]),
        **({"mode": "play"} if tool == "pl_listen" else {"action": "prepare"}),
    }))
    assert result["status"] == "ready", result
    assert rig.narrator.requests
    assert all(request.voice_id == expected_voice for request in rig.narrator.requests)
    assert all(request.article.parts[0] == publication for request in rig.narrator.requests)


async def test_mixed_newspaper_selection_narrates_and_plays_each_publication_in_its_own_voice(voice_rig: Rig):
    rig = voice_rig
    newspaper(rig.source, "NRC", TODAY, [("n1", "NRC-bericht", "Voorpagina")])
    rig.source.subscriptions.add(("NRC", "ekt"))
    provider = rig.build(reserved_voice="Charon", publication_voices={"Trouw": "Kore", "NRC": "Sulafat"})
    target = latest_trouw(
        publications=["Trouw", "NRC"], unit="article", match="all",
        filters={"groups": [{"label": "Voorpagina", "match": "exact"}]},
    )
    prepared = await rig.settle(await rig.call("pl_library", {"target": target, "action": "prepare"}))
    assert prepared["status"] == "ready", prepared
    assert {(request.article.parts[0], request.voice_id) for request in rig.narrator.requests} == {
        ("Trouw", "Kore"), ("NRC", "Sulafat"),
    }
    result = await rig.settle(await rig.call("pl_listen", {"target": target, "mode": "play"}))
    assert result["status"] == "ready", result
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    first = provider.reader.current
    assert first is not None
    rig.player.finish()
    second = provider.reader.current
    assert second is not None and second.identity.publication != first.identity.publication
    assert rig.player.playing
    assert "|Kore|" in (first.identity.narration if first.identity.publication == "Trouw" else second.identity.narration)
    assert "|Sulafat|" in (first.identity.narration if first.identity.publication == "NRC" else second.identity.narration)


@pytest.mark.parametrize("tool", ["pl_listen", "pl_library"])
async def test_one_explicit_voice_cannot_override_a_mixed_newspaper_publication_policy(voice_rig: Rig, tool: str):
    rig = voice_rig
    newspaper(rig.source, "NRC", TODAY, [("n1", "NRC-bericht", "Voorpagina")])
    rig.source.subscriptions.clear()
    rig.build(reserved_voice="Charon", publication_voices={"Trouw": "Kore", "NRC": "Sulafat"})
    result = await rig.settle(await rig.call(tool, {
        "target": latest_trouw(publications=["Trouw", "NRC"], match="all"),
        "narration": {"kind": "tts", "voice_id": "Kore"},
        "acquire": {"subscribe_if_needed": True},
        **({"mode": "play"} if tool == "pl_listen" else {"action": "prepare"}),
    }))
    assert result["status"] == "unavailable" and result["reason"] == "publication_voice_mismatch", result
    assert result["publication"] == "NRC" and result["required_voice_id"] == "Sulafat"
    assert result["effects"] == []
    assert not any(call.startswith(("access:", "lending:", "text:")) for call in rig.source.calls)
    assert rig.narrator.requests == [] and rig.player.starts == []


async def test_unmapped_canonical_publication_is_not_silently_narrated_with_default_voice(voice_rig: Rig):
    rig = voice_rig
    newspaper(rig.source, "Dagblad", TODAY, [("d1", "Ander bericht", "Voorpagina")])
    rig.build(reserved_voice="Charon", publication_voices={"Trouw": "Kore", "NRC": "Sulafat"})
    result = await rig.settle(await rig.call("pl_listen", {
        "target": latest_trouw(publications=["Dagblad"]), "mode": "play",
    }))
    assert result["status"] == "unavailable" and result["reason"] == "publication_voice_required", result
    assert result["publication"] == "Dagblad"
    assert result["effects"] == [] and rig.narrator.requests == [] and rig.player.starts == []


@pytest.mark.parametrize("mode", ["play", "append"])
async def test_restored_old_nrc_kore_narration_cannot_resume_or_change_progress(voice_rig: Rig, mode: str):
    rig = voice_rig
    newspaper(rig.source, "NRC", TODAY, [("n1", "NRC-bericht", "Voorpagina")])
    rig.source.subscriptions.add(("NRC", "ekt"))
    legacy = rig.build()
    target = latest_trouw(publications=["NRC"])
    prepared = await rig.settle(await rig.call("pl_library", {"target": target, "action": "prepare"}))
    artifact_id = prepared["items"][0]["artifact"]["artifact_id"]
    await rig.settle(await rig.call("pl_listen", {"target": target, "mode": mode}))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    if mode == "play":
        rig.player.tick(3.0)
        await rig.call("pl_control", {"command": "pause"})
    await legacy.close()
    rig.player = FakePlayer()
    restored = rig.build(reserved_voice="Charon", publication_voices={"Trouw": "Kore", "NRC": "Sulafat"})
    history_before = restored.history.records()
    artifacts_before = restored.artifacts.records()
    calls_before, requests_before = list(rig.source.calls), list(rig.narrator.requests)
    result = await rig.call("pl_control", {"command": "resume"})
    assert result["status"] == "unavailable" and result["reason"] == "publication_voice_mismatch", result
    pinned = await rig.settle(await rig.call("pl_listen", {
        "target": {"ids": [artifact_id]}, "mode": "play", "access": "local_only",
    }))
    assert pinned["status"] == "unavailable" and pinned["reason"] == "publication_voice_mismatch", pinned
    assert restored.history.records() == history_before
    assert restored.artifacts.records() == artifacts_before
    assert rig.source.calls == calls_before and rig.narrator.requests == requests_before
    assert rig.player.starts == [] and not rig.player.playing
    fresh = await rig.settle(await rig.call("pl_listen", {
        "target": target, "mode": "play", "position": {"kind": "start"},
    }))
    assert fresh["status"] == "ready", fresh
    assert rig.narrator.requests[-1].voice_id == "Sulafat"
    assert rig.player.starts[-1][0] != artifact_id and restored.artifacts.get(artifact_id) is not None


@pytest.mark.parametrize(("publication", "legacy_voice", "reason"), [
    ("Trouw", "Charon", "reserved_assistant_voice"),
    ("NRC", "Kore", "publication_voice_mismatch"),
])
@pytest.mark.parametrize("mode", ["play", "append"])
async def test_production_host_refuses_restored_wrong_voice_before_deferral_and_teardown(
    voice_rig: Rig, publication: str, legacy_voice: str, reason: str, mode: str,
):
    rig = voice_rig
    newspaper(rig.source, "NRC", TODAY, [("n1", "NRC-bericht", "Voorpagina")])
    rig.source.subscriptions.add(("NRC", "ekt"))
    legacy = rig.build(default_voice=legacy_voice)
    target = latest_trouw(publications=[publication])
    await rig.settle(await rig.call("pl_library", {"target": target, "action": "prepare"}))
    await rig.settle(await rig.call("pl_listen", {"target": target, "mode": mode}))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await legacy.close()
    rig.player = FakePlayer()
    host = ContentHost()
    restored = rig.build(
        reserved_voice="Charon", publication_voices={"Trouw": "Kore", "NRC": "Sulafat"},
        host=ProviderHostAdapter(host),
    )
    for player in restored.content_players(ContentUnavailable):
        host.register(player)
    history_before, artifacts_before = restored.history.records(), restored.artifacts.records()
    calls_before, requests_before = list(rig.source.calls), list(rig.narrator.requests)
    plan_before = await rig.call("pl_status", {"include": ["playback", "queue"]})
    activation = host.begin_activation()
    result = await rig.call("pl_control", {"command": "resume"}, activation=activation)
    teardown = host.end_activation(activation)
    assert result["status"] == "unavailable" and result["reason"] == reason, result
    assert teardown is None and host.activation is None
    assert rig.player.starts == [] and not rig.player.playing
    after = await rig.call("pl_status", {"include": ["playback", "queue"]})
    assert after["queue"] == plan_before["queue"]
    assert after["playback"] == plan_before["playback"]
    assert restored.history.records() == history_before and restored.artifacts.records() == artifacts_before
    assert rig.source.calls == calls_before and rig.narrator.requests == requests_before


@pytest.mark.parametrize("change", ["publication_policy", "revocation"])
async def test_production_host_reports_known_refusal_at_actual_resume_without_escaping_teardown(
    voice_rig: Rig, change: str,
):
    rig = voice_rig
    legacy = rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    rig.player.tick(3.0)
    await rig.call("pl_control", {"command": "pause"})
    await legacy.close()
    rig.player = FakePlayer()
    host = ContentHost()
    restored = rig.build(
        reserved_voice="Charon", publication_voices={"Trouw": "Kore", "NRC": "Sulafat"},
        host=ProviderHostAdapter(host),
    )
    for player in restored.content_players(ContentUnavailable):
        host.register(player)
    activation = host.begin_activation()
    result = await rig.call("pl_control", {"command": "resume"}, activation=activation)
    assert result["status"] == "ready" and result["start"] == "deferred", result
    assert rig.player.starts == [] and not rig.player.playing
    if change == "publication_policy":
        restored.config = replace(
            restored.config, publication_voices={"Trouw": "Sulafat", "NRC": "Sulafat"},
        )
    else:
        revoked = await rig.settle(await rig.call("pl_lending", {
            "action": "unsubscribe", "target": {"query": {
                "kind": "newspapers", "collection": "subscriptions", "unit": "publication",
                "publications": ["Trouw"], "format": "ekt",
            }},
        }))
        assert revoked["status"] == "ready", revoked
    history_before, artifacts_before = restored.history.records(), restored.artifacts.records()
    calls_before, requests_before = list(rig.source.calls), list(rig.narrator.requests)
    assert host.end_activation(activation) is StartOutcome.FAILED
    assert host.activation is None and host.background()
    assert rig.player.starts == [] and not rig.player.playing
    assert restored.history.records() == history_before and restored.artifacts.records() == artifacts_before
    assert rig.source.calls == calls_before and rig.narrator.requests == requests_before


async def test_latest_trouw_plays_only_after_its_first_article_audio_is_complete(rig: Rig):
    provider = rig.build()
    result = await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    assert result["status"] == "ready", result
    assert rig.player.playing
    current = provider.reader.current
    assert current is not None and current.label == "Kabinet valt"
    assert current.identity.edition_date == TODAY.isoformat()
    assert rig.narrator.requests[0].article.parts[2] == f"Trouw-{TODAY.isoformat()}"


async def test_tts_generation_without_host_policy_returns_policy_required(rig: Rig):
    rig.build(tts=False)
    result = await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    assert result["status"] == "unavailable" and result["reason"] == "policy_required"
    assert rig.narrator.requests == []


async def test_failed_discovery_is_availability_unknown_and_absent_edition_is_edition_absent(rig: Rig):
    rig.build()
    rig.source.failing_discovery.add("Trouw")
    failed = await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    assert failed["reason"] == "availability_unknown"
    rig.source.failing_discovery.clear()
    exact = latest_trouw()
    exact["query"]["edition"] = {"mode": "exact", "dates": ["2026-11-10"]}
    absent = await rig.settle(await rig.call("pl_listen", {"target": exact, "mode": "play"}))
    assert absent["reason"] == "edition_absent"
    assert rig.player.starts == []


async def test_today_resolves_in_amsterdam_not_utc(rig: Rig):
    rig.clock.base = rig.clock.base.replace(hour=23, minute=30, day=15)  # 00:30 on the 16th in NL
    rig.build()
    target = latest_trouw()
    target["query"]["edition"] = {"mode": "today"}
    result = await rig.settle(await rig.call("pl_listen", {"target": target, "mode": "play"}))
    assert result["status"] == "ready", result
    assert rig.provider.reader.current.identity.edition_date == "2026-11-16"


async def test_same_fragment_id_on_two_days_has_distinct_identities(rig: Rig):
    rig.build()
    today = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": latest_trouw(), "view": "articles"}))
    target = latest_trouw()
    target["query"]["edition"] = {"mode": "exact", "dates": ["2026-11-15"]}
    yesterday = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": target, "view": "articles"}))
    assert today["choices"]["items"][0]["id"] != yesterday["choices"]["items"][0]["id"]


async def test_group_prefix_filter_selects_only_matching_articles(rig: Rig):
    rig.build()
    target = latest_trouw(match="all", filters={"groups": [{"label": "Opinie", "match": "prefix"}]})
    target["query"]["unit"] = "article"
    result = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": target}))
    assert [row["label"] for row in result["choices"]["items"]] == ["Opinie: zorg"]
    assert result["coverage"]["membership_complete"] is True


async def test_unsupported_filter_is_reported_not_ignored(rig: Rig):
    rig.build()
    target = latest_trouw(filters={"genres": ["Thriller"]})
    result = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": target}))
    assert result["status"] == "unavailable" and result["reason"] == "unsupported_filter"


async def test_playing_context_is_the_active_article_not_the_edition(rig: Rig):
    provider = rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    playing = provider.reader.current
    assert playing is not None
    marked = await rig.call("pl_history", {"action": "mark", "target": {"context": "playing"}, "state": "completed"})
    assert marked["affected_ids"] == [playing.entity_id]
    assert len(provider.history.records()) == 1


async def test_queued_expired_article_never_starts(rig: Rig):
    provider = rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    # Let look-ahead publish the next article, then cross the seven-day expiry.
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert provider.reader.queue[0].state == "ready"
    rig.clock.advance(8 * 24 * 3600)
    rig.player.finish()
    assert provider.reader.current is not None
    assert provider.reader.current.state == "unavailable"
    assert provider.reader.current.failure == {"reason": "expired"}
    assert len(rig.player.starts) == 1


# ------------------------------------------------------------------ jobs, fencing, idempotency


async def test_slow_listen_returns_accepted_once_and_completes_with_one_event(rig: Rig):
    rig.build(inline=0.01)
    rig.source.download_gate = asyncio.Event()
    rig.source.loans.add(rig.source.books["b3"].key)
    accepted = await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}, call_id="c1")
    assert accepted["status"] == "accepted"
    assert accepted["playing"] is False
    rig.source.download_gate.set()
    event = await asyncio.wait_for(rig.provider.events.get(), 2)
    assert event["kind"] == "pl_job_completed"
    assert event["origin_function_call_id"] == "c1"
    assert event["result"]["status"] == "ready"
    await asyncio.sleep(0.05)
    assert rig.provider.events.empty()


async def test_stop_during_preparation_fences_the_late_start(rig: Rig):
    rig.build(inline=0.01)
    rig.source.download_gate = asyncio.Event()
    rig.source.loans.add(rig.source.books["b3"].key)
    accepted = await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"})
    stopped = await rig.call("pl_control", {"command": "stop"})
    assert stopped["status"] == "ready"
    rig.source.download_gate.set()
    result = await rig.settle(accepted)
    assert rig.player.starts == []
    assert result.get("start") in {None, "stale"} or result.get("reason") == "superseded"


async def test_pause_during_preparation_inhibits_autoplay_until_explicit_resume(rig: Rig):
    provider = rig.build(inline=0.01)
    rig.source.download_gate = asyncio.Event()
    rig.source.loans.add(rig.source.books["b3"].key)
    accepted = await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"})
    await rig.call("pl_control", {"command": "pause"})
    rig.source.download_gate.set()
    result = await rig.settle(accepted)
    assert result["start"] == "inhibited"
    assert rig.player.starts == []
    resumed = await rig.call("pl_control", {"command": "resume"})
    assert resumed["status"] == "ready", resumed
    assert rig.player.playing
    assert provider.reader.current is not None


async def test_superseding_play_fences_the_first_request(rig: Rig):
    rig.build(inline=0.01)
    rig.source.download_gate = asyncio.Event()
    rig.source.loans.add(rig.source.books["b3"].key)
    first = await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"})
    second = await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    assert second["status"] == "ready"
    rig.source.download_gate.set()
    late = await rig.settle(first)
    assert late.get("reason") == "superseded" or late.get("start") == "stale"
    assert rig.provider.reader.current.kind == "newspaper"


async def test_deferred_host_start_runs_only_when_the_conversation_closes(rig: Rig):
    rig.host.defer = True
    rig.build()
    result = await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    assert result["start"] == "deferred"
    assert not rig.player.playing
    rig.host.close_conversation()
    assert rig.player.playing


async def test_redelivered_invocation_returns_the_original_response_without_new_writes(rig: Rig):
    rig.build()
    shown = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": book_query("havelaar")}))
    args = {"action": "borrow", "target": {"ids": [shown["choices"]["items"][0]["id"]]}}
    first = await rig.call("pl_lending", args, invocation_id="inv-9")
    again = await rig.call("pl_lending", args, invocation_id="inv-9")
    assert again == first
    assert rig.source.calls.count("lending:borrow") == 1
    conflict = await rig.call("pl_lending", {**args, "expected_collection_revision": 0}, invocation_id="inv-9")
    assert conflict["error"]["code"] == "invalid_arguments"


# ------------------------------------------------------------------ local tools


async def test_control_status_and_history_never_touch_the_source(rig: Rig):
    rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    before = list(rig.source.calls)
    await rig.call("pl_control", {"command": "seek", "relative_seconds": 5})
    await rig.call("pl_control", {"command": "settings", "speed_delta": 0.25, "volume_delta": -0.1})
    await rig.call("pl_status", {"include": ["playback", "queue", "jobs", "storage", "capabilities"]})
    await rig.call("pl_history", {"action": "show"})
    status = await rig.call("pl_status", {"target": latest_trouw()})
    assert status["status"] == "unavailable" and status["reason"] == "network_required"
    assert rig.source.calls == before


async def test_pause_with_stale_revision_still_silences_but_seek_does_nothing(rig: Rig):
    rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    stale = await rig.call("pl_control", {"command": "seek", "relative_seconds": 5, "expected_playback_revision": 0})
    assert stale["status"] == "needs_clarification"
    assert rig.player.seconds == 0.0
    paused = await rig.call("pl_control", {"command": "pause", "expected_playback_revision": 0})
    assert paused["status"] == "ready"
    assert not rig.player.playing


async def test_speed_deltas_clamp_and_report_actual_values(rig: Rig):
    rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play", "speed": 1.9}))
    result = await rig.call("pl_control", {"command": "settings", "speed_delta": 0.5})
    assert result["settings"]["effective"]["speed"] == 2.0
    assert rig.player.speed == 2.0


async def test_book_default_does_not_change_the_playing_newspaper(rig: Rig):
    rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    result = await rig.call("pl_control", {"command": "settings", "speed": 1.5, "scope": "book_default"})
    assert result["settings"]["applied_now"] is False
    assert rig.player.speed == 1.0
    assert rig.provider.history.defaults("book")["speed"] == 1.5


async def test_stop_keeps_the_queue_unless_clear_is_explicit(rig: Rig):
    provider = rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    queued = len(provider.reader.queue)
    assert queued == 2
    await rig.call("pl_control", {"command": "stop"})
    assert len(provider.reader.queue) == queued
    cleared = await rig.call("pl_control", {"command": "stop", "clear_queue": True})
    assert len(cleared["changed_queue_item_ids"]) == queued
    assert provider.reader.queue == []


async def test_append_never_starts_an_idle_player(rig: Rig):
    rig.build()
    result = await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "append"}))
    assert result["status"] == "ready", result
    assert result["queue"]["count"] == 3
    assert rig.player.starts == []


async def test_checkpoints_bound_abrupt_failure_replay_to_five_source_seconds(rig: Rig):
    provider = rig.build()
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    for _ in range(37):
        rig.player.tick(1.0)
    observed = rig.player.seconds
    # Abrupt failure: no close, a fresh provider over the same SSD root.
    rig.player = FakePlayer()
    restored = rig.build()
    current = restored.reader.current
    assert current is not None
    assert observed - 5.0 <= current.start_seconds <= observed
    assert not rig.player.playing  # restore is always paused
    assert restored.reader.state_label() == "paused"
    _ = provider


async def test_not_completed_preserves_position_while_unheard_clears_it(rig: Rig):
    provider = rig.build()
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    for _ in range(12):
        rig.player.tick(1.0)
    await rig.call("pl_control", {"command": "pause"})
    book_id = provider.reader.current.entity_id
    await rig.call("pl_history", {"action": "mark", "target": {"ids": [book_id]}, "state": "completed"})
    await rig.call("pl_history", {"action": "mark", "target": {"ids": [book_id]}, "state": "not_completed"})
    record = provider.history.get(book_id)
    assert record.completion == "partial" and record.seconds == pytest.approx(12.0)
    await rig.call("pl_history", {"action": "mark", "target": {"ids": [book_id]}, "state": "unheard"})
    assert provider.history.get(book_id) is None or provider.history.get(book_id).seconds is None
    corrections = provider.history.corrections(book_id)
    assert corrections and all(c["provenance"]["operation_id"] for c in corrections)


async def test_history_snapshots_are_published_with_strictly_increasing_revisions(rig: Rig):
    rig.build()
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    for _ in range(10):
        rig.player.tick(1.0)
    await rig.call("pl_control", {"command": "pause"})
    revisions = [snapshot.revision for snapshot in rig.snapshots]
    assert revisions and revisions == sorted(set(revisions))


async def test_bookmark_by_unique_name_survives_restart_and_duplicates_clarify(rig: Rig):
    provider = rig.build()
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    rig.player.tick(3.0)
    saved = await rig.call("pl_history", {"action": "bookmark", "target": {"context": "playing"}, "name": "Mooi stukje"})
    assert saved["bookmark"]["position"]["seconds"] == pytest.approx(3.0)
    rig.player = FakePlayer()
    rig.build()
    found = await rig.call("pl_history", {"action": "show", "target": {"bookmark_name": "mooi stukje"}, "view": "bookmarks"})
    assert found["bookmarks"]["total"] == 1
    await rig.call("pl_history", {"action": "bookmark", "target": {"ids": [provider.reader.current.entity_id]}, "name": "Mooi stukje"})
    duplicate = await rig.call("pl_history", {"action": "delete_bookmark", "target": {"bookmark_name": "Mooi stukje"}})
    assert duplicate["status"] == "needs_clarification"


async def test_deleting_the_playing_copy_conflicts_and_broad_delete_needs_confirmation(rig: Rig):
    provider = rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    playing = provider.reader.current
    conflict = await rig.call("pl_library", {"action": "delete", "target": {"context": "playing"}})
    assert conflict["status"] == "unavailable" and conflict["reason"] == "in_use"
    await rig.call("pl_control", {"command": "stop", "clear_queue": True})
    provider.reader.current = None
    preview = await rig.call("pl_library", {"action": "delete", "target": {"ids": [playing.entity_id]}})
    assert preview["status"] == "confirmation_required"  # text + audio copies
    done = await rig.call("pl_library", {"confirmation_id": preview["confirmation_id"]})
    assert all(e["state"] == "committed" for e in done["effects"])
    assert provider.history.get(playing.entity_id) is not None  # history untouched


async def test_book_preparation_counts_staged_bytes_against_the_configured_cap(rig: Rig):
    provider = rig.build(cap_bytes=1000)
    rig.source.loans.add(rig.source.books["b3"].key)
    result = await rig.settle(await rig.call(
        "pl_library", {"action": "prepare", "target": book_query("havelaar")}
    ))
    assert result["status"] == "partial"
    assert result["items"][0]["failure"]["code"] == "storage_error"
    assert result["items"][0]["failure"]["reason"] == "no_space"
    assert provider.artifacts.records() == []
    assert rig.player.starts == []


async def test_exact_artifact_target_preserves_rendition_and_source_author_after_refresh(rig: Rig):
    provider = rig.build()
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    original = provider.reader.current.artifact_id
    refreshed = await rig.settle(await rig.call(
        "pl_library", {"action": "refresh", "target": {"context": "playing"}}
    ))
    assert refreshed["items"][0]["artifact"]["artifact_id"] != original
    result = await rig.settle(await rig.call(
        "pl_listen", {"target": {"ids": [original]}, "mode": "play", "access": "local_only"}
    ))
    assert result["status"] == "ready"
    assert provider.reader.current.artifact_id == original
    assert rig.player.starts[-1][0] == original
    assert provider.reader.current.identity.author == "Multatuli"


async def test_chapter_playback_is_bounded_and_does_not_complete_the_whole_book(rig: Rig):
    provider = rig.build()
    book = rig.source.books["b3"]
    rig.source.loans.add(book.key)
    node = SourceEntity(
        SourceKey("node", (*book.key.parts, "chapter-two")), "Hoofdstuk 2",
        {"kind": "chapter", "start_seconds": 300.0, "end_seconds": 400.0}, parent=book.key,
    )
    rig.source.book_nodes[book.key] = (node,)
    shown = await rig.settle(await rig.call(
        "pl_browse", {"action": "show", "target": book_query("havelaar"), "view": "contents"}
    ))
    result = await rig.settle(await rig.call(
        "pl_listen", {"mode": "play", "target": {"ids": [shown["choices"]["items"][0]["id"]]}}
    ))
    assert result["status"] == "ready", result
    assert rig.player.media.end_seconds == 400.0
    assert rig.player.seconds == 300.0
    rig.player.finish()
    assert provider.history.get(entity_id(node.key)).seconds == 400.0
    assert provider.history.get(entity_id(node.key)).completion == "completed"
    assert provider.history.get(entity_id(book.key)) is None


async def test_history_snapshot_retains_source_author_and_correction_provenance(rig: Rig):
    provider = rig.build()
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    await rig.call("pl_history", {"action": "mark", "target": {"context": "playing"}, "state": "completed"},
                   call_id="correction-call")
    row = rig.snapshots[-1].progress[0]
    assert row["identity"]["author"] == "Multatuli"
    assert row["identity"]["source_version"] == "daisy-1"
    assert row["correction_id"].startswith("cor_")
    assert row["correction_provenance"]["call_id"] == "correction-call"
    assert provider.history.get(row["identity"]["entity_id"]).identity.author == "Multatuli"


async def test_full_body_with_evidence_is_not_ranked_away_and_obeys_each_text_budget(rig: Rig):
    rig.build()
    article_key = next(k for k in rig.source.texts if k.parts[2].endswith(str(TODAY)))
    text = rig.source.texts[article_key]
    body = "Lang artikel zonder zoekwoord. " * 100
    rig.source.texts[article_key] = replace(text, blocks=(text.blocks[0], TextBlock("b2", "body", body)))
    target = latest_trouw()
    target["query"]["unit"] = "article"
    target["query"]["filters"] = {"text": {"query": "Kabinet", "in": "headlines"}}
    page = await rig.settle(await rig.call("pl_inspect", {
        "target": target, "include": ["body", "evidence"], "question": "Kabinet",
        "max_chars": 1000,
    }))
    chunks = []
    for _ in range(10):
        assert sum(len(b["text"]) for b in page["blocks"]) <= 1000
        chunks.extend(b["text"] for b in page["blocks"] if b["kind"] == "body")
        if page["next_cursor"] is None:
            break
        page = await rig.call("pl_inspect", {"cursor": page["next_cursor"], "max_chars": 1000})
    assert "".join(chunks) == body
    assert page["text_coverage"]["complete"] is True


async def test_expired_playing_article_finishes_then_is_evicted_without_erasing_history(rig: Rig):
    provider = rig.build()
    await rig.settle(await rig.call(
        "pl_listen", {"target": latest_trouw(), "mode": "play", "after_item": "stop"}
    ))
    current = provider.reader.current
    artifact_id = current.artifact_id
    rig.clock.advance(8 * 24 * 3600)
    assert rig.player.playing
    rig.player.finish()
    assert provider.artifacts.get(artifact_id) is None
    assert provider.history.get(current.entity_id).completion == "completed"


async def test_paused_expired_article_cannot_resume_its_old_player_copy(rig: Rig):
    rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    await rig.call("pl_control", {"command": "pause"})
    rig.clock.advance(8 * 24 * 3600)
    result = await rig.call("pl_control", {"command": "resume"})
    assert result["status"] == "unavailable" and result["reason"] == "not_offline_ready"
    assert not rig.player.playing


async def test_bulk_acquisition_confirmation_expires_when_a_scoped_remote_state_changes(rig: Rig):
    rig.build()
    target = book_query("avond")
    target["query"]["match"] = "all"
    preview = await rig.settle(await rig.call("pl_library", {
        "action": "prepare", "target": target, "acquire": {"borrow_if_needed": True},
    }))
    assert preview["status"] == "confirmation_required"
    rig.source.loans.add(rig.source.books["b1"].key)
    result = await rig.settle(await rig.call("pl_library", {"confirmation_id": preview["confirmation_id"]}))
    assert result["status"] == "needs_clarification" and result["reason"] == "state_changed"
    assert not any(c.startswith("lending:") for c in rig.source.calls)


async def test_cached_book_is_not_a_perpetual_online_loan_authorization(rig: Rig):
    rig.build()
    book = rig.source.books["b3"]
    rig.source.loans.add(book.key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    rig.source.loans.remove(book.key)
    starts = len(rig.player.starts)
    result = await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    assert result["status"] == "needs_clarification" and result["reason"] == "acquisition_required"
    assert len(rig.player.starts) == starts


async def test_local_only_replay_requires_host_offline_access_policy(rig: Rig):
    provider = rig.build(offline=False)
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    artifact = provider.reader.current.artifact_id
    before = list(rig.source.calls)
    starts = len(rig.player.starts)
    result = await rig.settle(await rig.call("pl_listen", {
        "target": {"ids": [artifact]}, "mode": "play", "access": "local_only",
    }))
    assert result["status"] == "unavailable" and result["reason"] == "policy_required"
    assert rig.source.calls == before
    assert len(rig.player.starts) == starts


async def test_new_tts_rendition_does_not_inherit_native_seconds_from_older_audio(rig: Rig):
    provider = rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    rig.player.tick(3.0)
    await rig.call("pl_control", {"command": "pause"})
    current = provider.reader.current
    await rig.settle(await rig.call("pl_library", {
        "action": "refresh", "target": {"ids": [current.entity_id]},
    }))
    result = await rig.settle(await rig.call("pl_listen", {
        "mode": "play", "target": {"ids": [current.entity_id]},
    }))
    assert result["status"] == "unavailable" and result["reason"] == "source_change_position"
    assert not rig.player.playing


async def test_canonical_speech_level_survives_reading_start_and_explicit_level_is_normalized(rig: Rig):
    provider = rig.build()
    provider.apply_preferences(book_speed=1.0, newspaper_speed=1.25, speech_volume=0.4)
    result = await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    assert result["status"] == "ready"
    assert rig.player.volume == 0.4
    assert rig.player.speed == 1.25
    changed = await rig.call("pl_control", {"command": "settings", "volume": 0.6})
    assert changed["settings"]["effective"]["volume"] == 0.6
    assert rig.player.volume == 0.6
    await rig.call("pl_control", {"command": "stop"})
    await rig.settle(await rig.call("pl_listen", {
        "target": {"ids": [provider.reader.current.entity_id]}, "mode": "play",
    }))
    assert rig.player.volume == 0.6


async def test_unavailable_canonical_speed_blocks_borrow_without_claiming_a_stored_value_is_invalid(rig: Rig):
    provider = rig.build()
    provider.apply_preferences(book_speed=None, newspaper_speed=1.0, speech_volume=0.4)
    result = await rig.settle(await rig.call("pl_listen", {
        "target": book_query("havelaar"), "mode": "play", "acquire": {"borrow_if_needed": True},
    }))
    assert result["status"] == "needs_clarification" and result["reason"] == "preference_unavailable"
    assert not any(c.startswith("lending:") for c in rig.source.calls)
    assert provider.reader.current is None


async def test_all_articles_with_unknown_filter_metadata_cannot_silently_omit_members(rig: Rig):
    rig.build()
    edition_key = next(k for k in rig.source.contents if k.parts[2].endswith(str(TODAY)))
    contents = rig.source.contents[edition_key]
    unknown = replace(contents.articles[1], metadata={})
    rig.source.contents[edition_key] = replace(
        contents, articles=(contents.articles[0], unknown, contents.articles[2]),
    )
    target = latest_trouw(match="all", filters={"exclude_item_types": ["colofon"]})
    target["query"]["unit"] = "article"
    result = await rig.settle(await rig.call("pl_listen", {"target": target, "mode": "play"}))
    assert result["status"] == "needs_clarification" and result["reason"] == "partial_selection"
    assert result["coverage"]["unknown"] == 1
    assert rig.player.starts == []


async def test_inspect_playing_context_freezes_before_a_concurrent_skip(rig: Rig):
    provider = rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    original = provider.reader.current.entity_id
    await asyncio.sleep(0)
    inspected, _skipped = await asyncio.gather(
        rig.call("pl_inspect", {"target": {"context": "playing"}, "include": ["body"]}),
        rig.call("pl_control", {"command": "skip"}),
    )
    inspected = await rig.settle(inspected)
    assert inspected["status"] == "ready", inspected
    assert {block["entity_id"] for block in inspected["blocks"]} == {original}


async def test_local_only_plan_lookahead_never_fetches_or_generates_missing_articles(rig: Rig):
    rig.build()
    shown = await rig.settle(await rig.call("pl_browse", {
        "action": "show", "target": latest_trouw(), "view": "articles",
    }))
    await rig.settle(await rig.call("pl_library", {
        "action": "prepare", "target": {"list_id": shown["choices"]["list_id"], "ordinals": [1]},
    }))
    before = list(rig.source.calls)
    generated = len(rig.narrator.requests)
    result = await rig.settle(await rig.call("pl_listen", {
        "mode": "play", "access": "local_only",
        "target": {"list_id": shown["choices"]["list_id"], "ordinals": [1, 2, 3]},
    }))
    assert result["status"] == "ready", result
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert rig.source.calls == before
    assert len(rig.narrator.requests) == generated


async def test_real_source_sample_uses_the_shared_canonical_speech_level(rig: Rig):
    provider = rig.build()
    provider.apply_preferences(book_speed=1.0, newspaper_speed=1.0, speech_volume=0.4)
    rig.source.preview = True
    result = await rig.settle(await rig.call("pl_listen", {
        "mode": "sample", "target": book_query("havelaar"),
    }))
    assert result["status"] == "ready", result
    assert rig.player.volume == 0.4
    assert not any(c.startswith("lending:") for c in rig.source.calls)


@pytest.mark.parametrize("state", ["completed", "unheard"])
async def test_administrator_correction_uses_exact_canonical_history_without_other_effects(rig: Rig, state: str):
    provider = rig.build()
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    rig.player.tick(2.0)
    await rig.call("pl_history", {"action": "bookmark", "target": {"context": "playing"}, "name": "Mijn annotatie"})
    current = provider.reader.current
    before = provider.history.get(current.entity_id)
    bookmarks = provider.history.bookmarks()
    snapshot = provider.progress_snapshot()
    item = next(item for item in snapshot["items"] if item["entity_id"] == current.entity_id)
    assert item["label"] == "Max Havelaar" and item["kind"] == "book"
    assert item["source_version"] == "daisy-1"
    source_calls = list(rig.source.calls)
    starts = list(rig.player.starts)
    assets = provider.artifacts.records()
    result = provider.correct_progress(
        entity_id=current.entity_id, expected_revision=snapshot["revision"], state=state,
    )
    assert result["status"] == "ok"
    assert result["revision"] == snapshot["revision"] + 1
    record = provider.history.get(current.entity_id)
    if state == "unheard":
        assert record is None
    else:
        assert record.completion == "completed"
        assert record.identity == before.identity and record.seconds == before.seconds
    correction = provider.history.corrections(current.entity_id)[-1]
    assert correction["provenance"]["actor"] == "administrator"
    assert correction["provenance"]["tool"] == "pl_history"
    assert correction["provenance"]["operation_id"].startswith("op_")
    assert provider.history.bookmarks() == bookmarks
    assert provider.artifacts.records() == assets
    assert rig.source.calls == source_calls
    assert rig.player.starts == starts and rig.player.playing


async def test_administrator_correction_rejects_stale_revision_unknown_entity_and_unsupported_state(rig: Rig):
    provider = rig.build()
    rig.source.loans.add(rig.source.books["b3"].key)
    await rig.settle(await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"}))
    snapshot = provider.progress_snapshot()
    current = provider.reader.current
    await rig.call("pl_control", {"command": "pause"})
    before = provider.history.snapshot()
    stale = provider.correct_progress(entity_id=current.entity_id, expected_revision=snapshot["revision"], state="unheard")
    unknown = provider.correct_progress(entity_id="https://invalid.example/a", expected_revision=before.revision, state="completed")
    invalid = provider.correct_progress(entity_id=current.entity_id, expected_revision=before.revision, state="not_completed")
    assert stale["status"] == "conflict"
    assert unknown["status"] == invalid["status"] == "unavailable"
    assert provider.history.snapshot().progress == before.progress
    assert provider.history.revision == before.revision
    assert provider.history.corrections(current.entity_id) == []
    assert not rig.player.playing


def test_administrator_progress_snapshot_is_bounded_and_read_only(rig: Rig):
    provider = rig.build()
    identity = provider.history
    from providers.passend_lezen.module.state import Identity
    for index in range(105):
        identity.checkpoint(Identity(f"pl_book_{index}", "book", f"pl_book_{index}", f"Boek {index}",
                                    source_key=(str(index),), source_version="exact"), 1.0)
    revision = identity.revision
    snapshot = provider.progress_snapshot()
    assert snapshot["revision"] == revision
    assert len(snapshot["items"]) == 100
    assert snapshot["total"] == 105 and snapshot["truncated"] is True
    assert identity.revision == revision
    assert rig.source.calls == [] and rig.player.starts == []


async def test_book_default_speed_delta_uses_book_baseline_and_leaves_newspaper_untouched(rig: Rig):
    provider = rig.build()
    provider.apply_preferences(book_speed=1.2, newspaper_speed=0.8, speech_volume=0.4)
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play", "speed": 1.5}))
    result = await rig.call("pl_control", {"command": "settings", "scope": "book_default", "speed_delta": 0.25})
    assert result["settings"]["values"]["speed"] == pytest.approx(1.45)
    assert provider.history.defaults("book")["speed"] == pytest.approx(1.45)
    assert provider.history.defaults("newspaper")["speed"] == 0.8
    assert rig.player.speed == 1.5


async def test_settings_preview_validates_revision_and_computes_without_any_effect(rig: Rig):
    provider = rig.build()
    provider.apply_preferences(book_speed=1.2, newspaper_speed=0.8, speech_volume=0.4)
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    revision = provider.reader.revision
    before = provider.content_snapshot()
    defaults = provider.history.defaults("book")
    sources = list(rig.source.calls)
    result = provider.preview_settings({
        "command": "settings", "scope": "book_default", "speed_delta": 0.25,
        "volume_delta": 0.2, "expected_playback_revision": revision,
    })
    assert result["status"] == "ready"
    assert result["settings"]["values"]["speed"] == pytest.approx(1.45)
    assert result["settings"]["values"]["volume"] == pytest.approx(0.6)
    assert provider.reader.revision == revision
    assert provider.content_snapshot() == before
    assert provider.history.defaults("book") == defaults
    assert rig.player.volume == 0.4 and rig.source.calls == sources
    stale = provider.preview_settings({"command": "settings", "speed": 1.2, "expected_playback_revision": revision - 1})
    invalid = provider.preview_settings({"command": "settings", "volume": 0.4, "unexpected": True})
    assert stale["status"] == "needs_clarification" and stale["reason"] == "state_changed"
    assert invalid["error"]["code"] == "invalid_arguments"
    assert provider.reader.revision == revision


async def test_all_defaults_delta_with_different_baselines_clarifies_before_shared_volume_effect(rig: Rig):
    provider = rig.build()
    provider.apply_preferences(book_speed=1.2, newspaper_speed=0.8, speech_volume=0.4)
    result = await rig.call("pl_control", {
        "command": "settings", "scope": "all_defaults", "speed_delta": 0.25, "volume": 0.6,
    })
    assert result["status"] == "needs_clarification" and result["reason"] == "ambiguous_default_speed"
    assert provider.history.defaults("book")["speed"] == 1.2
    assert provider.history.defaults("newspaper")["speed"] == 0.8
    assert rig.player.volume == 0.4


async def test_identical_preference_refresh_keeps_guarded_playback_revision_valid(rig: Rig):
    provider = rig.build()
    provider.apply_preferences(book_speed=1.2, newspaper_speed=0.8, speech_volume=0.4)
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    revision = provider.reader.revision
    provider.apply_preferences(book_speed=1.2, newspaper_speed=0.8, speech_volume=0.4)
    assert provider.reader.revision == revision
    result = await rig.call("pl_control", {
        "command": "seek", "relative_seconds": 1.0, "expected_playback_revision": revision,
    })
    assert result["status"] == "ready"


@pytest.mark.parametrize(("preference_state", "reason"), [
    ("needs_correction", "unsupported_saved_speed"),
    ("conflict", "preference_conflict"),
    ("unavailable", "preference_unavailable"),
])
async def test_unusable_speed_preference_states_have_honest_distinct_outcomes(rig: Rig, preference_state: str, reason: str):
    provider = rig.build()
    provider.apply_preferences(book_speed=None, newspaper_speed=1.0, speech_volume=0.4,
                               book_speed_state=preference_state)
    result = await rig.settle(await rig.call("pl_listen", {
        "target": book_query("havelaar"), "mode": "play", "acquire": {"borrow_if_needed": True},
    }))
    assert result["status"] == "needs_clarification" and result["reason"] == reason
    assert not any(c.startswith("lending:") for c in rig.source.calls)


async def test_cancelling_dispatched_borrow_preserves_unknown_effect_and_explicit_reconciliation(rig: Rig):
    provider = rig.build(inline=0.01)
    shown = await rig.settle(await rig.call("pl_browse", {"action": "show", "target": book_query("havelaar")}))
    identifier = shown["choices"]["items"][0]["id"]
    rig.source.lending_gate = asyncio.Event()
    rig.source.lending_dispatched = asyncio.Event()
    accepted = await rig.call("pl_lending", {"action": "borrow", "target": {"ids": [identifier]}})
    assert accepted["status"] == "accepted"
    await asyncio.wait_for(rig.source.lending_dispatched.wait(), 1)
    await rig.call("pl_control", {"command": "cancel_job", "job_id": accepted["job_id"]})
    result = await rig.settle(accepted)
    assert result["error"]["code"] == "outcome_unknown"
    assert result["effects"][0]["kind"] == "borrow" and result["effects"][0]["state"] == "unknown"
    writes = rig.source.calls.count("lending:borrow")
    blocked = await rig.settle(await rig.call("pl_lending", {"action": "borrow", "target": {"ids": [identifier]}}))
    assert blocked["error"]["code"] == "state_changed"
    reconciled = await rig.settle(await rig.call("pl_lending", {
        "action": "reconcile", "operation_id": accepted["operation_id"],
    }))
    assert reconciled["status"] == "ready"
    assert reconciled["reconciled"][0]["remote_state"] == "borrowed"
    assert rig.source.calls.count("lending:borrow") == writes == 1
    assert provider.reader.current is None


async def test_job_quota_rejection_preserves_the_existing_deferred_start_ticket(rig: Rig):
    rig.host.defer = True
    provider = rig.build(inline=0.001)
    initial = await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    assert initial["start"] == "deferred"
    retained = provider.content_snapshot()
    rig.source.search_gate = asyncio.Event()
    for _ in range(32):
        admitted = await rig.call("pl_browse", {"action": "show", "target": book_query("havelaar")})
        assert admitted["status"] == "accepted"
    rejected = await rig.call("pl_listen", {"target": book_query("havelaar"), "mode": "play"})
    assert rejected["error"]["code"] == "quota_exceeded"
    assert provider.content_snapshot() == retained
    rig.host.close_conversation()
    assert rig.player.playing
    assert provider.reader.current.label == "Kabinet valt"
    await provider.close()


@pytest.mark.parametrize("kind", ["book", "newspaper"])
async def test_known_remote_revocation_refuses_local_resume_without_a_network_check(rig: Rig, kind: str):
    rig.build()
    if kind == "book":
        rig.source.loans.add(rig.source.books["b3"].key)
        target = book_query("havelaar")
    else:
        target = latest_trouw()
    await rig.settle(await rig.call("pl_listen", {"target": target, "mode": "play"}))
    if kind == "book":
        revoked = await rig.settle(await rig.call("pl_lending", {
            "action": "return", "target": {"context": "playing"},
        }))
    else:
        revoked = await rig.settle(await rig.call("pl_lending", {
            "action": "unsubscribe", "target": {"query": {
                "kind": "newspapers", "collection": "subscriptions", "unit": "publication",
                "publications": ["Trouw"], "format": "ekt",
            }},
        }))
    assert revoked["status"] == "ready", revoked
    await rig.call("pl_control", {"command": "pause"})
    before = list(rig.source.calls)
    result = await rig.call("pl_control", {"command": "resume"})
    assert result["status"] == "unavailable" and result["reason"] == "access_revoked"
    assert rig.source.calls == before
    assert not rig.player.playing


@pytest.mark.parametrize("command", ["skip", "replay", "seek"])
async def test_audible_controls_preserve_activation_and_wait_for_host_commit(rig: Rig, command: str):
    rig.build()
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    rig.player.tick(3.0)
    await rig.call("pl_control", {"command": "pause"})
    await asyncio.sleep(0)
    rig.host.defer = True
    activation = object()
    args = {"command": command}
    if command == "seek":
        args["step"] = {"direction": "next", "unit": "article"}
    result = await rig.call("pl_control", args, activation=activation)
    assert result["status"] == "ready", result
    assert rig.host.activations[-1] is activation
    assert not rig.player.playing
    rig.host.close_conversation()
    assert rig.player.playing


async def test_settings_preview_matches_mixed_owner_control_without_changing_other_kind_navigation(rig: Rig):
    provider = rig.build()
    provider.apply_preferences(book_speed=1.2, newspaper_speed=0.8, speech_volume=0.4)
    await rig.settle(await rig.call("pl_listen", {"target": latest_trouw(), "mode": "play"}))
    args = {"command": "settings", "scope": "book_default", "speed_delta": 0.25,
            "volume": 0.6, "after_item": "stop"}
    preview = provider.preview_settings(args)
    result = await rig.call("pl_control", args)
    assert preview["settings"]["effective"] == result["settings"]["effective"]
    assert result["settings"]["effective"]["speed"] == 0.8
    assert result["settings"]["effective"]["after_item"] == "continue"
    assert result["settings"]["effective"]["volume"] == 0.6


async def test_shared_invocation_conflict_rejects_settings_before_the_trusted_hook(rig: Rig):
    provider = rig.build()
    calls = []

    async def hook(working):
        calls.append(dict(working))

    context = Invocation(invocation_id="shared-status-id")
    status = await provider.call("pl_status", {}, invocation=context, before_settings=hook)
    before_revision = provider.reader.revision
    conflict = await provider.call(
        "pl_control", {"command": "settings", "volume": 0.6},
        invocation=context, before_settings=hook,
    )
    assert status["status"] == "ready"
    assert conflict["error"]["code"] == "invalid_arguments"
    assert calls == [] and rig.player.volume == 1.0
    assert provider.reader.revision == before_revision


async def test_settings_redelivery_normalizes_only_the_working_copy_and_dispatches_once(rig: Rig):
    provider = rig.build()
    calls = []

    async def hook(working):
        calls.append(dict(working))
        working.pop("volume_delta")
        working["volume"] = 0.6

    args = {"command": "settings", "volume_delta": -0.2}
    context = Invocation(invocation_id="normalized-settings-id")
    before_revision = provider.reader.revision
    first = await provider.call("pl_control", args, invocation=context, before_settings=hook)
    again = await provider.call("pl_control", args, invocation=context, before_settings=hook)
    assert first == again
    assert calls == [{"command": "settings", "volume_delta": -0.2}]
    assert args == {"command": "settings", "volume_delta": -0.2}
    assert first["settings"]["values"] == {"volume": 0.6}
    assert rig.player.volume == 0.6
    assert provider.reader.revision == before_revision + 1


async def test_concurrent_settings_redelivery_waits_once_but_conflicting_arguments_refuse_promptly(rig: Rig):
    provider = rig.build()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def hook(working):
        calls.append(dict(working))
        entered.set()
        await release.wait()
        working.pop("volume_delta")
        working["volume"] = 0.6

    args = {"command": "settings", "volume_delta": -0.2}
    context = Invocation(invocation_id="concurrent-settings-id")
    first_task = asyncio.create_task(provider.call(
        "pl_control", args, invocation=context, before_settings=hook,
    ))
    await asyncio.wait_for(entered.wait(), 1)
    duplicate = asyncio.create_task(provider.call(
        "pl_control", args, invocation=context, before_settings=hook,
    ))
    conflict = await asyncio.wait_for(provider.call(
        "pl_control", {"command": "settings", "volume": 0.5},
        invocation=context, before_settings=hook,
    ), 1)
    assert conflict["error"]["code"] == "invalid_arguments"
    release.set()
    first, again = await asyncio.wait_for(asyncio.gather(first_task, duplicate), 1)
    assert first == again and first["status"] == "ready"
    assert len(calls) == 1 and rig.player.volume == 0.6
    assert provider.reader.revision == 1


async def test_settings_hook_refusal_is_cached_without_dispatch_or_caller_argument_mutation(rig: Rig):
    provider = rig.build()
    calls = []

    async def hook(working):
        calls.append(dict(working))
        working["volume"] = 0.6
        return {"status": "partial", "reason": "preference_write_uncertain", "effects": [
            {"kind": "preference", "target_ids": ["speech_volume"], "state": "unknown", "detail": "write_uncertain"},
        ]}

    args = {"command": "settings", "volume": 0.4}
    context = Invocation(invocation_id="refused-settings-id")
    revision = provider.reader.revision
    first = await provider.call("pl_control", args, invocation=context, before_settings=hook)
    again = await provider.call("pl_control", args, invocation=context, before_settings=hook)
    assert first == again and first["status"] == "partial"
    assert first["effects"][0]["state"] == "unknown"
    assert calls == [{"command": "settings", "volume": 0.4}]
    assert args == {"command": "settings", "volume": 0.4}
    assert rig.player.volume == 1.0 and provider.reader.revision == revision


@pytest.mark.parametrize("interruption", ["error", "cancel"])
async def test_interrupted_settings_hook_settles_its_shared_redelivery_reservation(rig: Rig, interruption: str):
    provider = rig.build()
    entered, release = asyncio.Event(), asyncio.Event()

    async def hook(working):
        entered.set()
        await release.wait()
        raise RuntimeError("private hook details")

    args = {"command": "settings", "volume": 0.6}
    context = Invocation(invocation_id="interrupted-hook-id")
    first = asyncio.create_task(provider.call("pl_control", args, invocation=context, before_settings=hook))
    await asyncio.wait_for(entered.wait(), 1)
    duplicate = asyncio.create_task(provider.call("pl_control", args, invocation=context, before_settings=hook))
    await asyncio.sleep(0)
    if interruption == "cancel":
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        replay = await asyncio.wait_for(duplicate, 1)
        assert replay["error"]["code"] == "outcome_unknown"
    else:
        release.set()
        response, replay = await asyncio.wait_for(asyncio.gather(first, duplicate), 1)
        assert response == replay
        assert replay["error"]["code"] == "source_error"
    assert "private hook details" not in str(replay)
    assert rig.player.volume == 1.0 and provider.reader.revision == 0
