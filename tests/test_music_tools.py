"""Music tools against the actual player and ContentHost; no devices/cloud."""
from datetime import UTC, datetime

import pytest
from test_music_player import make_player

from jaapje.content_host import ContentHost, StartOutcome
from jaapje.music.player import MusicPlayer
from jaapje.provenance import CallContext


def context():
    return CallContext(input_at=datetime.now(UTC), run_id="run", session_id="session", turn_id="turn", call_id="call", actor="agent")


def test_all_music_declarations_serialize_as_blocking():
    from google.genai import types

    from jaapje.music.tools import MusicTools
    serialized = types.Tool(function_declarations=MusicTools.declarations()).model_dump(mode="json", exclude_none=True)
    assert len(serialized["function_declarations"]) == 6
    assert {item["behavior"] for item in serialized["function_declarations"]} == {"BLOCKING"}


def test_declarations_match_handlers_and_play_defers_until_host_closure(tmp_path):
    from jaapje.music.resolve import Resolved
    from jaapje.music.tools import MusicTools
    player, output, selection, recency, catalog, _ = make_player(tmp_path, MusicPlayer)
    host = ContentHost()
    tools = MusicTools(player, lambda: catalog, recency, host, activation_for=lambda _: host.activation, resolver=lambda *_: Resolved(selection))
    assert set(tools.handlers()) == {d.name for d in tools.declarations()}
    activation = host.begin_activation()
    result = tools.handlers()["music_play"]({"query": "Album"}, context())
    assert result["status"] == "deferred"
    assert result["suppress_acknowledgment"] is True
    assert not player.is_playing()
    assert recency.snapshot() == {}
    assert host.end_activation(activation) is StartOutcome.STARTED
    assert player.is_playing()
    output.pull(100)
    player.close()


def test_model_volume_only_cannot_resume_but_trusted_same_activation_can(tmp_path):
    from jaapje.music.tools import MusicTools
    player, _, selection, recency, catalog, _ = make_player(tmp_path, MusicPlayer)
    host = ContentHost()
    trusted = False
    tools = MusicTools(player, lambda: catalog, recency, host, activation_for=lambda _: host.activation, volume_only=lambda _: trusted)
    player.replace(selection)
    player.resume()
    activation = host.begin_activation()
    result = tools.handlers()["music_volume"]({"direction": "up", "volume_only": True}, context())
    assert result["status"] == "invalid_input"
    host.end_activation(activation)
    assert not player.is_playing()
    player.resume()
    activation = host.begin_activation()
    trusted = True
    tools.handlers()["music_volume"]({"direction": "down"}, context())
    assert not player.is_playing()
    assert host.end_activation(activation) is StartOutcome.STARTED
    assert player.is_playing()
    player.close()


def test_browse_choice_windows_are_stable_and_near_match_requires_consent(tmp_path):
    from jaapje.music.resolve import Candidate, CandidateKind, ChoiceList, ChoicePurpose, Choices
    from jaapje.music.tools import MusicTools
    player, _, _, recency, catalog, _ = make_player(tmp_path, MusicPlayer)
    host = ContentHost()
    candidates = tuple(Candidate(CandidateKind.TRACK, f"trk_{n}", f"Track {n}") for n in range(1, 5))
    choices = Choices(ChoiceList(ChoicePurpose.NEAR_MATCHES, candidates, 0, 1))
    catalog.version = 1
    tools = MusicTools(player, lambda: catalog, recency, host, activation_for=lambda _: host.activation, resolver=lambda *_: choices)
    host.begin_activation()
    response = tools.handlers()["music_play"]({"query": "Trak"}, context())
    assert response["status"] == "choices"
    assert len(response["choices"]) == 3
    original = response["list_id"]
    next_window = tools.handlers()["music_find"]({"more": True, "list_id": original}, context())
    assert next_window["choices"] == [{"ordinal": 1, "label": "Track 4"}]
    denied = tools.handlers()["music_play"]({"list_id": original, "ordinal": 1}, context())
    assert denied["status"] == "invalid_input"
    assert not player.has_resumable()
    player.close()


def test_incomplete_play_requires_host_warning_receipt_before_start(tmp_path):
    from dataclasses import replace

    from jaapje.announcements import AnnouncementKind
    from jaapje.music.resolve import Resolved, SelectionWarning
    from jaapje.music.tools import MusicTools
    player, _, selection, recency, catalog, _ = make_player(tmp_path, MusicPlayer)
    selection = replace(selection, warnings=(SelectionWarning("incomplete_album", "Er ontbreken nummers."),))
    host = ContentHost()
    tools = MusicTools(player, lambda: catalog, recency, host, activation_for=lambda _: host.activation, resolver=lambda *_: Resolved(selection))
    activation = host.begin_activation()
    tools.handlers()["music_play"]({"query": "Album"}, context())
    pending = host.pending_announcements(activation)
    assert len(pending) == 1
    ticket, kind = pending[0]
    assert kind is AnnouncementKind.MUSIC_INCOMPLETE
    assert not player.is_playing()
    host.announcement_rendered(ticket, kind, success=True)
    assert host.end_activation(activation) is StartOutcome.STARTED
    player.close()


def test_queued_incomplete_selection_keeps_warning_requirement_across_restart(tmp_path):
    from dataclasses import replace

    from jaapje.music.plan_store import PlanStore
    from jaapje.music.resolve import SelectionWarning
    from jaapje.music.tools import MusicTools
    player, output, selection, recency, catalog, factory = make_player(tmp_path, MusicPlayer)
    player.replace(selection)
    player.enqueue(replace(selection, warnings=(SelectionWarning("incomplete_work", "Er ontbreken delen."),)))
    player.close()
    restored = MusicPlayer(lambda: catalog, output, PlanStore(tmp_path / "plan.json"), recency, decoder_factory=factory)
    host = ContentHost()
    tools = MusicTools(restored, lambda: catalog, recency, host, activation_for=lambda _: host.activation)
    activation = host.begin_activation()
    tools.handlers()["music_control"]({"action": "resume"}, context())
    assert len(host.pending_announcements(activation)) == 1
    host.end_activation(activation, lost=True)
    assert not restored.is_playing()
    restored.close()


@pytest.mark.parametrize("case", ["already_paused", "old_activation", "mixed", "queue_edit", "failure", "unrelated"])
def test_volume_only_exceptions_leave_actual_music_paused(case, tmp_path):
    from jaapje.content_host import ActivationEvent
    from jaapje.music.tools import MusicTools
    player, _, selection, recency, catalog, _ = make_player(tmp_path, MusicPlayer)
    host = ContentHost()
    trusted_activation = None
    tools = MusicTools(player, lambda: catalog, recency, host,
                       activation_for=lambda _: trusted_activation,
                       volume_only=lambda _: case != "mixed")
    player.replace(selection)
    if case != "already_paused":
        player.resume()
    trusted_activation = activation = host.begin_activation()
    if case == "old_activation":
        host.end_activation(activation)
        activation = host.begin_activation()
    elif case == "queue_edit":
        tools.handlers()["music_queue"]({"action": "clear"}, context())
    elif case == "unrelated":
        host.record_activation_event(activation, ActivationEvent.OTHER_REQUEST)
    tools.handlers()["music_volume"]({"level": 101} if case == "failure" else {"direction": "up"}, context())
    host.end_activation(activation)
    assert not player.is_playing()
    assert player.snapshot()["track_id"] == "trk_1"
    player.close()


def test_new_play_ticket_supersedes_older_deferred_selection_and_pause_cancels_it(tmp_path):
    from dataclasses import replace

    from jaapje.music.resolve import Resolved
    from jaapje.music.tools import MusicTools
    player, _, selection, recency, catalog, _ = make_player(tmp_path, MusicPlayer)
    selected = selection
    host = ContentHost()
    tools = MusicTools(player, lambda: catalog, recency, host,
                       activation_for=lambda _: host.activation,
                       resolver=lambda *_: Resolved(selected))
    activation = host.begin_activation()
    tools.handlers()["music_play"]({"query": "First"}, context())
    selected = replace(selection, track_ids=("trk_4",))
    tools.handlers()["music_play"]({"query": "Second"}, context())
    host.end_activation(activation)
    assert player.is_playing()
    assert player.snapshot()["track_id"] == "trk_4"
    activation = host.begin_activation()
    tools.handlers()["music_play"]({"query": "Second"}, context())
    tools.handlers()["music_control"]({"action": "stop"}, context())
    host.end_activation(activation)
    assert not player.is_playing()
    assert player.snapshot()["track_id"] == "trk_4"
    player.close()
