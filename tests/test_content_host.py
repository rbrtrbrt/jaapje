"""ContentHost: exclusive focus, wake pause, fenced/deferred starts, volume-only resume."""

from __future__ import annotations

import json
from collections.abc import Mapping

from jaapje.content_host import (
    BACKGROUND_LIMIT,
    ActivationEvent,
    ContentHost,
    ContentKind,
    ContentUnavailable,
    ResumeStatus,
    StartOutcome,
)


class FakePlayer:
    def __init__(self, kind: ContentKind, *, playing: bool = False, resumable: bool = False):
        self.kind = kind
        self.playing = playing
        self.resumable = resumable
        self.events: list[str] = []
        self.resume_error: str | None = None

    def is_playing(self) -> bool:
        return self.playing

    def has_resumable(self) -> bool:
        return self.resumable

    def pause(self) -> None:
        self.events.append("pause")
        self.playing = False
        self.resumable = True

    def resume(self) -> None:
        if self.resume_error is not None:
            raise ContentUnavailable(self.resume_error)
        self.events.append("resume")
        self.playing = True

    def start(self) -> None:
        self.events.append("start")
        self.playing = True
        self.resumable = True

    def snapshot(self) -> Mapping[str, object]:
        return {"state": "playing" if self.playing else "paused", "position_s": 12.5}


def rig(
    *, book_playing: bool = False, music_playing: bool = False
) -> tuple[ContentHost, FakePlayer, FakePlayer]:
    host = ContentHost()
    book = FakePlayer(ContentKind.BOOK, playing=book_playing, resumable=book_playing)
    music = FakePlayer(ContentKind.MUSIC, playing=music_playing, resumable=music_playing)
    host.register(book)
    host.register(music)
    return host, book, music


# Wake / activation ---------------------------------------------------------


def test_wake_pauses_playing_content_before_returning_and_remembers_it_for_that_activation():
    host, book, music = rig(music_playing=True)

    activation = host.begin_activation()

    assert music.events == ["pause"] and not music.playing
    assert book.events == []
    assert activation.was_playing is ContentKind.MUSIC


def test_wake_with_nothing_playing_records_no_was_playing_source():
    host, _, _ = rig()

    assert host.begin_activation().was_playing is None


def test_repeated_detection_while_open_returns_the_same_activation_without_new_pause():
    host, _, music = rig(music_playing=True)
    first = host.begin_activation()

    second = host.begin_activation()

    assert second is first
    assert music.events == ["pause"]


def test_activation_ids_increase_across_activations():
    host, _, _ = rig()
    first = host.begin_activation()
    host.end_activation(first)

    second = host.begin_activation()

    assert second.id > first.id


# Start tickets ---------------------------------------------------------------


def test_start_inside_conversation_is_deferred_until_conversation_close():
    host, book, _ = rig()
    activation = host.begin_activation()

    outcome = host.request_start(ContentKind.BOOK, activation).commit(book.start)

    assert outcome is StartOutcome.DEFERRED
    assert book.events == []
    assert host.end_activation(activation) is StartOutcome.STARTED
    assert book.events == ["start"]
    assert host.focus is ContentKind.BOOK


def test_superseded_ticket_cannot_start_and_only_the_newest_start_runs():
    host, book, music = rig()
    activation = host.begin_activation()
    older = host.request_start(ContentKind.BOOK, activation)
    newer = host.request_start(ContentKind.MUSIC, activation)

    assert older.commit(book.start) is StartOutcome.STALE
    assert newer.commit(music.start) is StartOutcome.DEFERRED
    host.end_activation(activation)

    assert book.events == [] and music.events == ["start"]


def test_later_request_drops_an_already_committed_deferred_start():
    host, book, music = rig()
    activation = host.begin_activation()
    host.request_start(ContentKind.BOOK, activation).commit(book.start)

    host.request_start(ContentKind.MUSIC, activation).commit(music.start)
    host.end_activation(activation)

    assert book.events == [] and music.events == ["start"]


def test_host_pause_fences_a_pending_start():
    host, book, _ = rig()
    activation = host.begin_activation()
    ticket = host.request_start(ContentKind.BOOK, activation)
    ticket.commit(book.start)

    host.pause()

    assert not ticket.valid
    assert host.end_activation(activation) is StartOutcome.STALE
    assert book.events == []


def test_canceled_ticket_never_starts():
    host, book, _ = rig()
    activation = host.begin_activation()
    ticket = host.request_start(ContentKind.BOOK, activation)
    ticket.commit(book.start)

    ticket.cancel()

    assert host.end_activation(activation) is StartOutcome.STALE
    assert book.events == []


def test_job_finishing_after_its_conversation_closed_is_stale_and_never_autoplays():
    host, book, _ = rig()
    activation = host.begin_activation()
    ticket = host.request_start(ContentKind.BOOK, activation)
    host.end_activation(activation)

    assert ticket.commit(book.start) is StartOutcome.STALE
    assert book.events == []


def test_job_from_an_older_activation_cannot_start_during_a_newer_one():
    host, book, _ = rig()
    first = host.begin_activation()
    ticket = host.request_start(ContentKind.BOOK, first)
    host.end_activation(first)
    second = host.begin_activation()

    assert ticket.commit(book.start) is StartOutcome.STALE
    assert host.end_activation(second) is None
    assert book.events == []


def test_lost_activation_fences_its_deferred_start():
    host, book, _ = rig()
    activation = host.begin_activation()
    host.request_start(ContentKind.BOOK, activation).commit(book.start)

    assert host.end_activation(activation, lost=True) is StartOutcome.STALE
    assert book.events == []


def test_starting_one_source_pauses_any_other_that_plays():
    host, book, music = rig()
    activation = host.begin_activation()
    host.request_start(ContentKind.BOOK, activation).commit(book.start)
    music.playing = True  # e.g. a player that restarted on its own

    host.end_activation(activation)

    assert music.events == ["pause"] and not music.playing
    assert book.playing


def test_start_refused_by_player_at_close_is_failed_and_kept_as_background_status():
    host, book, _ = rig()
    activation = host.begin_activation()
    book.resume_error = "Het boek is niet meer beschikbaar."
    host.request_start(ContentKind.BOOK, activation).commit(book.resume)

    assert host.end_activation(activation) is StartOutcome.FAILED
    assert [status.message for status in host.background()] == [
        "Het boek is niet meer beschikbaar."
    ]
    assert host.focus is None


# Generic resume ----------------------------------------------------------------


def test_resume_focus_resumes_the_last_active_source_only_after_close():
    host, book, music = rig(book_playing=True)
    host.select(ContentKind.BOOK)
    activation = host.begin_activation()
    music.resumable = True

    outcome = host.resume_focus(activation)

    assert (outcome.status, outcome.kind) == (ResumeStatus.DEFERRED, ContentKind.BOOK)
    assert book.events == ["pause"]
    assert host.end_activation(activation) is StartOutcome.STARTED
    assert book.events == ["pause", "resume"] and music.events == []


def test_resume_focus_without_focus_and_two_paused_sources_asks_which_in_dutch():
    host, book, music = rig()
    book.resumable = music.resumable = True
    activation = host.begin_activation()

    outcome = host.resume_focus(activation)

    assert outcome.status is ResumeStatus.AMBIGUOUS
    assert outcome.reason == "Wil je verder met het boek of de muziek?"
    assert host.end_activation(activation) is None


def test_resume_focus_with_nothing_resumable_says_so_in_dutch():
    host, _, _ = rig()
    activation = host.begin_activation()

    outcome = host.resume_focus(activation)

    assert outcome.status is ResumeStatus.NONE
    assert outcome.reason == "Er is niets om verder mee te gaan."


def test_resume_focus_with_a_single_paused_source_and_no_focus_resumes_it():
    host, _, music = rig()
    music.resumable = True
    activation = host.begin_activation()

    assert host.resume_focus(activation).kind is ContentKind.MUSIC
    host.end_activation(activation)
    assert music.events == ["resume"]


# Volume-only music exception ---------------------------------------------------


def test_volume_only_request_resumes_music_that_played_right_before_this_activation():
    host, _, music = rig(music_playing=True)
    activation = host.begin_activation()

    outcome = host.resume_after_volume_only(activation)

    assert outcome.status is ResumeStatus.DEFERRED
    assert music.events == ["pause"]
    assert host.end_activation(activation) is StartOutcome.STARTED
    assert music.events == ["pause", "resume"] and music.playing


def test_volume_only_does_not_resume_music_that_was_already_paused():
    host, _, music = rig()
    music.resumable = True
    activation = host.begin_activation()

    assert host.resume_after_volume_only(activation).status is ResumeStatus.NOT_ELIGIBLE
    host.end_activation(activation)
    assert music.events == []


def test_volume_only_does_not_resume_for_an_older_activation():
    host, _, music = rig(music_playing=True)
    older = host.begin_activation()
    host.end_activation(older)
    current = host.begin_activation()

    assert host.resume_after_volume_only(older).status is ResumeStatus.NOT_ELIGIBLE
    host.end_activation(current)
    assert music.events == ["pause"]


def test_volume_only_is_forfeited_by_a_superseding_start_in_the_same_activation():
    host, book, music = rig(music_playing=True)
    activation = host.begin_activation()
    host.resume_after_volume_only(activation)

    host.request_start(ContentKind.BOOK, activation).commit(book.start)
    host.end_activation(activation)

    assert music.events == ["pause"] and book.events == ["start"]


def test_volume_only_is_not_eligible_after_a_start_request_in_the_same_activation():
    host, _, music = rig(music_playing=True)
    activation = host.begin_activation()
    host.request_start(ContentKind.MUSIC, activation)

    assert host.resume_after_volume_only(activation).status is ResumeStatus.NOT_ELIGIBLE


def test_volume_only_is_forfeited_by_a_queue_edit():
    host, _, music = rig(music_playing=True)
    activation = host.begin_activation()
    host.resume_after_volume_only(activation)

    host.record_activation_event(activation, ActivationEvent.QUEUE_EDIT)

    assert host.end_activation(activation) is None
    assert music.events == ["pause"]


def test_volume_only_is_forfeited_by_an_error():
    host, _, music = rig(music_playing=True)
    activation = host.begin_activation()
    host.record_activation_event(activation, ActivationEvent.ERROR)

    assert host.resume_after_volume_only(activation).status is ResumeStatus.NOT_ELIGIBLE
    host.end_activation(activation)
    assert music.events == ["pause"]


def test_volume_only_is_forfeited_by_another_request_in_the_same_turn():
    host, _, music = rig(music_playing=True)
    activation = host.begin_activation()
    host.resume_after_volume_only(activation)

    host.record_activation_event(activation, ActivationEvent.OTHER_REQUEST)
    host.end_activation(activation)

    assert music.events == ["pause"]


def test_bare_wake_without_volume_request_leaves_music_paused():
    host, _, music = rig(music_playing=True)
    activation = host.begin_activation()

    assert host.end_activation(activation) is None
    assert music.events == ["pause"] and not music.playing


def test_volume_only_resume_is_dropped_when_the_activation_is_lost():
    host, _, music = rig(music_playing=True)
    activation = host.begin_activation()
    host.resume_after_volume_only(activation)

    assert host.end_activation(activation, lost=True) is StartOutcome.STALE
    assert music.events == ["pause"]


# Outage suspension ---------------------------------------------------------------


def test_suspend_pauses_everything_fences_tickets_and_refuses_new_starts():
    host, book, music = rig(music_playing=True)
    activation = host.begin_activation()
    pending = host.request_start(ContentKind.BOOK, activation)
    pending.commit(book.start)
    book.playing = True  # unpaused content during grace

    host.suspend()

    assert not book.playing and not music.playing
    assert not pending.valid
    fresh = host.request_start(ContentKind.MUSIC, activation)
    assert fresh.commit(music.start) is StartOutcome.SUSPENDED
    assert host.resume_focus(activation).status is ResumeStatus.SUSPENDED
    assert host.end_activation(activation) is StartOutcome.STALE
    assert "start" not in book.events and "start" not in music.events


def test_restore_accepts_starts_again_but_resumes_nothing():
    host, book, music = rig(music_playing=True)
    host.select(ContentKind.MUSIC)
    host.suspend()

    host.restore()

    assert not host.suspended
    assert not book.playing and not music.playing
    assert music.events == ["pause"]
    activation = host.begin_activation()
    assert host.request_start(ContentKind.BOOK, activation).commit(book.start) is (
        StartOutcome.DEFERRED
    )


# Background status and snapshot -------------------------------------------------


def test_background_status_is_bounded_and_acknowledgeable_and_never_starts_audio():
    host, book, music = rig()
    for index in range(BACKGROUND_LIMIT + 3):
        host.record_background(ContentKind.BOOK, f"klaar {index}" + "x" * 500)

    statuses = host.background()

    assert len(statuses) == BACKGROUND_LIMIT
    assert statuses[-1].message.startswith(f"klaar {BACKGROUND_LIMIT + 2}")
    assert all(len(status.message) <= 200 for status in statuses)
    assert book.events == [] and music.events == []
    host.acknowledge_background(statuses[-2].sequence)
    assert host.background() == (statuses[-1],)


def test_snapshot_is_json_safe_and_reports_focus_activation_and_players():
    host, book, _ = rig(book_playing=True)
    host.select(ContentKind.BOOK)
    activation = host.begin_activation()
    host.request_start(ContentKind.BOOK, activation).commit(book.resume)

    snapshot = json.loads(json.dumps(host.snapshot()))

    assert snapshot["focus"] == "book"
    assert snapshot["activation"] == {"id": activation.id, "was_playing": "book"}
    assert snapshot["pending_start"] == "book"
    assert snapshot["suspended"] is False
    assert snapshot["players"]["book"] == {"state": "paused", "position_s": 12.5}
