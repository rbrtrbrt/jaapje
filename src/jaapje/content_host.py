"""Process-wide exclusive content focus, independent of any Gemini Live session.

`ContentHost` arbitrates the book/newspaper and music players: one content source
plays at a time, local wake pauses whatever plays before any cloud work, and every
start goes through a generation-fenced `StartTicket` so late jobs, superseded plays
and starts canceled by a pause/wake/outage can never produce audio.

A content start requested inside a conversation is never started there: it is
*deferred* until `end_activation()` reports the conversation closed (function
response sent, closing cue played, SDK cleanup done). A ticket is current only
while its own activation is open, so background completion after the
conversation closed is stale by construction; it may only leave a bounded
status line (`record_background`) for the next authorized request.

Threading: designed to be called from the asyncio event-loop thread. State is
serialized by one re-entrant lock, so a synchronous tool handler running in an
executor thread may call it too. Player methods (`pause`, `resume`, `is_playing`,
`has_resumable`, `snapshot`) are invoked synchronously on the calling thread
while that lock is held; they must be prompt (pause silences within 500 ms) and
must not block on the event loop.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from .announcements import AnnouncementKind

logger = logging.getLogger(__name__)

BACKGROUND_LIMIT = 8
BACKGROUND_MESSAGE_CHARS = 200


class ContentKind(StrEnum):
    BOOK = "book"
    NEWSPAPER = "newspaper"
    MUSIC = "music"


class ContentUnavailable(Exception):  # noqa: N818 - name fixed by the R1 host contract
    """A player cannot resume/start; `reason` is a short Dutch sentence for the user."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ContentPlayer(Protocol):
    """Implemented by the book/newspaper player and the music player."""

    @property
    def kind(self) -> ContentKind: ...

    def is_playing(self) -> bool:
        """Owns playback, including a committed start that wake must still fence."""
        ...

    def has_resumable(self) -> bool:
        """A paused/stopped plan exists that `resume()` can continue."""
        ...

    def pause(self) -> None:
        """Silence promptly (<=500 ms), checkpoint, keep plan/queue."""
        ...

    def resume(self) -> None:
        """Continue the exact plan; raise `ContentUnavailable` with a Dutch reason."""
        ...

    def snapshot(self) -> Mapping[str, object]:
        """Identity/state/position/duration/queue; JSON-safe, no secrets."""
        ...


@dataclass(frozen=True, slots=True)
class Activation:
    """One local wake activation; `was_playing` is what wake paused for it."""

    id: int
    was_playing: ContentKind | None


class StartOutcome(StrEnum):
    DEFERRED = "deferred"  # accepted; starts when the conversation closes
    STARTED = "started"  # the deferred start ran at conversation close
    FAILED = "failed"  # the player refused at close (`ContentUnavailable`); status recorded
    STALE = "stale"  # fenced, superseded, canceled or its activation closed
    SUSPENDED = "suspended"  # outage suspension refuses content starts


class ActivationEvent(StrEnum):
    """Something in an activation that forfeits the volume-only music resume."""

    QUEUE_EDIT = "queue_edit"
    ERROR = "error"
    OTHER_REQUEST = "other_request"


class ResumeStatus(StrEnum):
    DEFERRED = "deferred"
    NONE = "none"
    AMBIGUOUS = "ambiguous"
    NOT_ELIGIBLE = "not_eligible"
    SUSPENDED = "suspended"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class ResumeOffer:
    """A paused source to offer, or a choice (kind=None) that a yes cannot resolve."""

    activation: Activation
    generation: int
    kind: ContentKind | None


@dataclass(frozen=True, slots=True)
class ResumeOutcome:
    status: ResumeStatus
    kind: ContentKind | None = None
    reason: str | None = None  # Dutch, for the user, when nothing will resume


@dataclass(frozen=True, slots=True)
class BackgroundStatus:
    sequence: int
    kind: ContentKind
    message: str


_DUTCH_NAMES = {
    ContentKind.BOOK: "het boek",
    ContentKind.NEWSPAPER: "de krant",
    ContentKind.MUSIC: "de muziek",
}
NOTHING_TO_RESUME = "Er is niets om verder mee te gaan."
SUSPENDED_REASON = "Ik heb nu geen verbinding, dus ik kan niets starten."


class StartTicket:
    """Authorization for one content start, valid while its generation is current."""

    def __init__(self, host: ContentHost, kind: ContentKind, activation_id: int, generation: int):
        self._host = host
        self.kind = kind
        self.activation_id = activation_id
        self.generation = generation
        self._required: set[AnnouncementKind] = set()
        self._rendered: set[AnnouncementKind] = set()

    def require_announcement(self, kind: AnnouncementKind) -> None:
        """Require a fixed bundled warning before this generation may start."""
        if kind is not AnnouncementKind.MUSIC_INCOMPLETE:
            raise ValueError("not a content-start warning")
        with self._host._lock:  # pyright: ignore[reportPrivateUsage]
            if self.valid:
                self._required.add(kind)

    @property
    def announcements_complete(self) -> bool:
        return self._required <= self._rendered

    def pending_announcements(self) -> tuple[AnnouncementKind, ...]:
        return tuple(sorted(self._required - self._rendered))

    def announcement_rendered(self, kind: AnnouncementKind) -> None:
        if kind in self._required:
            self._rendered.add(kind)

    @property
    def valid(self) -> bool:
        return self._host._ticket_current(self)  # pyright: ignore[reportPrivateUsage]

    def commit(self, start_fn: Callable[[], None]) -> StartOutcome:
        """Schedule `start_fn` for conversation close, unless this ticket is fenced."""
        return self._host._commit(self, start_fn)  # pyright: ignore[reportPrivateUsage]

    def cancel(self) -> None:
        self._host._cancel(self)  # pyright: ignore[reportPrivateUsage]


@dataclass(slots=True)
class _Deferred:
    ticket: StartTicket
    start_fn: Callable[[], None]


class ContentHost:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._players: dict[ContentKind, ContentPlayer] = {}
        self._focus: ContentKind | None = None
        self._generation = 0
        # A requested start owns its generation even before the ticket commits.
        self._start_generation = -1
        self._activation_ids = 0
        self._open: Activation | None = None
        self._deferred: _Deferred | None = None
        # Volume-only exception: still possible for the open activation?
        self._volume_resume_possible = False
        self._volume_resume_requested = False
        self._suspended = False
        self._background: deque[BackgroundStatus] = deque(maxlen=BACKGROUND_LIMIT)
        self._background_sequence = 0

    # Registration and focus -------------------------------------------------

    def register(self, player: ContentPlayer) -> None:
        with self._lock:
            if player.kind in self._players:
                raise ValueError(f"a {player.kind} player is already registered")
            self._players[player.kind] = player

    @property
    def focus(self) -> ContentKind | None:
        with self._lock:
            return self._focus

    @property
    def suspended(self) -> bool:
        with self._lock:
            return self._suspended

    def select(self, kind: ContentKind) -> None:
        """Explicit user selection of a source (never mere browsing) sets focus."""
        with self._lock:
            self._player(kind)
            if self._focus != kind:
                self._generation += 1
                self._volume_resume_possible = False
                self._volume_resume_requested = False
            self._focus = kind

    # Activation lifecycle ---------------------------------------------------

    def begin_activation(self) -> Activation:
        """Local wake: pause whatever plays before any cloud work.

        Repeated detection while an activation is open returns that activation.
        """
        with self._lock:
            if self._open is not None:
                return self._open
            self._generation += 1
            was_playing: ContentKind | None = None
            for kind, player in self._players.items():
                if player.is_playing():
                    player.pause()
                    if was_playing is None or kind == self._focus:
                        was_playing = kind
            self._activation_ids += 1
            self._open = Activation(self._activation_ids, was_playing)
            self._volume_resume_possible = was_playing is ContentKind.MUSIC
            self._volume_resume_requested = False
            return self._open

    @property
    def activation(self) -> Activation | None:
        with self._lock:
            return self._open

    def end_activation(self, activation: Activation, *, lost: bool = False) -> StartOutcome | None:
        """The conversation closed (`lost=False`) or failed/was lost (`lost=True`).

        Call after the function response was sent, the closing cue played and SDK
        cleanup finished: only then does a deferred start (or volume-only music
        resume) run. A lost activation fences everything it requested. Returns
        the outcome of a pending start, or None when nothing was pending.
        """
        with self._lock:
            if self._open is None or self._open.id != activation.id:
                return None
            deferred = self._deferred
            pending_start = deferred is not None and self._ticket_current(deferred.ticket)
            volume_resume = self._volume_resume_requested and self._volume_resume_possible
            self._open = None
            self._deferred = None
            self._volume_resume_possible = False
            self._volume_resume_requested = False
            if lost:
                self._generation += 1
                return StartOutcome.STALE if pending_start or volume_resume else None
            if deferred is not None:
                if not pending_start or not deferred.ticket.announcements_complete:
                    return StartOutcome.STALE
                return self._run_start(deferred.ticket.kind, deferred.start_fn)
            if volume_resume:
                music = self._players[ContentKind.MUSIC]
                if music.is_playing() or not music.has_resumable():
                    return StartOutcome.STALE
                return self._run_start(ContentKind.MUSIC, music.resume)
            return None

    def pending_announcements(
        self, activation: Activation
    ) -> tuple[tuple[StartTicket, AnnouncementKind], ...]:
        """Only the current deferred generation may request fixed host audio."""
        with self._lock:
            deferred = self._deferred
            if (
                self._open != activation or deferred is None
                or not self._ticket_current(deferred.ticket)
            ):
                return ()
            return tuple(
                (deferred.ticket, kind) for kind in deferred.ticket.pending_announcements()
            )

    def announcement_rendered(
        self, ticket: StartTicket, kind: AnnouncementKind, *, success: bool
    ) -> None:
        """A physical output receipt, never a model assertion, fences the start."""
        with self._lock:
            deferred = self._deferred
            if (
                deferred is None or deferred.ticket is not ticket
                or not self._ticket_current(ticket)
            ):
                return
            if success:
                ticket.announcement_rendered(kind)
            else:
                self._generation += 1

    # Start authorization ------------------------------------------------------

    def request_start(self, kind: ContentKind, activation: Activation) -> StartTicket:
        """Authorize one start of `kind` for `activation`; supersedes earlier tickets."""
        with self._lock:
            if self._open is None or self._open.id != activation.id:
                return StartTicket(self, kind, activation.id, -1)
            self._player(kind)
            self._generation += 1
            self._start_generation = self._generation
            self._volume_resume_possible = False
            return StartTicket(self, kind, activation.id, self._generation)

    def pause(self, kind: ContentKind | None = None) -> None:
        """User pause/stop of one source (or all): silence and fence pending starts."""
        with self._lock:
            self._generation += 1
            self._volume_resume_possible = False
            players = self._players.values() if kind is None else [self._player(kind)]
            for player in players:
                if player.is_playing():
                    player.pause()

    def record_activation_event(self, activation: Activation, event: ActivationEvent) -> None:
        """Note a queue edit, error or other request: forfeits the volume-only resume."""
        with self._lock:
            if self._open is not None and self._open.id == activation.id:
                logger.debug("activation %d: %s", activation.id, event)
                self._volume_resume_possible = False
                # Fence offers, not an already authorized explicit start.
                if (
                    event in (ActivationEvent.QUEUE_EDIT, ActivationEvent.ERROR)
                    and self._start_generation != self._generation
                ):
                    self._generation += 1

    def resume_offer(self, activation: Activation) -> ResumeOffer | None:
        """Inspect the same plans as generic resume, without requesting playback."""
        with self._lock:
            if not self._can_offer(activation):
                return None
            target = self._resume_target()
            if isinstance(target, ResumeOutcome):
                if target.status is ResumeStatus.NONE:
                    return None
                return ResumeOffer(activation, self._generation, None)
            return ResumeOffer(activation, self._generation, target)

    def accept_offer(self, activation: Activation, offer: ResumeOffer) -> ResumeOutcome:
        """Defer only the specific source offered in this still-current activation."""
        with self._lock:
            if self._suspended:
                return ResumeOutcome(ResumeStatus.SUSPENDED, reason=SUSPENDED_REASON)
            if (
                offer.activation is not activation
                or offer.generation != self._generation
                or not self._can_offer(activation)
            ):
                return ResumeOutcome(ResumeStatus.STALE)
            if offer.kind is None:
                return ResumeOutcome(ResumeStatus.NOT_ELIGIBLE)
            if self._resume_target() is not offer.kind:
                return ResumeOutcome(ResumeStatus.STALE)
            return self._defer_resume(activation, offer.kind)

    def resume_named(
        self, activation: Activation, kind: ContentKind, offer: ResumeOffer | None,
    ) -> ResumeOutcome:
        """A spoken source name can resolve a choice; never substitute a different plan."""
        with self._lock:
            if not self._can_offer(activation) or (
                offer is not None
                and (offer.activation is not activation or offer.generation != self._generation)
            ):
                return ResumeOutcome(ResumeStatus.STALE)
            player = self._players.get(kind)
            if player is None or not player.has_resumable():
                return ResumeOutcome(ResumeStatus.NONE, reason=NOTHING_TO_RESUME)
            return self._defer_resume(activation, kind)

    def resume_focus(self, activation: Activation) -> ResumeOutcome:
        """Generic "ga verder": resume the focus source when the conversation closes."""
        with self._lock:
            if self._suspended:
                return ResumeOutcome(ResumeStatus.SUSPENDED, reason=SUSPENDED_REASON)
            if self._open is None or self._open.id != activation.id:
                return ResumeOutcome(ResumeStatus.STALE)
            target = self._resume_target()
            if isinstance(target, ResumeOutcome):
                return target
            return self._defer_resume(activation, target)

    def resume_after_volume_only(self, activation: Activation) -> ResumeOutcome:
        """Music volume changed successfully and that was the whole request.

        Resumes music at conversation close only if music was playing immediately
        before THIS activation and nothing else (start, pause, queue edit, error,
        other request) touched ownership since.
        """
        with self._lock:
            if self._suspended:
                return ResumeOutcome(ResumeStatus.SUSPENDED, reason=SUSPENDED_REASON)
            if (
                self._open is None
                or self._open.id != activation.id
                or not self._volume_resume_possible
            ):
                return ResumeOutcome(ResumeStatus.NOT_ELIGIBLE)
            self._volume_resume_requested = True
            return ResumeOutcome(ResumeStatus.DEFERRED, ContentKind.MUSIC)

    # Outage -------------------------------------------------------------------

    def suspend(self) -> None:
        """Outage cutoff: pause everything, fence all tickets, refuse starts."""
        with self._lock:
            self._suspended = True
            self.pause()

    def restore(self) -> None:
        """Outage recovery: accept new starts again; nothing resumes by itself."""
        with self._lock:
            self._suspended = False
            self._generation += 1

    # Background status --------------------------------------------------------

    def record_background(self, kind: ContentKind, message: str) -> None:
        """Bounded status of a finished background job; never starts audio."""
        with self._lock:
            self._background_sequence += 1
            self._background.append(
                BackgroundStatus(
                    self._background_sequence, kind, message[:BACKGROUND_MESSAGE_CHARS]
                )
            )

    def background(self) -> tuple[BackgroundStatus, ...]:
        with self._lock:
            return tuple(self._background)

    def acknowledge_background(self, through_sequence: int) -> None:
        """Drop statuses already reported to the user."""
        with self._lock:
            while self._background and self._background[0].sequence <= through_sequence:
                self._background.popleft()

    def snapshot(self) -> dict[str, object]:
        """JSON-safe admin/status view."""
        with self._lock:
            open_activation = self._open
            deferred = self._deferred
            pending = None
            if deferred is not None and self._ticket_current(deferred.ticket):
                pending = str(deferred.ticket.kind)
            elif self._volume_resume_requested and self._volume_resume_possible:
                pending = str(ContentKind.MUSIC)
            return {
                "focus": None if self._focus is None else str(self._focus),
                "suspended": self._suspended,
                "generation": self._generation,
                "activation": None
                if open_activation is None
                else {
                    "id": open_activation.id,
                    "was_playing": None
                    if open_activation.was_playing is None
                    else str(open_activation.was_playing),
                },
                "pending_start": pending,
                "players": {
                    str(kind): dict(player.snapshot()) for kind, player in self._players.items()
                },
                "background": [
                    {"sequence": item.sequence, "kind": str(item.kind), "message": item.message}
                    for item in self._background
                ],
            }

    # Internals ----------------------------------------------------------------

    def _can_offer(self, activation: Activation) -> bool:
        return (
            self._open is activation
            and not self._suspended
            and self._start_generation != self._generation
            and not (self._volume_resume_requested and self._volume_resume_possible)
        )

    def _resume_target(self) -> ContentKind | ResumeOutcome:
        focus = self._focus
        if focus is not None and self._players[focus].has_resumable():
            return focus
        resumable = [
            kind for kind, player in self._players.items()
            if kind is not focus and player.has_resumable()
        ]
        if not resumable:
            return ResumeOutcome(ResumeStatus.NONE, reason=NOTHING_TO_RESUME)
        if focus is None and len(resumable) == 1:
            return resumable[0]
        # A lost focus plan also needs clarification, even with one alternative.
        names = " of ".join(_DUTCH_NAMES[option] for option in resumable)
        return ResumeOutcome(ResumeStatus.AMBIGUOUS, reason=f"Wil je verder met {names}?")

    def _defer_resume(self, activation: Activation, kind: ContentKind) -> ResumeOutcome:
        player = self._players[kind]
        ticket = self.request_start(kind, activation)
        if kind is ContentKind.MUSIC and player.snapshot().get("warning_required") is True:
            ticket.require_announcement(AnnouncementKind.MUSIC_INCOMPLETE)
        self._deferred = _Deferred(ticket, player.resume)
        return ResumeOutcome(ResumeStatus.DEFERRED, kind)

    def _player(self, kind: ContentKind) -> ContentPlayer:
        try:
            return self._players[kind]
        except KeyError:
            raise ValueError(f"no {kind} player is registered") from None

    def _ticket_current(self, ticket: StartTicket) -> bool:
        with self._lock:
            return (
                not self._suspended
                and ticket.generation == self._generation
                and self._open is not None
                and self._open.id == ticket.activation_id
            )

    def _commit(self, ticket: StartTicket, start_fn: Callable[[], None]) -> StartOutcome:
        with self._lock:
            if self._suspended:
                return StartOutcome.SUSPENDED
            if not self._ticket_current(ticket):
                return StartOutcome.STALE
            self._deferred = _Deferred(ticket, start_fn)
            return StartOutcome.DEFERRED

    def _cancel(self, ticket: StartTicket) -> None:
        with self._lock:
            if ticket.generation == self._generation:
                self._generation += 1

    def _run_start(self, kind: ContentKind, start_fn: Callable[[], None]) -> StartOutcome:
        self._pause_others(kind)
        try:
            start_fn()
        except ContentUnavailable as error:
            self.record_background(kind, error.reason)
            return StartOutcome.FAILED
        self._focus = kind
        return StartOutcome.STARTED

    def _pause_others(self, kind: ContentKind) -> None:
        for other, player in self._players.items():
            if other != kind and player.is_playing():
                player.pause()
