"""The eight Passend Lezen voice tools over source, artifacts, playback and history.

``PassendLezenProvider.call`` validates canonically, applies trusted-invocation
idempotency and returns exactly one response per call: an inline result, or
``accepted`` with job/operation ids followed by one bounded ``pl_job_completed``
event. Control, status and history are synchronous and never touch the source.
"""

from __future__ import annotations

import asyncio
import copy
import json
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, cast

from .artifacts import ArtifactRecord, ArtifactStore
from .contracts import TTS_MODEL, Effect, Json, Ledger, PLError, Unavailable, invalid
from .jobs import BoundedLog, Job, JobKind, JobManager, Redelivery, new_id
from .ports import (
    DESIRED_STATE,
    BookValidation,
    Clock,
    HostLink,
    Invocation,
    LendingAction,
    NarrationPort,
    NarrationRequest,
    PlayerPort,
    SourceEntity,
    SourceKey,
    SourcePort,
    StandaloneHost,
    SystemClock,
    TextBlock,
)
from .reader import PlanItem, Reader, Settings, Timer, clamp_speed
from .references import (
    Coverage,
    References,
    Selection,
    canonical,
    content_kind,
    describe,
    entity_id,
)
from .resolution import (
    BrowseState,
    Clarify,
    Playable,
    Resolver,
    identity_for,
    text_matches,
)
from .retention import BookProgress, Retention, RetentionConfig
from .state import CheckpointPolicy, HistoryStore, Identity
from .validation import validate

PART_KINDS: Mapping[str, str] = {
    "headline": "headline",
    "byline": "byline",
    "lead": "lead",
    "body": "body",
    "headings": "heading",
    "captions": "caption",
    "credits": "credit",
}
DEFAULT_PARTS = ("headline", "byline", "lead", "body", "headings")
NEWSPAPER_AUDIO_TTL = timedelta(days=7)
PreferenceState = Literal["explicit", "fallback", "needs_correction", "conflict", "unavailable"]
DiskUsage = Callable[[Path], tuple[int, int, int]]


def _disk_usage(path: Path) -> tuple[int, int, int]:
    usage = shutil.disk_usage(path)
    return usage.total, usage.used, usage.free


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """Host configuration: TTS policy/pricing and the inline-answer window."""

    tts_authorized: bool = False
    """Standing host policy for external, chargeable gemini-3.8-flash-tts narration."""
    default_voice: str | None = None
    default_profile: str | None = None
    reserved_voice: str | None = None
    """Assistant-only voice forbidden for newspaper narration, including retained audio."""
    publication_voices: Mapping[str, str] | None = None
    """Optional fixed voices by canonical source publication; unmapped papers are refused."""
    tts_price_per_million_chars: float | None = None
    tts_price_currency: str | None = None
    tts_price_as_of: str | None = None
    inline_seconds: float = 0.25
    offline_authorized: bool = False
    """Explicit host policy for cached private content without a fresh source access check."""


@dataclass(slots=True)
class Operation:
    """A lending write and its reconciliation state (for ``reconcile``)."""

    operation_id: str
    action: LendingAction
    targets: list[SourceEntity]
    ledger: Ledger
    unresolved: set[SourceKey] = field(default_factory=set[SourceKey])
    actions: dict[SourceKey, LendingAction] = field(default_factory=dict[SourceKey, LendingAction])


def _narration_fingerprint(narration: Json) -> str | None:
    if narration.get("kind") != "tts":
        return None
    return "|".join(
        [
            TTS_MODEL,
            str(narration.get("profile_id", "")),
            str(narration.get("voice_id", "")),
            ",".join(cast(list[str], narration.get("parts", list(DEFAULT_PARTS)))),
        ]
    )


class PassendLezenProvider:
    """State owner for the eight tools; one instance per running assistant."""

    def __init__(
        self,
        *,
        source: SourcePort,
        narrator: NarrationPort,
        player: PlayerPort,
        artifacts: ArtifactStore,
        history: HistoryStore,
        retention: RetentionConfig | None = None,
        disk_usage: DiskUsage | None = None,
        host: HostLink | None = None,
        clock: Clock | None = None,
        config: ProviderConfig | None = None,
        policy: CheckpointPolicy | None = None,
    ) -> None:
        if narrator.model != TTS_MODEL:
            raise PLError(
                "synthesis_error",
                f"Alleen {TTS_MODEL} is toegestaan als vertelstem.",
                reason="wrong_model",
            )
        self.source = source
        self.narrator = narrator
        self.artifacts = artifacts
        self.history = history
        self.clock: Clock = clock or SystemClock()
        self.retention = Retention(
            artifacts,
            retention or RetentionConfig(),
            clock=self.clock,
            disk_usage=disk_usage or _disk_usage,
            book_progress=self._book_progress,
            protected=lambda: self.reader.focus_ids(),
        )
        self.host: HostLink = host or StandaloneHost()
        self.config = config or ProviderConfig()
        self.refs = References(self.clock)
        self.jobs = JobManager(self.clock, failure=self._job_failure)
        self.redelivery = Redelivery()
        self.browse = BrowseState()
        self.reader = Reader(
            player=player,
            artifacts=artifacts,
            retention=self.retention,
            history=history,
            host=self.host,
            clock=self.clock,
            policy=policy,
            on_event=self._reader_event,
            on_advance=self._schedule_lookahead,
            authorize=self._authorize_local,
        )
        self.resolver = Resolver(
            source=source,
            refs=self.refs,
            history=history,
            artifacts=artifacts,
            reader=self.reader,
            browse=self.browse,
            now=self.clock.now,
        )
        self.collection_revision = 0
        self.fences: dict[SourceKey, str] = {}
        self.operations: dict[str, Operation] = {}
        self.access_cache: dict[str, Json] = {}
        self.failures = BoundedLog()
        self._lookahead: asyncio.Task[None] | None = None
        self._validating_books: set[str] = set()
        self._closed = False
        self._speech_volume: float | None = None
        self._preference_states: dict[str, PreferenceState] = {}
        self.reader.restore()

    def _book_progress(self, book_id: str) -> BookProgress:
        record = self.history.get(book_id)
        if record is None or record.completion == "unheard":
            return "unplayed"
        return "completed" if record.completion == "completed" else "unfinished"

    # ================================================================== public seam
    def apply_preferences(
        self, *, book_speed: float | None, newspaper_speed: float | None,
        speech_volume: float | None,
        book_speed_state: PreferenceState | None = None,
        newspaper_speed_state: PreferenceState | None = None,
        speech_volume_state: PreferenceState | None = None,
    ) -> None:
        """Refresh trusted preferences without canonical writes or repeated output effects.

        Omitted state infers explicit for a numeric value, unavailable for None.
        Explicit fallback volume None preserves the actual configured output baseline.
        Unusable states stay distinct; no stale/default value substitutes for them.
        """
        supplied: dict[str, tuple[float | None, PreferenceState | None]] = {
            "book": (book_speed, book_speed_state),
            "newspaper": (newspaper_speed, newspaper_speed_state),
            "speech_volume": (speech_volume, speech_volume_state),
        }
        resolved: dict[str, float | None] = {}
        states: dict[str, PreferenceState] = {}
        output_volume = self.reader.player.snapshot().get("volume")
        for key, (value, state) in supplied.items():
            state = state or ("explicit" if value is not None else "unavailable")
            if state not in {"explicit", "fallback", "needs_correction", "conflict", "unavailable"}:
                raise invalid("Onbekende voorkeurstatus.")
            if state in {"explicit", "fallback"}:
                if key == "speech_volume" and value is None and state == "fallback":
                    value = float(output_volume) if isinstance(output_volume, (int, float)) else None
                if state == "explicit" and value is None:
                    state = "unavailable"
                if value is not None:
                    low, high = (0.0, 1.0) if key == "speech_volume" else (0.5, 2.0)
                    if not low <= value <= high:
                        raise invalid("De voorkeurwaarde ligt buiten het ondersteunde bereik.")
            else:
                value = None
            if key == "speech_volume" and value is None and state == "fallback":
                state = "unavailable"
            resolved[key], states[key] = value, state
        self._preference_states = states
        self._speech_volume = resolved["speech_volume"]
        for owner in ("book", "newspaper"):
            values = {key: value for key, value in {
                "speed": resolved[owner], "volume": self._speech_volume,
            }.items() if value is not None}
            defaults = self.history.defaults(cast(Literal["book"], owner))
            changed = {key: value for key, value in values.items() if defaults.get(key) != value}
            if changed:
                self.history.set_defaults(cast(Literal["book"], owner), changed)
        if self._speech_volume is not None and (
            self.reader.settings.volume != self._speech_volume
            or (isinstance(output_volume, (int, float)) and output_volume != self._speech_volume)
        ):
            self.reader.apply_settings(speed=None, volume=self._speech_volume)
            self.reader.revision += 1

    def _require_preference(self, key: str) -> None:
        state = self._preference_states.get(key)
        if state in {None, "explicit", "fallback"}:
            return
        label = "Het gedeelde spraakniveau" if key == "speech_volume" else "De opgeslagen snelheid"
        if state == "needs_correction":
            raise Clarify(
                "unsupported_saved_volume" if key == "speech_volume" else "unsupported_saved_speed",
                preference=key, prompt=f"{label} valt buiten het ondersteunde bereik; kies een geldige waarde.",
            )
        if state == "conflict":
            raise Clarify("preference_conflict", preference=key,
                          prompt=f"{label} is tegenstrijdig opgeslagen; laat de voorkeur eerst herstellen.")
        raise Clarify("preference_unavailable", preference=key,
                      prompt=f"{label} kon niet worden gelezen; de opgeslagen waarde is onbekend.")

    def preview_settings(self, arguments: Json) -> Json:
        """Validate and calculate settings before the host authorizes preference writes."""
        try:
            args = validate("pl_control", arguments)
            if args["command"] != "settings":
                raise invalid("Deze voorvertoning accepteert alleen instellingen.")
            expected = args.get("expected_playback_revision")
            if expected is not None and expected != self.reader.revision:
                raise Clarify("state_changed", playback=self.reader.playback())
            values = self._settings_values(args)
            scope = cast(str, args.get("scope", "item"))
            matching = self._settings_match(scope)
            effective = self.reader.settings.to_json()
            effective.update({key: value for key, value in values.items() if matching or key == "volume"})
            return self._ok(settings={
                "scope": scope, "applied_now": matching or "volume" in values,
                "values": values, "effective": effective,
                "speech_volume": values.get("volume", self._speech_volume),
            })
        except PLError as exc:
            return exc.envelope(operation_id=new_id("op"), effects=[], revisions=self.revisions())
        except Clarify as exc:
            return self._ok("needs_clarification", reason=exc.reason, effects=[], **exc.details)


    def progress_snapshot(self) -> Json:
        """Bounded administrator projection of canonical history; no source or player work."""
        snapshot = self.history.snapshot()
        rows = snapshot.progress[:100]
        total = len(self.history.records())
        return {
            "revision": snapshot.revision,
            "items": [{
                "entity_id": row["identity"]["entity_id"],
                "label": row["identity"]["label"],
                "kind": "book" if row["identity"]["entity_type"] in {"book", "node", "loan"} else "newspaper",
                "completion": row["completion"], "seconds": row["seconds"],
                "source_version": row["identity"]["source_version"],
            } for row in rows],
            "total": total, "truncated": total > len(rows),
        }

    def correct_progress(self, *, entity_id: str, expected_revision: int, state: str) -> Json:
        """Apply only revision-bound canonical marks; active playback is unchanged.

        Like pl_history.mark, an active item can acquire a later actual-playback
        checkpoint after this correction. This is not a seek, stop or loan command.
        """
        revision = self.history.revision
        if self._closed or type(state) is not str or state not in {"unheard", "completed"}:
            return {"status": "unavailable", "reason": "unsupported_correction", "revision": revision}
        if type(expected_revision) is not int or expected_revision < 0 or expected_revision != revision:
            return {"status": "conflict", "reason": "history_changed", "revision": revision}
        if type(entity_id) is not str:
            return {"status": "unavailable", "reason": "unknown_entity", "revision": revision}
        record = self.history.get(entity_id)
        if record is None:
            return {"status": "unavailable", "reason": "unknown_entity", "revision": revision}
        current = self.reader.current
        if current is not None and current.entity_id == entity_id and current.identity != record.identity:
            return {"status": "conflict", "reason": "source_changed", "revision": revision}
        try:
            arguments = validate("pl_history", {"action": "mark", "target": {"ids": [entity_id]}, "state": state})
            result = self._history_apply(
                arguments, [entity_id], new_id("op"), Invocation(),
                actor="administrator", identities=[record.identity], expected_revision=expected_revision,
            )
        except PLError as exc:
            return {"status": "conflict" if exc.code == "state_changed" else "unavailable",
                    "reason": exc.reason or exc.code, "revision": self.history.revision}
        return {**result, "status": "ok", "revision": self.history.revision}

    @property
    def events(self) -> asyncio.Queue[Json]:
        """Bounded host events: ``pl_job_completed`` (and timer/playback notices)."""
        return self.jobs.events

    def revisions(self) -> Json:
        return {
            "browse": self.browse.revision,
            "playback": self.reader.revision,
            "collection": self.collection_revision,
            "history": self.history.revision,
        }

    def _ok(self, status: str = "ready", **values: Any) -> Json:
        return {"status": status, "warnings": [], "revisions": self.revisions(), **values}

    async def call(
        self, tool: str, args: object, *, invocation: Invocation | None = None,
        before_settings: Callable[[Json], Awaitable[Json | None]] | None = None,
    ) -> Json:
        """Return one response, reserving original arguments before a trusted settings hook.

        The hook may normalize only its private working copy, or return a refusal
        without dispatch. Its result shares ordinary invocation idempotency; it is
        never model input and never requires a reentrant provider call.
        """
        invocation = invocation or Invocation()
        operation_id = new_id("op")
        ledger = Ledger()
        first_delivery = False
        hook_entered = False
        try:
            arguments = validate(tool, args)
            if invocation.invocation_id is not None:
                previous = await self.redelivery.lookup(invocation.invocation_id, tool, arguments)
                if previous is not None:
                    return copy.deepcopy(previous)
                first_delivery = True
            working = copy.deepcopy(arguments)
            refusal: Json | None = None
            if before_settings is not None and tool == "pl_control" and working["command"] == "settings":
                if self._closed:
                    raise Unavailable("provider_closed")
                hook_entered = True
                refusal = await before_settings(working)
                if refusal is None:
                    working = validate(tool, working)
                    if working["command"] != "settings":
                        raise invalid("De instellingenvoorbereiding mag de opdracht niet vervangen.")
            response = copy.deepcopy(refusal) if refusal is not None else await self._dispatch(
                tool, working, operation_id, ledger, invocation
            )
        except asyncio.CancelledError:
            if first_delivery and hook_entered:
                interrupted = PLError(
                    "outcome_unknown",
                    "De instellingenvoorbereiding is onderbroken; controleer de voorkeurstatus voordat u opnieuw instelt.",
                    retry="after_user_action", reason="settings_preparation_interrupted",
                ).envelope(operation_id=operation_id, effects=ledger.effects, revisions=self.revisions())
                self.redelivery.store(cast(str, invocation.invocation_id), interrupted)
            raise
        except PLError as exc:
            response = exc.envelope(
                operation_id=operation_id, effects=ledger.effects, revisions=self.revisions()
            )
        except Unavailable as exc:
            response = self._ok(
                "unavailable",
                reason=exc.reason,
                operation_id=operation_id,
                effects=ledger.to_json(),
                **exc.details,
            )
        except Clarify as exc:
            response = self._ok(
                "needs_clarification",
                reason=exc.reason,
                operation_id=operation_id,
                effects=ledger.to_json(),
                **exc.details,
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            response = PLError(
                "storage_error" if isinstance(exc, OSError) else "source_error",
                "Lokale Passend Lezen-status kon niet worden verwerkt.",
                details={"exception_type": type(exc).__name__},
            ).envelope(operation_id=operation_id, effects=ledger.effects, revisions=self.revisions())
        except Exception as exc:
            if not hook_entered:
                raise
            response = PLError(
                "source_error", "De vertrouwde instellingenvoorbereiding kon niet worden afgerond.",
                reason="settings_preparation_failed", details={"exception_type": type(exc).__name__},
            ).envelope(operation_id=operation_id, effects=ledger.effects, revisions=self.revisions())
        response.setdefault("operation_id", operation_id)
        response.setdefault("effects", ledger.to_json())
        if first_delivery:
            self.redelivery.store(cast(str, invocation.invocation_id), copy.deepcopy(response))
        return response

    async def _dispatch(
        self, tool: str, args: Json, operation_id: str, ledger: Ledger, invocation: Invocation
    ) -> Json:
        if self._closed:
            raise Unavailable("provider_closed")
        if tool in {"pl_listen", "pl_library"}:
            narration = cast(Json, args.get("narration", {}))
            if narration.get("kind") == "tts":
                self._check_reserved_voice(cast(str | None, narration.get("voice_id")))
        if tool == "pl_control":
            return self._control(args, ledger, invocation)
        if tool == "pl_status":
            return self._status(args)
        if tool == "pl_history":
            return self._history(args, operation_id, invocation)
        if tool == "pl_browse" and (args["action"] == "back" or "cursor" in args or "list_id" in args):
            return self._browse_local(args)
        if tool == "pl_library" and (
            args.get("action") == "delete"
            or ("confirmation_id" in args and self._confirmation_action(tool, args) == "delete")
        ):
            return self._library_delete(args, operation_id)
        if tool == "pl_inspect" and "cursor" in args:
            return self._inspect_continue(args)
        kinds: dict[str, JobKind] = {
            "pl_browse": "discovery",
            "pl_inspect": "inspection",
            "pl_listen": "preparation",
            "pl_lending": "lending",
            "pl_library": "preparation",
        }
        self.jobs.ensure_capacity()
        kind = kinds[tool]
        work = self._work(tool, args, operation_id, ledger, invocation)
        return await self.jobs.run(
            tool=tool,
            kind=kind,
            operation_id=operation_id,
            origin_call_id=invocation.call_id,
            ledger=ledger,
            work=work,
            inline_seconds=self.config.inline_seconds,
            accepted=lambda job: self._ok(
                "accepted",
                job_id=job.job_id,
                operation_id=operation_id,
                stage=job.stage,
                progress={"completed": job.completed_units, "total": job.total_units},
                effects=ledger.to_json(),
                playing=False,
            ),
        )

    def _confirmation_action(self, tool: str, args: Json) -> str | None:
        try:
            row = self.refs.confirmations.get(cast(str, args["confirmation_id"]))
        except Unavailable:
            return None
        return row.action if row.tool == tool else None

    def _work(
        self, tool: str, args: Json, operation_id: str, ledger: Ledger, invocation: Invocation
    ) -> Callable[[Job], Any]:
        """Prepare a job body; listen/play reserves pending ownership *now*, at invocation."""
        if "target" in args:
            args["target"] = self._freeze_target(cast(Json, args["target"]), invocation)
        if tool == "pl_listen":
            if "confirmation_id" in args:
                confirmation = self.refs.consume(tool, cast(str, args["confirmation_id"]))
                args = copy.deepcopy(cast(Json, confirmation.plan["args"]))
                args["_confirmed"] = confirmation.binding
            expected = args.get("expected_playback_revision")
            if expected is not None and expected != self.reader.revision:
                raise Clarify("state_changed", playback=self.reader.playback())
            generation: int | None = None
            if args["mode"] in {"play", "sample"}:
                kind = self._guess_kind(cast(Json, args["target"]))
                ticket = self.host.request_start(kind, invocation.activation)
                generation = self.reader.reserve(job_id=None, ticket=ticket, kind=kind).generation
                if "timer" in args:
                    self._timer_for_pending(cast(Json, args["timer"]))
            elif self.reader.pending is not None and self.reader.pending.replacing:
                raise Clarify("state_changed", detail="replacement_pending")

            async def listen(job: Job) -> Json:
                if (
                    generation is not None
                    and self.reader.pending is not None
                    and self.reader.pending.generation == generation
                ):
                    self.reader.pending.job_id = job.job_id
                try:
                    return await self._listen(args, job, operation_id, generation, invocation)
                finally:
                    if generation is not None and self.reader.pending is not None:
                        pending = self.reader.pending
                        if pending.generation == generation and not self._awaiting_start(generation):
                            self.reader.release_pending(generation)

            return listen
        if tool == "pl_browse":
            initiating = self.browse.revision

            async def browse(job: Job) -> Json:
                return await self._browse(args, initiating, job)

            return browse
        if tool == "pl_inspect":

            async def inspect(job: Job) -> Json:
                return await self._inspect(args, job)

            return inspect
        if tool == "pl_lending":

            async def lending(job: Job) -> Json:
                return await self._lending(args, job, operation_id)

            return lending

        async def library(job: Job) -> Json:
            return await self._library(args, job, operation_id)

        return library

    def _freeze_target(self, target: Json, invocation: Invocation) -> Json:
        """Freeze local selectors at invocation, before a background task can yield."""
        if "sequence" in target:
            return {"sequence": [self._freeze_target(member, invocation)
                                 for member in cast(list[Json], target["sequence"])]}
        if not self.resolver.needs_network(target):
            selection = self._run_sync(self.resolver.resolve(
                target, network=False, at=invocation.input_at,
            ))
            return {"selection_id": selection.selection_id}
        return target

    def _awaiting_start(self, generation: int) -> bool:
        """A committed pending start still waits for resume (inhibited) or conversation close."""
        pending = self.reader.pending
        return pending is not None and pending.generation == generation and pending.replacing

    def _guess_kind(self, target: Json) -> Literal["book", "newspaper"]:
        if "sequence" in target:
            return self._guess_kind(cast(list[Json], target["sequence"])[0])
        if "query" in target:
            return "book" if cast(Json, target["query"])["kind"] == "books" else "newspaper"
        if "selection_id" in target:
            selection = self.refs.selections.get(cast(str, target["selection_id"]))
            if selection.members:
                return content_kind(self.refs.entity(selection.members[0]))
        if "ids" in target:
            identifier = cast(list[str], target["ids"])[0]
            if self.refs.known(identifier):
                return content_kind(self.refs.entity(identifier))
            record = self.artifacts.get(identifier)
            if record is not None:
                return "book" if record.kind.startswith("book") else "newspaper"
        if target.get("context") in {"playing", "interruption"} and self.reader.current:
            return self.reader.current.kind
        return "book"

    def _timer_for_pending(self, timer: Json) -> None:
        pending = self.reader.pending
        if pending is not None and timer["kind"] == "after" and timer.get("from", "now") == "now":
            pending.deadline = self.clock.monotonic() + float(timer["seconds"])

    # ================================================================== failures
    def _job_failure(self, job: Job, exc: BaseException) -> Json:
        if isinstance(exc, PLError):
            self.failures.add({"at": self.clock.now().isoformat(), "code": exc.code, "job_id": job.job_id})
            return exc.envelope(
                operation_id=job.operation_id, effects=job.ledger.effects, revisions=self.revisions()
            )
        if isinstance(exc, Unavailable):
            job.state = "completed"
            return self._ok(
                "unavailable",
                reason=exc.reason,
                operation_id=job.operation_id,
                effects=job.ledger.to_json(),
                **exc.details,
            )
        if isinstance(exc, Clarify):
            job.state = "completed"
            return self._ok(
                "needs_clarification",
                reason=exc.reason,
                operation_id=job.operation_id,
                effects=job.ledger.to_json(),
                **exc.details,
            )
        # Never reflect remote error strings: they may carry headers or licensed text.
        self.failures.add(
            {"at": self.clock.now().isoformat(), "code": "source_error", "job_id": job.job_id}
        )
        return PLError(
            "storage_error" if isinstance(exc, OSError) else "source_error",
            "De Passend Lezen-opdracht kon niet worden voltooid.",
            details={"exception_type": type(exc).__name__},
        ).envelope(operation_id=job.operation_id, effects=job.ledger.effects, revisions=self.revisions())

    def _reader_event(self, event: Json) -> None:
        queue = self.jobs.events
        if queue.full():
            try:
                queue.get_nowait()
                self.jobs.dropped_events += 1
            except asyncio.QueueEmpty:
                pass
        queue.put_nowait(event)

    # ================================================================== host content seam
    def interrupt(self) -> None:
        """Wake/barge-in: silence before any cloud work; inhibits pending autoplay."""
        self.reader.interrupt()

    def has_resumable(self, kind: str | None = None) -> bool:
        current = self.reader.current
        if current is not None and (kind is None or current.kind == kind):
            return current.state == "ready" or self.reader.pending is not None
        return False

    def content_snapshot(self) -> Json:
        return {"playback": self.reader.playback(), "queue": self.reader.queue_projection()}

    def content_players(
        self, unavailable: Callable[[str], Exception]
    ) -> tuple[ContentFacade, ContentFacade]:
        """Book and newspaper ``ContentPlayer`` views for ``ContentHost.register``.

        ``unavailable`` builds the host's ``ContentUnavailable`` from a Dutch reason.
        """
        return ContentFacade(self, "book", unavailable), ContentFacade(self, "newspaper", unavailable)

    def poll_timers(self) -> None:
        self.reader.poll_timers()

    def _active_kind(self) -> str | None:
        if self.reader.current is not None:
            return self.reader.current.kind
        return self.reader.pending.kind if self.reader.pending is not None else None

    # ================================================================== control
    def _control(self, args: Json, ledger: Ledger, invocation: Invocation) -> Json:
        reader = self.reader
        command = cast(str, args["command"])
        expected = args.get("expected_playback_revision")
        if expected is not None and expected != reader.revision and command not in {"pause", "stop"}:
            raise Clarify("state_changed", playback=reader.playback())
        changed: list[str] = []
        extra: Json = {}
        kind = self._active_kind()
        if command == "pause":
            stopped = reader.pause()
            if kind is not None:
                self.host.pause(kind)
            ledger.add("playback_paused", [], "committed", "audio_stopped" if stopped else "already_silent")
        elif command == "stop":
            outcome = reader.stop(clear_queue=bool(args.get("clear_queue", False)))
            if kind is not None:
                self.host.pause(kind)
            changed = cast(list[str], outcome["cleared_queue_item_ids"])
            if self._lookahead is not None and args.get("clear_queue"):
                self._lookahead.cancel()
            ledger.add(
                "playback_stopped",
                changed,
                "committed",
                "audio_stopped" if outcome["stopped_audio"] else "already_silent",
            )
        elif command == "resume":
            position = cast(Json | None, args.get("position"))
            extra["start"] = reader.resume(
                cast(str, position["kind"]) if position else None, invocation.activation
            )
        elif command == "restart":
            item = reader.current
            if item is None:
                raise Unavailable("missing_context", detail="nothing_playing")
            reader.seek_to(item.range_start or 0.0)
        elif command == "undo_seek":
            reader.undo_seek()
        elif command == "seek":
            extra["position_source_seconds"] = self._seek(args, activation=invocation.activation)
        elif command == "replay":
            extra["replay"] = reader.replay(float(args.get("seconds", 10)), activation=invocation.activation)
        elif command == "settings":
            extra["settings"] = self._settings(args)
        elif command == "timer":
            reader.set_timer(self._timer(cast(Json, args["timer"])))
        elif command == "skip":
            changed = reader.skip(activation=invocation.activation)
        elif command == "queue_remove":
            ids = cast(list[str], args["queue_item_ids"])
            reader.remove(ids)
            changed = ids
        elif command == "queue_clear":
            changed = reader.clear()
        elif command == "cancel_job":
            extra["jobs"] = self._cancel_jobs(args, ledger)
        return self._ok(
            playback=reader.playback(),
            queue=reader.queue_projection(),
            changed_queue_item_ids=changed,
            effects=ledger.to_json(),
            **extra,
        )

    def _timer(self, timer: Json) -> Timer | None:
        kind = timer["kind"]
        if kind == "off":
            return None
        if kind == "boundary":
            unit = cast(str, timer["unit"])
            current = self.reader.current
            if current is None:
                raise Unavailable("missing_context", detail="nothing_playing")
            if unit in {"chapter", "book"} and current.kind != "book":
                raise Unavailable("unsupported_capability", detail=f"{unit}_boundary_needs_book")
            if unit in {"article", "edition"} and current.kind != "newspaper":
                raise Unavailable("unsupported_capability", detail=f"{unit}_boundary_needs_newspaper")
            return Timer(kind="boundary", unit=unit)
        seconds = int(timer["seconds"])
        origin = cast(Literal["now", "playback_start"], timer.get("from", "now"))
        deadline = self.clock.monotonic() + seconds if origin == "now" else None
        if origin == "playback_start" and self.reader.player.is_playing():
            deadline = self.clock.monotonic() + seconds
        return Timer(kind="after", seconds=seconds, origin=origin, deadline=deadline)

    def _seek(self, args: Json, *, activation: object | None = None) -> float:
        reader = self.reader
        item = reader.current
        if item is None or item.artifact_id is None:
            raise Unavailable("missing_context", detail="nothing_playing")
        record = self.artifacts.get(item.artifact_id)
        if record is None:
            raise Unavailable("not_offline_ready", entity_id=item.entity_id)
        if "relative_seconds" in args:
            here = reader.position() or 0.0
            return reader.seek_to(here + float(args["relative_seconds"]))
        if "position" in args:
            return reader.seek_to(self._position_seconds(item, record, cast(Json, args["position"])))
        step = cast(Json, args["step"])
        unit = cast(str | None, step.get("unit")) or reader.settings.navigation_unit
        direction = cast(str, step["direction"])
        if unit == "seconds":
            delta = reader.settings.step_seconds
            here = reader.position() or 0.0
            if direction == "start":
                raise Unavailable("unsupported_capability", detail="seconds_have_no_start")
            return reader.seek_to(here + (delta if direction == "next" else -delta))
        if unit in {"article", "group"}:
            if direction == "next" and unit == "article":
                reader.skip(activation=activation)
                return reader.position() or 0.0
            raise Unavailable("unsupported_capability", detail=f"use_pl_listen_neighbor_{unit}")
        starts = self._structure_starts(record, unit)
        here = reader.position() or 0.0
        if direction == "start":
            earlier = [s for s in starts if s <= here + 1e-6]
            if not earlier:
                raise Unavailable("end_of_scope", unit=unit)
            return reader.seek_to(max(earlier))
        if direction == "next":
            later = [s for s in starts if s > here + 0.1]
            if not later:
                raise Unavailable("end_of_scope", unit=unit)
            return reader.seek_to(min(later))
        current_start = max((s for s in starts if s <= here + 1e-6), default=None)
        earlier = [s for s in starts if current_start is not None and s < current_start - 1e-6]
        if not earlier:
            raise Unavailable("end_of_scope", unit=unit)
        return reader.seek_to(max(earlier))

    @staticmethod
    def _structure_starts(record: ArtifactRecord, unit: str) -> list[float]:
        if unit in {"part", "chapter", "page"}:
            nodes = [
                float(node["start_seconds"])
                for node in cast(list[Json], record.metadata.get("nodes", []))
                if node.get("kind") == unit
            ]
            if not nodes:
                raise Unavailable("unsupported_capability", detail=f"no_{unit}_structure")
            return sorted(nodes)
        alignment = cast(list[list[Any]], record.metadata.get("alignment", []))
        kinds = cast(Mapping[str, str], record.metadata.get("block_kinds", {}))
        wanted = "heading" if unit == "heading" else "body"
        starts = [float(seconds) for block, seconds in alignment if kinds.get(block) == wanted]
        if not starts:
            raise Unavailable("unaligned_audio", alternatives=["seconds", "start"])
        return sorted(starts)

    def _position_seconds(self, item: PlanItem, record: ArtifactRecord, position: Json) -> float:
        kind = cast(str, position["kind"])
        duration = record.duration_seconds or 0.0
        if kind == "start":
            return item.range_start or 0.0
        if kind in {"saved", "interruption"}:
            if kind == "interruption":
                anchor = self.reader.interruption
                if not anchor or anchor.get("entity_id") != item.entity_id:
                    raise Unavailable("missing_context", context="interruption")
                return float(anchor["seconds"])
            saved = self.history.get(item.entity_id)
            if saved is None or saved.seconds is None:
                raise Unavailable("missing_context", detail="no_saved_position")
            if not self._same_rendition(saved.identity, record):
                raise Unavailable("source_change_position", alternatives=["start", "block"])
            return saved.seconds
        if kind == "seconds":
            return float(position["value"])
        if kind == "percent":
            if not duration:
                raise Unavailable("availability_unknown", detail="unknown_duration")
            return duration * float(position["value"]) / 100.0
        nodes = cast(list[Json], record.metadata.get("nodes", []))
        if kind == "node":
            wanted = cast(str, position["node_id"])
            for node in nodes:
                node_entity = entity_id(SourceKey("node", (*item.identity.source_key, str(node["node_id"]))))
                if wanted in {node_entity, node["node_id"]}:
                    return float(node["start_seconds"])
            raise Unavailable("expired_reference", reference=wanted)
        if kind == "page":
            pages = [n for n in nodes if n.get("kind") == "page" and n.get("label") == position["label"]]
            if not pages:
                raise Unavailable("unsupported_capability", detail="no_matching_page_marker")
            return float(pages[0]["start_seconds"])
        if kind == "path":
            segments = [s.casefold() for s in cast(list[str], position["segments"])]
            hits = [
                n
                for n in nodes
                if [str(p).casefold() for p in cast(list[str], n.get("path", []))][-len(segments) :]
                == segments
            ]
            if len(hits) > 1:
                raise Clarify(
                    "ambiguous_anchor",
                    candidates=[{"node_id": n["node_id"], "path": n.get("path")} for n in hits],
                )
            if not hits:
                raise Unavailable("unsupported_capability", detail="no_matching_path")
            return float(hits[0]["start_seconds"])
        alignment = {str(b): float(s) for b, s in cast(list[list[Any]], record.metadata.get("alignment", []))}
        if kind == "block":
            if position["version_id"] != record.source_version:
                raise Unavailable("source_change_position", detail="other_version")
            if position["block_id"] not in alignment:
                raise Unavailable("unaligned_audio", alternatives=["seconds", "start"])
            return alignment[cast(str, position["block_id"])]
        blocks = self._text_blocks(item)
        matches = [b for b in blocks if text_matches('"' + cast(str, position["text"]) + '"', b.text)]
        if len(matches) > 1:
            raise Clarify("ambiguous_anchor", candidates=[b.block_id for b in matches])
        if not matches or matches[0].block_id not in alignment:
            raise Unavailable("unaligned_audio", alternatives=["seconds", "start"])
        return alignment[matches[0].block_id]

    def _text_blocks(self, item: PlanItem) -> list[TextBlock]:
        record = self.artifacts.find(item.owner_id, "article_text")
        if record is None:
            return []
        return self._read_blocks(record)

    def _read_blocks(self, record: ArtifactRecord) -> list[TextBlock]:
        path = self.artifacts.path(record.artifact_id) / "text.json"
        rows = cast(list[Json], json.loads(path.read_text(encoding="utf-8"))["blocks"])
        return [TextBlock(r["block_id"], r["kind"], r["text"]) for r in rows]

    @staticmethod
    def _same_rendition(identity: Identity, record: ArtifactRecord) -> bool:
        if identity.artifact_id == record.artifact_id:
            return True
        return (
            record.narration is None and identity.narration is None
            and identity.source_version is not None and identity.source_version == record.source_version
        )

    def _settings_match(self, scope: str) -> bool:
        current_kind = self.reader.current.kind if self.reader.current else None
        return scope == "item" or (
            current_kind is not None and (scope == "all_defaults" or scope == f"{current_kind}_default")
        )

    def _default_speed(self, owner: Literal["book", "newspaper"]) -> float:
        self._require_preference(owner)
        value = float(self.history.defaults(owner).get("speed", 1.0))
        if not 0.5 <= value <= 2.0:
            raise Clarify("unsupported_saved_speed", preference=owner, saved_speed=value)
        return value

    def _settings_values(self, args: Json) -> Json:
        scope = cast(str, args.get("scope", "item"))
        values: Json = {}
        if "speed" in args:
            values["speed"] = float(args["speed"])
        elif "speed_delta" in args:
            baseline = self.reader.settings.speed
            if scope in {"book_default", "newspaper_default"}:
                baseline = self._default_speed(cast(Literal["book"], scope.removesuffix("_default")))
            elif scope == "all_defaults":
                book, newspaper = self._default_speed("book"), self._default_speed("newspaper")
                if book != newspaper:
                    raise Clarify("ambiguous_default_speed", defaults={"book": book, "newspaper": newspaper},
                                  prompt="Boeken en kranten hebben verschillende standaardsnelheden; kies een soort.")
                baseline = book
            values["speed"] = clamp_speed(baseline + float(args["speed_delta"]))
        if "volume" in args:
            values["volume"] = float(args["volume"])
        elif "volume_delta" in args:
            self._require_preference("speech_volume")
            baseline = self._speech_volume if self._speech_volume is not None else self.reader.settings.volume
            values["volume"] = min(1.0, max(0.0, baseline + float(args["volume_delta"])))
        for key in ("after_item", "navigation_unit", "step_seconds"):
            if key in args:
                values[key] = args[key]
        return values

    def _settings(self, args: Json) -> Json:
        reader = self.reader
        scope = cast(str, args.get("scope", "item"))
        values = self._settings_values(args)
        applies_now = self._settings_match(scope)
        speed_applies = applies_now
        if "volume" in values:
            self._speech_volume = float(values["volume"])
            applies_now = True
        if scope != "item":
            owners = ["book", "newspaper"] if scope == "all_defaults" else [scope.removesuffix("_default")]
            for owner in owners:
                self.history.set_defaults(cast(Literal["book"], owner), values)
        elif reader.current is not None:
            self.history.set_item_settings(reader.current.entity_id, values)
        if applies_now:
            reader.apply_settings(
                speed=cast(float | None, values.get("speed")) if speed_applies else None,
                volume=cast(float | None, values.get("volume")),
            )
            for key in ("after_item", "navigation_unit", "step_seconds"):
                if speed_applies and key in values:
                    setattr(reader.settings, key, values[key])
            reader.revision += 1
            reader.snapshot_plan()
        return {
            "speech_volume": self._speech_volume,
            "scope": scope,
            "applied_now": applies_now,
            "values": values,
            "effective": reader.settings.to_json(),
        }

    def _cancel_jobs(self, args: Json, ledger: Ledger) -> list[Json]:
        if "job_id" in args:
            jobs = [self.jobs.get(cast(str, args["job_id"]))]
            if jobs[0] is None:
                raise Unavailable("expired_reference", reference=args["job_id"])
        else:
            # Frozen at invocation: only currently active own preparation jobs.
            jobs = [job for job in self.jobs.active() if job.kind == "preparation"]
        outcomes: list[Json] = []
        for job in jobs:
            assert job is not None
            outcome = self.jobs.cancel(job.job_id)
            pending = self.reader.pending
            if pending is not None and pending.job_id == job.job_id:
                self.reader.fence()
                self.reader.revision += 1
            outcomes.append(
                {
                    "job_id": job.job_id,
                    "outcome": outcome,
                    "committed_effects": [
                        e.to_json() for e in job.ledger.effects if e.state != "not_committed"
                    ],
                    "artifact_ids": list(job.artifact_ids),
                }
            )
            ledger.add("job_cancellation", [job.job_id], "committed", outcome)
        if "scope" in args and self._lookahead is not None and not self._lookahead.done():
            self._lookahead.cancel()
            outcomes.append({"job_id": "lookahead", "outcome": "cancelling"})
        return outcomes

    # ================================================================== status
    def _status(self, args: Json) -> Json:
        if "cursor" in args:
            cursor = self.refs.cursors.get(cast(str, args["cursor"]))
            if cursor.kind != "status":
                raise invalid("Deze cursor hoort niet bij een statusvraag.")
            limit = int(args.get("limit", cursor.payload["limit"]))
            return self._status_window(cast(Json, cursor.payload["full"]), cursor.payload["include"], cursor.offset, limit, cursor.payload)
        include = cast(list[str], args.get("include", ["browse", "playback", "queue", "jobs"]))
        limit = int(args.get("limit", 5))
        member_ids: set[str] | None = None
        if "target" in args:
            selection = self._resolve_local(cast(Json, args["target"]))
            member_ids = set(selection.members)
        full: Json = {}
        for section in include:
            if section == "browse":
                full["browse"] = self.browse.to_json()
            elif section == "playback":
                full["playback"] = self.reader.playback()
            elif section == "queue":
                rows = self.reader.queue_projection()["items"]
                full["queue"] = [r for r in rows if member_ids is None or r["entity_id"] in member_ids]
            elif section == "jobs":
                rows = [job.public() for job in self.jobs.jobs.values()]
                if "job_id" in args:
                    rows = [r for r in rows if r["job_id"] == args["job_id"]]
                if "operation_id" in args:
                    rows = [r for r in rows if r["operation_id"] == args["operation_id"]]
                full["jobs"] = list(reversed(rows))
            elif section == "assets":
                rows = [r.public() for r in self.artifacts.records()]
                full["assets"] = [r for r in rows if member_ids is None or r["owner_id"] in member_ids]
            elif section == "history":
                records = self.history.records(sorted(member_ids) if member_ids else None)
                full["history"] = [self._progress_json(r) for r in records]
            elif section == "lending":
                full["lending"] = {
                    "collection_revision": self.collection_revision,
                    "unreconciled_operations": [
                        {"operation_id": op_id, "action": op.action}
                        for op_id, op in self.operations.items()
                        if op.unresolved
                    ],
                    "note": "cached_only_no_fresh_check",
                }
            elif section == "access":
                full["access"] = {"cached": copy.deepcopy(self.access_cache), "fresh_check": False}
            elif section == "storage":
                full["storage"] = self.retention.snapshot()
            elif section == "capabilities":
                full["capabilities"] = self._capabilities()
        if "operation_id" in args and "jobs" not in include:
            op = self.operations.get(cast(str, args["operation_id"]))
            full["operation"] = None if op is None else {"action": op.action, "effects": op.ledger.to_json()}
        payload: Json = {"include": include, "limit": limit, "full": full}
        return self._status_window(full, include, 0, limit, payload)

    def _status_window(self, full: Json, include: list[str], offset: int, limit: int, payload: Json) -> Json:
        result = self._ok(as_of=self.clock.now().isoformat())
        more = False
        for key, value in full.items():
            if isinstance(value, list):
                rows = cast(list[Json], value)
                result[key] = {"items": rows[offset : offset + limit], "total": len(rows)}
                more = more or len(rows) > offset + limit
            else:
                result[key] = value
        result["next_cursor"] = (
            self.refs.cursor("status", payload["include"], offset + limit, payload).cursor_id if more else None
        )
        return result

    def _capabilities(self) -> Json:
        return {
            "narration": {
                "model": TTS_MODEL,
                "voices": list(self.narrator.voices),
                "profiles": list(self.narrator.profiles),
                "default_voice": self.config.default_voice,
                "default_profile": self.config.default_profile,
                "generation_policy": "authorized" if self.config.tts_authorized else "policy_required",
                "price": "configured" if self.config.tts_price_per_million_chars is not None else "unknown",
            },
            "speed": {"minimum": 0.5, "maximum": 2.0},
            "book_transcript": "unavailable",
            "renewal": "conditional_on_source_capability",
            "page_alignment": "only_with_daisy_page_markers",
            "paragraph_alignment": "only_with_generated_block_alignment",
            "spoken_newspaper_playback": "unavailable",
            "remote_sync": "unavailable",
            "scheduler": "unavailable",
            "source_preview": "conditional_on_source",
        }

    def _progress_json(self, record: Any) -> Json:
        identity = cast(Identity, record.identity)
        return {
            "entity_id": identity.entity_id,
            "type": identity.entity_type,
            "label": identity.label,
            "owner_id": identity.owner_id,
            "publication": identity.publication,
            "edition_date": identity.edition_date,
            "artifact_id": identity.artifact_id,
            "source_version": identity.source_version,
            "position_source_seconds": record.seconds,
            "anchor": record.anchor,
            "completion": record.completion,
            "origin": record.origin,
            "updated_at": record.updated_at.isoformat()
            if hasattr(record.updated_at, "isoformat")
            else record.updated_at,
        }

    # ================================================================== local resolution
    def _resolve_local(self, target: Json) -> Selection:
        """Resolve without network for status/history (contexts, ids, local collections)."""
        if self.resolver.needs_network(target):
            raise Unavailable("network_required", alternatives=["pl_browse"])
        loop_result = self._run_sync(self.resolver.resolve(target, network=False))
        return loop_result

    @staticmethod
    def _run_sync(coroutine: Any) -> Selection:
        """Drive a coroutine that performs no awaits on I/O (local resolution only)."""
        try:
            coroutine.send(None)
        except StopIteration as done:
            return cast(Selection, done.value)
        coroutine.close()
        raise Unavailable("network_required")

    # ================================================================== history
    def _history(self, args: Json, operation_id: str, invocation: Invocation) -> Json:
        if "confirmation_id" in args:
            confirmation = self.refs.consume("pl_history", cast(str, args["confirmation_id"]))
            frozen = cast(Json, confirmation.plan["args"])
            binding = self._history_binding(cast(list[str], confirmation.plan["ids"]))
            if canonical(binding) != confirmation.binding:
                raise Clarify("state_changed", detail="confirmation_scope_changed")
            return self._history_apply(frozen, cast(list[str], confirmation.plan["ids"]), operation_id, invocation)
        action = cast(str, args["action"])
        if action == "show":
            return self._history_show(args)
        if action in {"rename_bookmark", "delete_bookmark"}:
            bookmark = self._bookmark_from_target(cast(Json, args["target"]))
            if action == "rename_bookmark":
                renamed = self.history.rename_bookmark(bookmark.bookmark_id, cast(str, args["name"]))
                return self._ok(bookmark=self._bookmark_json(renamed), affected_ids=[bookmark.bookmark_id])
            self.history.delete_bookmark(bookmark.bookmark_id)
            return self._ok(affected_ids=[bookmark.bookmark_id], deleted=True)
        selection = self._resolve_local(cast(Json, args["target"]))
        if not selection.coverage.membership_complete:
            raise Clarify("partial_selection", coverage=selection.coverage.to_json())
        ids = list(selection.members)
        if action == "bookmark":
            return self._history_bookmark(args, selection)
        destructive = action == "forget" or (action == "mark" and args.get("state") == "unheard")
        if destructive and len(ids) > 1:
            binding = self._history_binding(ids)
            confirmation = self.refs.confirm("pl_history", action, binding, {"args": args, "ids": ids})
            return self._ok(
                "confirmation_required",
                confirmation_id=confirmation.confirmation_id,
                action=action,
                affected_ids=ids,
                count=len(ids),
                expires_in_seconds=300,
            )
        return self._history_apply(args, ids, operation_id, invocation)

    def _history_binding(self, ids: list[str]) -> Json:
        return {
            "ids": ids,
            "records": [self._progress_json(r) for r in self.history.records(ids)],
            "bookmarks": sorted(
                b.bookmark_id
                for b in self.history.bookmarks()
                if any(m.entity_id in ids for m in b.members)
            ),
        }

    def _history_apply(
        self, args: Json, ids: list[str], operation_id: str, invocation: Invocation, *,
        actor: str = "user_via_agent", identities: Sequence[Identity] | None = None,
        expected_revision: int | None = None,
    ) -> Json:
        provenance: Json = {
            "operation_id": operation_id,
            "actor": actor,
            "call_id": invocation.call_id,
            "tool": "pl_history",
        }
        if args["action"] == "forget":
            outcome = self.history.forget(ids, provenance=provenance)
            return self._ok(affected_ids=ids, forgotten=outcome)
        identities = identities if identities is not None else [self._identity(identifier) for identifier in ids]
        records = self.history.mark(
            identities, cast(Literal["completed"], args["state"]), provenance=provenance,
            expected_revision=expected_revision,
        )
        return self._ok(
            affected_ids=ids,
            records=[self._progress_json(r) for r in records],
            note="Lokale markering; leningen en afspelen blijven ongewijzigd.",
        )

    def _identity(self, identifier: str) -> Identity:
        current = self.reader.current
        if current is not None and current.entity_id == identifier:
            return current.identity
        record = self.history.get(identifier)
        if record is not None:
            return record.identity
        entity = self.refs.entity(identifier)
        owner = entity_id(entity.parent) if entity.parent is not None and entity.key.type == "node" else None
        return identity_for(entity, owner_id=owner)

    def _history_show(self, args: Json) -> Json:
        if "cursor" in args:
            cursor = self.refs.cursors.get(cast(str, args["cursor"]))
            if cursor.kind != "history":
                raise invalid("Deze cursor hoort niet bij de luistergeschiedenis.")
            limit = int(args.get("limit", cursor.payload["limit"]))
            return self._history_window(cursor.payload, cursor.offset, limit)
        ids: list[str] | None = None
        if "target" in args:
            ids = list(self._resolve_local(cast(Json, args["target"])).members)
        view = cast(str, args.get("view", "all"))
        payload: Json = {"limit": int(args.get("limit", 5)), "progress": [], "bookmarks": []}
        if view in {"progress", "all"}:
            payload["progress"] = [self._progress_json(r) for r in self.history.records(ids)]
        if view in {"bookmarks", "all"}:
            payload["bookmarks"] = [
                self._bookmark_json(b)
                for b in self.history.bookmarks()
                if ids is None or b.owner_id in ids or any(m.entity_id in ids for m in b.members)
            ]
        return self._history_window(payload, 0, int(payload["limit"]))

    def _history_window(self, payload: Json, offset: int, limit: int) -> Json:
        progress = cast(list[Json], payload["progress"])
        bookmarks = cast(list[Json], payload["bookmarks"])
        more = len(progress) > offset + limit or len(bookmarks) > offset + limit
        return self._ok(
            progress={"items": progress[offset : offset + limit], "total": len(progress)},
            bookmarks={"items": bookmarks[offset : offset + limit], "total": len(bookmarks)},
            scope="local_listening_history",
            next_cursor=self.refs.cursor("history", "history", offset + limit, payload).cursor_id
            if more
            else None,
        )

    def _bookmark_from_target(self, target: Json) -> Any:
        if "bookmark_id" in target:
            bookmark = self.history.bookmark(cast(str, target["bookmark_id"]))
            if bookmark is None:
                raise Unavailable("expired_reference", reference=target["bookmark_id"])
            return bookmark
        found = self.history.find_bookmarks(cast(str, target["bookmark_name"]), cast(str | None, target.get("owner_id")))
        if not found:
            raise Unavailable("expired_reference", reference=target["bookmark_name"])
        if len(found) > 1:
            raise Clarify(
                "duplicate_bookmark_name",
                candidates=[self._bookmark_json(b) for b in found],
            )
        return found[0]

    def _bookmark_json(self, bookmark: Any) -> Json:
        return {
            "bookmark_id": bookmark.bookmark_id,
            "name": bookmark.name,
            "owner_id": bookmark.owner_id,
            "members": [m.entity_id for m in bookmark.members],
            "position": bookmark.position,
            "revision": bookmark.revision,
        }

    def _history_bookmark(self, args: Json, selection: Selection) -> Json:
        current = self.reader.current
        target = cast(Json, args["target"])
        position: Json | None = None
        members: list[Identity]
        if target.get("context") in {"playing", "interruption"} and current is not None:
            seconds = self.reader.position()
            if target["context"] == "interruption" and self.reader.interruption:
                seconds = float(self.reader.interruption["seconds"])
            position = {
                "entity_id": current.entity_id,
                "artifact_id": current.artifact_id,
                "source_version": current.identity.source_version,
                "seconds": seconds,
            }
            members = [current.identity]
            owner = current.owner_id if current.kind == "book" else (current.parent_id or current.entity_id)
        else:
            members = [self._identity(identifier) for identifier in selection.members]
            owner = members[0].owner_id
        bookmark = self.history.add_bookmark(cast(str | None, args.get("name")), owner, members, position)
        return self._ok(bookmark=self._bookmark_json(bookmark), affected_ids=[bookmark.bookmark_id])

    # ================================================================== browse
    def _browse_local(self, args: Json) -> Json:
        if args["action"] == "back":
            if not self.browse.back:
                raise Unavailable("missing_context", context="browse_back")
            selection_id, entity, view, edition_date = self.browse.back.pop()
            self.browse.selection_id, self.browse.entity_id = selection_id, entity
            self.browse.view, self.browse.edition_date = view, edition_date
            self.browse.revision += 1
            return self._ok(browse=self.browse.to_json(), browse_applied=True)
        if "list_id" in args:
            choice = self.refs.lists.get(cast(str, args["list_id"]))
            selection = self.refs.selections.get(choice.selection_id)
            return self._browse_result(args, selection, self.resolver.choice_projection(choice.list_id), applied=None)
        cursor = self.refs.cursors.get(cast(str, args["cursor"]))
        if cursor.kind != "browse":
            raise invalid("Deze cursor hoort niet bij bladeren.")
        selection = self.refs.selections.get(cast(str, cursor.payload["selection_id"]))
        choice = self.refs.window(
            selection, offset=cursor.offset, limit=int(args.get("limit", 5)), view=cast(str, cursor.payload["view"])
        )
        return self._browse_result(args, selection, self.resolver.choice_projection(choice.list_id), applied=None)

    def _browse_result(self, args: Json, selection: Selection, choices: Json, *, applied: bool | None, **extra: Any) -> Json:
        return self._ok(
            resolved_target={"selection_id": selection.selection_id},
            selection=selection.to_json(),
            coverage=selection.coverage.to_json(),
            choices=choices,
            browse=self.browse.to_json(),
            browse_applied=applied,
            **extra,
        )

    async def _browse(self, args: Json, initiating: int, job: Job) -> Json:
        network = args.get("access", "online_allowed") == "online_allowed"
        target = cast(Json, args.get("target", {"context": "browse"}))
        view = cast(str, args.get("view", "items"))
        limit = int(args.get("limit", 5))
        include = set(cast(list[str], args.get("include", [])))
        job.stage = "resolving"
        selection = await self.resolver.resolve(target, network=network)
        extra: Json = {}
        if view != "items":
            selection, extra = await self._browse_view(selection, view, network=network)
        choice = self.refs.window(selection, offset=0, limit=limit, view=view)
        choices = self.resolver.choice_projection(choice.list_id)
        if include & {"description", "availability", "loan", "capabilities"} and network:
            for row in cast(list[Json], choices["items"]):
                entity = self.refs.entity(cast(str, row["id"]))
                if entity.key.type == "book" and "description" in include:
                    detail = await self.source.book_detail(entity.key)
                    self.refs.remember(detail)
                    row["metadata"] = dict(detail.metadata)
                if "availability" in include or "loan" in include:
                    report = await self.source.access(entity.key)
                    row["access"] = self._access_json(row["id"], report)
        if "facets" in include:
            kind = "newspapers" if selection.root_type in {"edition", "article", "group", "publication"} else "books"
            extra["facets"] = dict(await self.source.facets(cast(Literal["books"], kind))) if network else None
        applied: bool | None = None
        if args["action"] == "open":
            applied = self.browse.revision == initiating
            if applied:
                self.browse.back.append(
                    (self.browse.selection_id, self.browse.entity_id, self.browse.view, self.browse.edition_date)
                )
                self.browse.selection_id = selection.selection_id
                self.browse.entity_id = selection.members[0] if len(selection.members) == 1 else None
                self.browse.view = view
                if len(selection.members) == 1:
                    entity = self.refs.entity(selection.members[0])
                    self.browse.edition_date = entity.edition_date or self.browse.edition_date
                self.browse.revision += 1
        return self._browse_result(args, selection, choices, applied=applied, **extra)

    async def _browse_view(self, selection: Selection, view: str, *, network: bool) -> tuple[Selection, Json]:
        if view == "facets":
            return selection, {}
        if len(selection.members) != 1:
            raise Clarify("ambiguous_target", prompt="Kies eerst één item.", selection=selection.to_json())
        entity = self.refs.entity(selection.members[0])
        if not network:
            raise Unavailable("network_required")
        if view == "contents" and entity.key.type == "book":
            nodes = await self.source.book_contents(entity.key)
            ids = [self.refs.remember(n) for n in nodes]
            return self.refs.select(ids, Coverage(len(ids), len(ids), scope="book_contents"), root_type="node"), {}
        if view in {"contents", "articles"} and entity.key.type in {"edition", "group"}:
            edition = entity if entity.key.type == "edition" else self.refs.entity(entity_id(cast(SourceKey, entity.parent)))
            contents = await self.source.edition_contents(edition.key)
            self.resolver._remember_contents(contents)  # pyright: ignore[reportPrivateUsage]
            edition_id = entity_id(edition.key)
            if view == "contents":
                rows = [entity_id(g.key) for g in contents.groups]
            else:
                rows = [
                    entity_id(a.key)
                    for a in contents.articles
                    if entity.key.type == "edition" or a.parent == entity.key
                ]
            coverage = Coverage(len(rows), len(rows), membership_complete=contents.complete, scope=view)
            return (
                self.refs.select(rows, coverage, root_type="group" if view == "contents" else "article",
                                 navigation_scope={r: edition_id for r in rows}),
                {},
            )
        if view == "formats" and entity.key.type == "publication":
            page = await self.source.newspapers("catalogue", (entity.label,), None)
            ids = [self.refs.remember(e) for e in page.entities if e.key.type == "publication_form"]
            return self.refs.select(ids, Coverage(len(ids), len(ids), scope="formats"), root_type="publication_form"), {}
        if view == "editions" and entity.key.type in {"publication", "publication_form", "subscription"}:
            if entity.publication is None or entity.format is None:
                raise Clarify("ambiguous_target", prompt="Kies eerst een vorm (ekt of gesproken).")
            from .ports import EditionRequest

            discovery = await self.source.discover_editions(
                entity.publication, entity.format, EditionRequest(mode="all_available")
            )
            if discovery.outcome == "failed":
                raise Unavailable("availability_unknown", detail=discovery.detail)
            ids = [self.refs.remember(e) for e in discovery.editions]
            return (
                self.refs.select(
                    ids,
                    Coverage(len(ids), len(ids), membership_complete=False, as_of=discovery.as_of.isoformat(), scope="editions"),
                    root_type="edition",
                ),
                {"editions_note": "bounded_source_enumeration"},
            )
        raise Unavailable("wrong_target_type", view=view, type=entity.key.type)

    # ================================================================== inspect
    async def _inspect(self, args: Json, job: Job) -> Json:
        network = args.get("access", "online_allowed") == "online_allowed"
        include = cast(list[str], args["include"])
        selection = await self.resolver.resolve(cast(Json, args["target"]), network=network)
        items: list[Json] = []
        text_rows: list[Json] = []
        members = list(selection.members)
        textual = {"lead", "body", "headings", "evidence"} & set(include)
        if textual:
            playables, _coverage = await self.resolver.expand(selection, network=network) if any(
                self.refs.entity(m).key.type in {"edition", "group"} for m in members
            ) else ([Playable(self.refs.entity(m), None, None) for m in members], selection.coverage)
            members = [entity_id(p.entity.key) for p in playables]
        for member in members:
            entity = self.refs.entity(member)
            row = describe(entity)
            if "description" in include and entity.key.type == "book" and network:
                detail = await self.source.book_detail(entity.key)
                self.refs.remember(detail)
                row["metadata"] = dict(detail.metadata)
            if "contents" in include:
                row["contents"] = await self._inspect_contents(entity, network=network)
            if "access" in include or "loan" in include:
                if network and (args.get("freshness") == "refresh" or member not in self.access_cache):
                    report = await self.source.access(entity.key)
                    row["access"] = self._access_json(member, report)
                else:
                    row["access"] = self.access_cache.get(member, {"entitled": None, "checked": False})
            if "assets" in include:
                row["assets"] = [r.public() for r in self.artifacts.records() if r.owner_id == member]
            if "history" in include:
                record = self.history.get(member)
                row["history"] = None if record is None else self._progress_json(record)
                row["bookmarks"] = [
                    self._bookmark_json(b) for b in self.history.bookmarks() if any(m.entity_id == member for m in b.members)
                ]
            if textual:
                if entity.key.type != "article":
                    row["text"] = {"status": "unavailable", "reason": "no_authorized_text"}
                else:
                    blocks, version = await self._article_blocks(entity, network=network)
                    wanted = self._wanted_blocks(blocks, include, cast(Json | None, args.get("locate")), version)
                    question = cast(str | None, args.get("question"))
                    if question and "evidence" in include and "body" not in include:
                        ranked = [b for b in wanted if text_matches(question, b.text)]
                        wanted = ranked or wanted
                    for block in wanted:
                        text_rows.append(
                            {
                                "entity_id": member,
                                "version_id": version,
                                "block_id": block.block_id,
                                "kind": block.kind,
                                "text": block.text,
                                "publication": entity.publication,
                                "edition_date": entity.edition_date.isoformat() if entity.edition_date else None,
                                "group_label": self._group_label(entity),
                            }
                        )
            items.append(row)
        signature = {"selection": selection.selection_id, "include": include, "locate": args.get("locate")}
        return self._inspect_window(items, text_rows, signature, 0, int(args.get("max_chars", 24000)), "evidence" in include)

    def _group_label(self, entity: SourceEntity) -> str | None:
        if entity.parent is None:
            return None
        parent = self.refs.entities.get(entity_id(entity.parent))
        return parent.label if parent is not None and parent.key.type == "group" else None

    def _inspect_window(
        self, items: list[Json], text_rows: list[Json], signature: Json, offset: int, max_chars: int, evidence: bool,
        char_offset: int = 0,
    ) -> Json:
        returned: list[Json] = []
        used = 0
        index = offset
        initial_char_offset = char_offset
        while index < len(text_rows) and used < max_chars:
            row = text_rows[index]
            text = cast(str, row["text"])
            end = min(len(text), char_offset + max_chars - used)
            returned.append({
                **row, "text": text[char_offset:end],
                "text_start": char_offset, "text_end": end, "block_complete": end == len(text),
            })
            used += end - char_offset
            if end < len(text):
                char_offset = end
                break
            index += 1
            char_offset = 0
        complete = index >= len(text_rows)
        cursor = None
        if not complete:
            cursor = self.refs.cursor(
                "inspect", signature, index, {
                    "items": items, "text": text_rows, "signature": signature,
                    "evidence": evidence, "char_offset": char_offset,
                }
            ).cursor_id
        result = self._ok(
            "ready" if complete else "partial",
            items=items if offset == 0 and initial_char_offset == 0 else [],
            blocks=[{k: r[k] for k in (
                "entity_id", "version_id", "block_id", "kind", "text", "text_start", "text_end", "block_complete",
            )} for r in returned],
            text_coverage={"returned_blocks": len(returned), "total_blocks": len(text_rows), "complete": complete},
            next_cursor=cursor,
        )
        if evidence:
            result["evidence"] = [
                {
                    "entity_id": r["entity_id"],
                    "version_id": r["version_id"],
                    "block_ids": [r["block_id"]],
                    "quote": r["text"],
                    "publication": r["publication"],
                    "edition_date": r["edition_date"],
                    "group_label": r["group_label"],
                    "source": "passend_lezen",
                }
                for r in returned
            ]
        return result

    def _inspect_continue(self, args: Json) -> Json:
        cursor = self.refs.cursors.get(cast(str, args["cursor"]))
        if cursor.kind != "inspect":
            raise invalid("Deze cursor hoort niet bij een tekstopvraging.")
        payload = cursor.payload
        return self._inspect_window(
            cast(list[Json], payload["items"]),
            cast(list[Json], payload["text"]),
            cast(Json, payload["signature"]),
            cursor.offset,
            int(args.get("max_chars", 24000)),
            bool(payload["evidence"]),
            int(payload.get("char_offset", 0)),
        )

    @staticmethod
    def _wanted_blocks(blocks: list[TextBlock], include: list[str], locate: Json | None, version: str) -> list[TextBlock]:
        kinds: set[str] = set()
        if "lead" in include:
            kinds.add("lead")
        if "headings" in include:
            kinds |= {"heading", "headline"}
        if "body" in include or "evidence" in include:
            kinds |= {"headline", "byline", "lead", "body", "heading", "caption", "credit"}
        wanted = [b for b in blocks if b.kind in kinds]
        if locate is not None:
            if "block_ids" in locate:
                if locate["version_id"] != version:
                    raise Unavailable("source_change_position", detail="other_version")
                ids = set(cast(list[str], locate["block_ids"]))
                wanted = [b for b in wanted if b.block_id in ids]
            elif "phrase" in locate:
                wanted = [b for b in wanted if text_matches('"' + cast(str, locate["phrase"]) + '"', b.text)]
        return wanted

    async def _inspect_contents(self, entity: SourceEntity, *, network: bool) -> Json:
        if entity.key.type == "book":
            record = self.artifacts.find(entity_id(entity.key), "book_audio")
            if record is not None:
                return {"source": "local_artifact", "nodes": cast(list[Json], record.metadata.get("nodes", []))}
            if not network:
                raise Unavailable("network_required")
            nodes = await self.source.book_contents(entity.key)
            return {"source": "passend_lezen", "nodes": [describe(n) for n in nodes]}
        if entity.key.type == "edition":
            contents = await self.resolver._contents(entity_id(entity.key), network=network)  # pyright: ignore[reportPrivateUsage]
            return {
                "groups": [describe(g) for g in contents.groups],
                "articles": [describe(a) for a in contents.articles],
                "complete": contents.complete,
            }
        return {"status": "unavailable", "reason": "wrong_target_type"}

    async def _article_blocks(self, entity: SourceEntity, *, network: bool) -> tuple[list[TextBlock], str]:
        identifier = entity_id(entity.key)
        record = self.artifacts.find(identifier, "article_text")
        if record is not None and (not network or entity.version in {None, record.source_version}):
            return self._read_blocks(record), record.source_version
        if not network:
            raise Unavailable("not_offline_ready", entity_id=identifier)
        text = await self.source.article_text(entity.key)
        if not text.complete:
            raise Unavailable("no_authorized_text", entity_id=identifier, detail="incomplete_body")
        return list(text.blocks), text.version_id

    @staticmethod
    def _access_owner(entity: SourceEntity) -> str:
        if content_kind(entity) == "book":
            key = entity.parent if entity.key.type in {"node", "loan"} and entity.parent else entity.key
            return entity_id(key)
        publication = entity.publication or entity.key.parts[0]
        fmt = entity.format or entity.key.parts[1]
        return entity_id(SourceKey("publication_form", (publication, fmt)))

    def _record_access(self, entity: SourceEntity, *, entitled: bool) -> None:
        owner = self._access_owner(entity)
        if self.history.item_settings(owner).get("access_revoked") != (not entitled):
            self.history.set_item_settings(owner, {"access_revoked": not entitled})

    def _record_lending_access(self, action: LendingAction, entity: SourceEntity) -> None:
        if action in {"borrow", "return", "subscribe", "unsubscribe"}:
            self._record_access(entity, entitled=action in {"borrow", "subscribe"})

    def _authorize_local(self, item: PlanItem) -> None:
        """Enforce local narration policy and retained revocations without network work."""
        self._check_item_voice(item)
        owner = item.owner_id if item.kind == "book" else entity_id(SourceKey(
            "publication_form", (item.identity.publication or item.identity.source_key[0],
                                 item.identity.format or item.identity.source_key[1]),
        ))
        if self.history.item_settings(owner).get("access_revoked") is True:
            raise Unavailable("access_revoked", entity_id=item.entity_id,
                              detail="known_remote_revocation", alternatives=["pl_lending"])

    def _access_json(self, identifier: str, report: Any) -> Json:
        row: Json = {
            "entitled": report.entitled,
            "as_of": report.as_of.isoformat(),
            "acquisition": report.acquisition,
            "details": dict(report.details),
            "checked": True,
        }
        self.access_cache[identifier] = {**row, "checked": False, "cached_from": row["as_of"]}
        if report.entitled is not None and self.refs.known(identifier):
            self._record_access(self.refs.entity(identifier), entitled=bool(report.entitled))
        return row

    # ================================================================== listen
    async def _listen(
        self, args: Json, job: Job, operation_id: str, generation: int | None, invocation: Invocation
    ) -> Json:
        mode = cast(str, args["mode"])
        network = args.get("access", "online_allowed") == "online_allowed"
        job.stage = "resolving"
        selection = await self.resolver.resolve(cast(Json, args["target"]), network=network, at=invocation.input_at)
        playables, coverage = await self.resolver.expand(selection, network=network)
        if not coverage.membership_complete:
            raise Clarify("partial_selection", coverage=coverage.to_json(), selection=selection.to_json())
        if not playables:
            raise Unavailable("no_match", coverage=coverage.to_json())
        items = self._plan_items(playables, args, selection)
        if mode == "sample":
            return await self._sample(playables, job, generation, self._plan_settings(items, args))
        skipped: list[Json] = []
        if "completed" in cast(list[str], args.get("skip", [])):
            kept: list[PlanItem] = []
            for item in items:
                record = self.history.get(item.entity_id)
                if record is not None and record.completion == "completed":
                    skipped.append({"entity_id": item.entity_id, "reason": "completed"})
                else:
                    kept.append(item)
            items = kept
        if not items:
            raise Unavailable("end_of_scope", skipped=skipped)
        settings = self._plan_settings(items, args)
        acquisitions = await self._required_acquisitions(items, args, network=network)
        self._check_tts_policy(items, args)
        if "_confirmed" in args:
            self._validate_acquisition_confirmation(args, acquisitions, selection)
        elif len(acquisitions) > 1:
            return self._confirm_acquisitions("pl_listen", args, acquisitions, selection)
        if mode in {"append", "next"}:
            pending = self.reader.pending
            if pending is not None and pending.replacing:
                raise Clarify("state_changed", detail="replacement_pending")
            await self._acquire(acquisitions, job, operation_id)
            duplicates = self.reader.add(items, mode=cast(Literal["append"], mode))
            job.ledger.add("queue_changed", [i.queue_item_id for i in items if i.entity_id not in duplicates], "committed")
            self._schedule_lookahead()
            return self._ok(
                selection=selection.to_json(),
                coverage=coverage.to_json(),
                queue=self.reader.queue_projection(),
                playback=self.reader.playback(),
                duplicates=duplicates,
                skipped=skipped,
                effects=job.ledger.to_json(),
            )
        assert generation is not None
        if not self.reader.owns(generation):
            return self._ok("unavailable", reason="superseded", effects=job.ledger.to_json())
        timer = self._timer(cast(Json, args["timer"])) if "timer" in args and args["timer"]["kind"] != "boundary" else None
        if "timer" in args and args["timer"]["kind"] == "boundary":
            timer = Timer(kind="boundary", unit=cast(str, args["timer"]["unit"]))
        if timer is not None and timer.kind == "after" and timer.origin == "now":
            timer.deadline = self.reader.pending.deadline if self.reader.pending else timer.deadline
        if not self.reader.commit(generation, items, settings, selection_id=selection.selection_id, timer=timer):
            return self._ok("unavailable", reason="superseded", effects=job.ledger.to_json())
        assert self.reader.pending is not None
        self.reader.pending.replacing = True
        job.ledger.add("playback_plan_replaced", [items[0].entity_id], "committed", "previous_plan_checkpointed")
        await self._acquire(acquisitions, job, operation_id)
        skip_unavailable = "unavailable" in cast(list[str], args.get("skip", []))
        while True:
            first = self.reader.current
            if first is None:
                raise Unavailable("end_of_scope", skipped=skipped)
            try:
                record = await self._prepare_item(first, job, args)
                break
            except (PLError, Unavailable) as exc:
                first.state = "unavailable"
                first.failure = (
                    {"reason": exc.reason} if isinstance(exc, Unavailable) else {"code": exc.code}
                )
                if not skip_unavailable:
                    self.reader.waiting = True
                    self.reader.revision += 1
                    raise
                skipped.append({"entity_id": first.entity_id, **first.failure})
                self.reader.current = self.reader.queue.pop(0) if self.reader.queue else None
        plan_id = self.reader.plan_id
        gate = self.artifacts.validation(record.artifact_id)
        try:
            self._position_first(first, args, selection)
            if gate is not None:
                job.stage = "validating"
                directory = self.artifacts.path(record.artifact_id)
                await gate.check_first(directory, first.start_seconds)
                first.state = "ready"
            outcome = self.reader.start(generation)
            self._schedule_lookahead()
            if gate is not None:
                await self._finish_book(gate, self.artifacts.path(record.artifact_id), job)
                self.artifacts.confirm_book(record.artifact_id)
                self._published_book(job, record)
        except BaseException as exc:
            if gate is not None:
                self.reader.release_pending(generation)
                reason = "cancelled" if isinstance(exc, asyncio.CancelledError) else "validation_failed"
                try:
                    self.reader.reject_book(first, reason)
                finally:
                    self.artifacts.discard_book(record.artifact_id)
            raise
        finally:
            if gate is not None:
                self._validating_books.discard(first.owner_id)
        job.stage = "ready"
        return self._ok(
            selection=selection.to_json(),
            coverage=coverage.to_json(),
            plan_id=plan_id,
            start=outcome,
            playback=self.reader.playback(),
            queue=self.reader.queue_projection(),
            skipped=skipped,
            effects=job.ledger.to_json(),
        )

    def _plan_items(self, playables: list[Playable], args: Json, selection: Selection) -> list[PlanItem]:
        explicit = cast(Json | None, args.get("narration"))
        items: list[PlanItem] = []
        for playable in playables:
            entity = playable.entity
            kind = content_kind(entity)
            identifier = entity_id(entity.key)
            if kind == "book":
                if explicit is not None and explicit["kind"] != "recorded":
                    raise invalid("Een gesproken boek heeft geen andere verteller; kies recorded.")
                narration: Json = {"kind": "recorded"}
                book_key = entity.parent if entity.key.type == "node" and entity.parent else entity.key
                owner = entity_id(book_key)
                if entity.key.type == "loan" and entity.parent is not None:
                    owner = entity_id(entity.parent)
                book = self.refs.entities.get(owner) or entity
                identity = identity_for(entity, owner_id=owner)
                item = PlanItem(
                    queue_item_id=new_id("qi"),
                    entity_id=identifier,
                    kind="book",
                    label=entity.label,
                    owner_id=owner,
                    identity=identity,
                    navigation_scope=playable.navigation_scope or owner,
                    narration=narration,
                )
                if entity.key.type == "node":
                    item.range_start = float(cast(Any, entity.metadata.get("start_seconds", 0.0)))
                    end = entity.metadata.get("end_seconds")
                    item.range_end = None if end is None else float(cast(Any, end))
                    item.start_seconds = item.range_start
                if identity.author is None and book.metadata.get("author") is not None:
                    fields: Json = {**identity.to_json_fields(), "author": book.metadata["author"]}
                    item.identity = Identity(**fields)
            else:
                if entity.format == "spoken":
                    raise Unavailable("unsupported_capability", detail="spoken_newspaper_playback")
                if explicit is not None and explicit["kind"] != "tts":
                    raise invalid("Een EKT-krant heeft geen opname; gebruik tts-vertelling.")
                narration = self._tts_narration(explicit, entity.publication)
                identity = identity_for(
                    entity,
                    owner_id=playable.parent_id or identifier,
                    narration=_narration_fingerprint(narration),
                )
                item = PlanItem(
                    queue_item_id=new_id("qi"),
                    entity_id=identifier,
                    kind="newspaper",
                    label=entity.label,
                    owner_id=identifier,
                    identity=identity,
                    parent_id=playable.parent_id,
                    navigation_scope=selection.selection_id
                    if selection.coverage.scope.endswith(":article")
                    else playable.navigation_scope,
                    narration=narration,
                )
            pinned = cast(Json, selection.scope.get("identities", {})).get(identifier)
            if pinned is not None:
                item.identity = Identity.from_json(cast(Json, pinned))
                item.artifact_id = item.identity.artifact_id
                if item.identity.narration:
                    _model, profile, voice, parts = item.identity.narration.split("|", 3)
                    self._check_reserved_voice(voice)
                    self._check_publication_voice(entity.publication, voice)
                    pinned_narration: Json = {
                        "kind": "tts", "profile_id": profile, "voice_id": voice,
                        "parts": parts.split(","), "generation": "cached_only",
                    }
                    if explicit is not None and _narration_fingerprint(item.narration) != item.identity.narration:
                        raise invalid("Een exacte kopie heeft een vast vertelprofiel.")
                    item.narration = pinned_narration
            item.access = cast(Literal["online_allowed", "local_only"], args.get("access", "online_allowed"))
            item.reuse = cast(Literal["prefer_cached", "require_cached"], args.get("reuse", "prefer_cached"))
            self._check_item_voice(item)
            items.append(item)
        return items

    def _check_reserved_voice(self, voice: str | None) -> None:
        if self.config.reserved_voice is not None and voice == self.config.reserved_voice:
            raise Unavailable(
                "reserved_assistant_voice",
                voice_id=voice,
                prompt="Deze stem is gereserveerd voor de assistent. Vraag opnieuw om de krant "
                "te lezen met een andere vertelstem.",
                alternatives=["pl_listen"],
            )

    def _publication_voice(self, publication: str | None) -> str | None:
        policy = self.config.publication_voices
        if policy is None:
            return None
        if publication is None or publication not in policy:
            raise Unavailable(
                "publication_voice_required",
                publication=publication,
                prompt="Voor deze krant is geen vaste vertelstem ingesteld.",
            )
        return policy[publication]

    def _check_publication_voice(self, publication: str | None, voice: str | None) -> None:
        required = self._publication_voice(publication)
        if required is not None and voice != required:
            raise Unavailable(
                "publication_voice_mismatch",
                publication=publication,
                voice_id=voice,
                required_voice_id=required,
                prompt="Deze krant heeft een vaste vertelstem. Vraag opnieuw om de krant "
                "met die stem te lezen.",
                alternatives=["pl_listen"],
            )

    def _check_item_voice(self, item: PlanItem) -> None:
        if item.kind != "newspaper" or (
            self.config.reserved_voice is None and self.config.publication_voices is None
        ):
            return
        self._check_reserved_voice(cast(str | None, item.narration.get("voice_id")))
        self._check_publication_voice(
            item.identity.publication, cast(str | None, item.narration.get("voice_id")),
        )
        record = self.artifacts.get(item.artifact_id) if item.artifact_id is not None else None
        for fingerprint in (item.identity.narration, record.narration if record else None):
            if fingerprint is not None:
                fields = fingerprint.split("|", 3)
                if len(fields) == 4:
                    self._check_reserved_voice(fields[2])
                    self._check_publication_voice(item.identity.publication, fields[2])

    def _tts_narration(self, explicit: Json | None, publication: str | None) -> Json:
        narration: Json = {"kind": "tts", "generation": "allow_authorized"}
        narration.update(explicit or {})
        voices = self.narrator.voices
        profiles = self.narrator.profiles
        narration.setdefault("voice_id", self._publication_voice(publication)
                             or self.config.default_voice or (voices[0] if voices else ""))
        narration.setdefault("profile_id", self.config.default_profile or (profiles[0] if profiles else ""))
        narration.setdefault("parts", list(DEFAULT_PARTS))
        self._check_reserved_voice(cast(str, narration["voice_id"]))
        self._check_publication_voice(publication, cast(str, narration["voice_id"]))
        if narration["voice_id"] not in voices:
            raise invalid("Deze stem is niet geconfigureerd.")
        if narration["profile_id"] not in profiles:
            raise invalid("Dit vertelprofiel is niet geconfigureerd.")
        return narration

    def _plan_settings(self, items: list[PlanItem], args: Json) -> Settings:
        first = items[0]
        defaults = self.history.defaults(first.kind)
        overrides = self.history.item_settings(first.entity_id)
        if "speed" not in args:
            self._require_preference(first.kind)
        if "volume" not in args:
            self._require_preference("speech_volume")
        speed = float(args.get("speed", overrides.get("speed", defaults.get("speed", 1.0))))
        if not 0.5 <= speed <= 2.0:
            raise Clarify(
                "unsupported_saved_speed",
                saved_speed=speed,
                prompt="De opgeslagen snelheid wordt niet ondersteund; kies 0,5 tot 2 keer.",
            )
        return Settings(
            speed=speed,
            volume=float(args.get("volume", self._speech_volume if self._speech_volume is not None
                                  else overrides.get("volume", defaults.get("volume", 1.0)))),
            after_item=cast(
                Literal["continue", "stop"],
                args.get("after_item", "continue" if len(items) > 1 else "stop"),
            ),
            navigation_unit=cast(str, overrides.get("navigation_unit", defaults.get("navigation_unit", "seconds"))),
            step_seconds=float(overrides.get("step_seconds", defaults.get("step_seconds", 15.0))),
            skip=tuple(cast(list[str], args.get("skip", []))),
        )

    def _position_first(self, item: PlanItem, args: Json, selection: Selection) -> None:
        record = self.artifacts.get(cast(str, item.artifact_id))
        assert record is not None
        position = cast(Json | None, args.get("position"))
        if position is None and selection.position is not None:
            stored = selection.position
            if stored.get("entity_id") == item.entity_id and stored.get("seconds") is not None:
                if stored.get("artifact_id") == record.artifact_id or (
                    record.narration is None and stored.get("source_version") == record.source_version
                ):
                    item.start_seconds = float(stored["seconds"])
                    return
                raise Unavailable("source_change_position", alternatives=["start"])
        if position is None:
            saved = self.history.get(item.entity_id)
            if saved is not None and saved.seconds is not None:
                if not self._same_rendition(saved.identity, record):
                    raise Unavailable("source_change_position", alternatives=["start", "block"])
                if saved.completion == "completed" and saved.seconds >= (record.duration_seconds or 0.0) - 0.5:
                    raise Unavailable("end_of_scope", detail="saved_position_at_completed_end", alternatives=["start"])
                item.start_seconds = saved.seconds
            return
        item.start_seconds = self._position_seconds(item, record, position)

    async def _required_acquisitions(self, items: list[PlanItem], args: Json, *, network: bool) -> list[Json]:
        """Remote writes the plan would need; refuses without explicit grant."""
        if not network:
            if not self.config.offline_authorized:
                raise Unavailable("policy_required", detail="offline_access_not_authorized")
            for item in items:
                self._authorize_local(item)
            return []
        acquire = cast(Json, args.get("acquire", {}))
        needed: list[Json] = []
        seen: set[str] = set()
        for item in items:
            key_owner = item.owner_id if item.kind == "book" else (item.parent_id or item.entity_id)
            if key_owner in seen:
                continue
            seen.add(key_owner)
            entity = self.refs.entity(key_owner)
            report = await self.source.access(entity.key)
            self._access_json(key_owner, report)
            if report.entitled is True:
                continue
            if args.get("reuse") == "require_cached":
                raise PLError("access_denied", "Deze lokale kopie heeft geen actuele leentoegang.",
                              reason="cached_access_not_authorized")
            if report.acquisition is None or report.acquisition_target is None:
                raise PLError(
                    "access_denied",
                    "Passend Lezen geeft geen toegang tot dit item.",
                    details={"entity_id": key_owner, "entitled": report.entitled},
                )
            flag = "borrow_if_needed" if report.acquisition == "borrow" else "subscribe_if_needed"
            target = report.acquisition_target
            fence = self.fences.get(target.key)
            if fence is not None:
                raise PLError(
                    "state_changed",
                    "Een eerdere leen- of abonnementsactie is onzeker; stem die eerst af.",
                    retry="reconcile",
                    details={"operation_id": fence},
                )
            row = {
                "action": report.acquisition,
                "target_id": self.refs.remember(target),
                "label": target.label,
                "for_entity_id": key_owner,
            }
            if not acquire.get(flag):
                raise Clarify(
                    "acquisition_required",
                    required_acquisitions=[row],
                    prompt="Hiervoor is lenen of een abonnement nodig; vraag de gebruiker om toestemming.",
                )
            needed.append(row)
        return needed

    def _check_tts_policy(self, items: list[PlanItem], args: Json) -> None:
        for item in items:
            if item.kind != "newspaper":
                continue
            if self.artifacts.find(item.owner_id, "article_audio", narration=item.identity.narration):
                continue
            if args.get("reuse") == "require_cached" or args.get("access") == "local_only":
                continue
            if item.narration.get("generation") == "cached_only":
                continue
            if not self.config.tts_authorized:
                raise Unavailable(
                    "policy_required",
                    detail="tts_generation_not_authorized",
                    model=TTS_MODEL,
                )

    def _acquisition_binding(self, acquisitions: list[Json], selection: Selection) -> Json:
        return {
            "acquisitions": acquisitions, "collection_revision": self.collection_revision,
            "members": [describe(self.refs.entity(m)) for m in selection.members],
        }

    def _validate_acquisition_confirmation(self, args: Json, acquisitions: list[Json], selection: Selection) -> None:
        if args["_confirmed"] != canonical(self._acquisition_binding(acquisitions, selection)):
            raise Clarify("state_changed", detail="confirmation_scope_changed")

    def _confirm_acquisitions(self, tool: str, args: Json, acquisitions: list[Json], selection: Selection) -> Json:
        binding = self._acquisition_binding(acquisitions, selection)
        frozen = copy.deepcopy(args)
        frozen["target"] = {"selection_id": selection.selection_id}
        confirmation = self.refs.confirm(tool, cast(str, args.get("mode", args.get("action"))), binding, {"args": frozen})
        return self._ok(
            "confirmation_required",
            confirmation_id=confirmation.confirmation_id,
            proposed_effects=[{"kind": a["action"], "target_ids": [a["target_id"]]} for a in acquisitions],
            count=len(acquisitions),
            expires_in_seconds=300,
        )

    async def _acquire(self, acquisitions: list[Json], job: Job, operation_id: str) -> None:
        if not acquisitions:
            return
        job.stage = "acquiring"
        for row in acquisitions:
            entity = self.refs.entity(cast(str, row["target_id"]))
            await self._write(cast(LendingAction, row["action"]), entity, job.ledger, operation_id)

    async def _write(self, action: LendingAction, entity: SourceEntity, ledger: Ledger, operation_id: str) -> Json:
        fence = self.fences.get(entity.key)
        if fence is not None:
            raise PLError(
                "state_changed",
                "Een eerdere wijziging op dit item is onzeker; stem die eerst af.",
                retry="reconcile",
                details={"operation_id": fence},
            )
        identifier = entity_id(entity.key)
        desired = DESIRED_STATE.get(action)
        if desired is not None:
            before = await self.source.remote_state(entity.key, desired[0])
            if before.state == desired[1]:
                self._record_lending_access(action, entity)
                ledger.add(action, [identifier], "not_committed", "already_in_desired_state")
                return {"id": identifier, "before": before.state, "after": before.state, "no_op": True}
        elif "renew" not in entity.capabilities:
            raise Unavailable("unsupported_capability", detail="renewal_not_offered", entity_id=identifier)
        # A cancelled/failed transport cannot prove that a dispatched write did not commit.
        if entity.key in self.fences:
            raise PLError("state_changed", "Een andere wijziging op dit item is nog onzeker.", retry="reconcile",
                          details={"operation_id": self.fences[entity.key]})
        operation = self.operations.setdefault(operation_id, Operation(operation_id, action, [], ledger))
        operation.targets.append(entity)
        operation.actions[entity.key] = action
        operation.unresolved.add(entity.key)
        self.fences[entity.key] = operation_id
        effect_index = len(ledger.effects)
        ledger.add(action, [identifier], "unknown", "dispatched_awaiting_authoritative_outcome")
        outcome = await self.source.lending(action, entity.key)
        ledger.effects[effect_index] = Effect(action, (identifier,), outcome.state, outcome.detail)
        if outcome.state == "unknown":
            raise PLError(
                "outcome_unknown",
                "Het is onbekend of Passend Lezen de wijziging heeft uitgevoerd; stem eerst af.",
                retry="reconcile",
                details={"operation_id": operation_id, "target_id": identifier},
            )
        operation.unresolved.discard(entity.key)
        self.fences.pop(entity.key, None)
        if outcome.state == "committed":
            self._record_lending_access(action, entity)
            self.collection_revision += 1
        elif outcome.state == "not_committed" and outcome.before == outcome.after:
            raise PLError(
                "source_error",
                "Passend Lezen heeft de wijziging niet uitgevoerd.",
                details={"target_id": identifier, "detail": outcome.detail},
            )
        return {"id": identifier, "before": outcome.before, "after": outcome.after, "no_op": False}

    # ------------------------------------------------------------------ preparation
    async def _prepare_item(self, item: PlanItem, job: Job | None, args: Json) -> ArtifactRecord:
        self._check_item_voice(item)
        local_only = args.get("access") == "local_only"
        require_cached = args.get("reuse") == "require_cached"
        if item.artifact_id is not None:
            if self.artifacts.validation(item.artifact_id) is not None:
                raise Unavailable("not_offline_ready", detail="validation_pending")
            record = self.artifacts.get(item.artifact_id)
            if record is None:
                raise Unavailable("not_offline_ready", artifact_id=item.artifact_id, detail="exact_copy_missing")
            if item.kind == "newspaper" and self.retention.is_expired(record):
                raise Unavailable("not_offline_ready", artifact_id=item.artifact_id, detail="expired")
        elif item.kind == "book":
            record = await self._prepare_book(item.owner_id, job, local_only=local_only, require_cached=require_cached)
        else:
            record = await self._prepare_article(
                item.entity_id, item.narration, job, local_only=local_only, require_cached=require_cached
            )
        if item.range_start is not None and item.range_end is None:
            item.range_end = self._node_end(record, item.range_start)
        item.artifact_id = record.artifact_id
        item.state = "preparing" if self.artifacts.validation(record.artifact_id) else "ready"
        fields: Json = {
            **item.identity.to_json_fields(),
            "artifact_id": record.artifact_id,
            "source_version": record.source_version,
        }
        item.identity = Identity(**fields)
        return record

    @staticmethod
    def _node_end(record: ArtifactRecord, start: float) -> float | None:
        later = sorted(
            float(n["start_seconds"])
            for n in cast(list[Json], record.metadata.get("nodes", []))
            if n.get("kind") in {"part", "chapter"} and float(n["start_seconds"]) > start + 1e-6
        )
        return later[0] if later else None

    @staticmethod
    async def _finish_book(gate: BookValidation, directory: Path, job: Job | None) -> None:
        def progress(done: int, total: int) -> None:
            if job is not None and job.tool == "pl_listen":
                job.completed_units, job.total_units = done, total

        await gate.finish(directory, progress)

    @staticmethod
    def _published_book(job: Job, record: ArtifactRecord) -> None:
        job.artifact_ids.append(record.artifact_id)
        job.ledger.add("artifact_published", [record.artifact_id], "committed", "book_audio")

    async def _prepare_book(
        self, book_id: str, job: Job | None, *, local_only: bool, require_cached: bool, refresh: bool = False
    ) -> ArtifactRecord:
        existing = self.artifacts.find(book_id, "book_audio")
        if existing is not None and not refresh:
            return existing
        if local_only or require_cached:
            raise Unavailable("not_offline_ready", entity_id=book_id)
        if book_id in self._validating_books:
            raise Unavailable("not_offline_ready", detail="validation_pending")
        self._validating_books.add(book_id)
        try:
            record = await self._download_book(book_id, job)
        finally:
            self._validating_books.discard(book_id)
        if self.artifacts.validation(record.artifact_id) is not None:
            self._validating_books.add(book_id)
        elif job is not None:
            self._published_book(job, record)
        return record

    async def _download_book(self, book_id: str, job: Job | None) -> ArtifactRecord:
        entity = self.refs.entity(book_id)
        if job is not None:
            job.stage = "downloading"
        size = entity.metadata.get("download_bytes")
        self.retention.make_room(int(cast(Any, size)) if isinstance(size, int) else 0)
        with self.artifacts.staging() as staging:
            package = await self.source.download_book(entity.key, staging.path)
            if job is not None:
                job.stage = "validating"
            gate = package.validation
            if gate is not None and (job is None or job.tool != "pl_listen"):
                # Library and look-ahead work have no foreground start to unblock.
                await self._finish_book(gate, staging.path, job)
                gate = None
            self.retention.make_room(0, staged_bytes=sum(p.stat().st_size for p in staging.path.iterdir()))
            return self.artifacts.publish(
                staging,
                kind="book_audio",
                validation=gate,
                owner_id=book_id,
                identity=self._artifact_identity(entity),
                source_version=package.source_version,
                narration=None,
                duration_seconds=package.duration_seconds,
                metadata={
                    "nodes": [
                        {
                            "node_id": n.node_key,
                            "label": n.label,
                            "kind": n.kind,
                            "path": list(n.path),
                            "start_seconds": n.start_seconds,
                        }
                        for n in package.nodes
                    ]
                },
                restrictions=dict(package.restrictions),
                expires_at=None,
            )

    @staticmethod
    def _artifact_identity(entity: SourceEntity) -> dict[str, str]:
        return {
            "type": entity.key.type,
            "source_key": "\x1f".join(entity.key.parts),
            "label": entity.label,
            "author": str(entity.metadata.get("author") or ""),
            "edition_version": str(entity.metadata.get("edition_version") or ""),
            "publication": entity.publication or "",
            "format": entity.format or "",
            "edition_date": entity.edition_date.isoformat() if entity.edition_date else "",
        }

    async def _prepare_text(
        self, article_id: str, job: Job | None, *, local_only: bool, require_cached: bool, refresh: bool = False
    ) -> ArtifactRecord:
        existing = self.artifacts.find(article_id, "article_text")
        if existing is not None and not refresh:
            return existing
        if local_only or require_cached:
            raise Unavailable("not_offline_ready", entity_id=article_id)
        entity = self.refs.entity(article_id)
        if job is not None:
            job.stage = "extracting"
        text = await self.source.article_text(entity.key)
        if not text.complete or not text.blocks:
            raise Unavailable("no_authorized_text", entity_id=article_id, detail="incomplete_body")
        self.retention.make_room(sum(len(b.text) for b in text.blocks) * 2)
        with self.artifacts.staging() as staging:
            (staging.path / "text.json").write_text(
                json.dumps(
                    {"version_id": text.version_id, "blocks": [
                        {"block_id": b.block_id, "kind": b.kind, "text": b.text} for b in text.blocks
                    ]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            self.retention.make_room(0, staged_bytes=sum(p.stat().st_size for p in staging.path.iterdir()))
            record = self.artifacts.publish(
                staging,
                kind="article_text",
                owner_id=article_id,
                identity=self._artifact_identity(entity),
                source_version=text.version_id,
                narration=None,
                duration_seconds=None,
                metadata={"block_count": len(text.blocks)},
                restrictions={},
                expires_at=self.clock.now() + NEWSPAPER_AUDIO_TTL,
            )
        if job is not None:
            job.artifact_ids.append(record.artifact_id)
            job.ledger.add("artifact_published", [record.artifact_id], "committed", "article_text")
        return record

    @staticmethod
    def narration_blocks(blocks: Sequence[TextBlock], parts: Sequence[str]) -> list[TextBlock]:
        """Selected typed parts in source order; an exactly repeated lead is spoken once."""
        kinds = {PART_KINDS[p] for p in parts}
        chosen: list[TextBlock] = []
        leads = {b.text.strip() for b in blocks if b.kind == "lead"}
        for block in blocks:
            if block.kind not in kinds:
                continue
            if block.kind == "body" and "lead" in kinds and block.text.strip() in leads:
                continue
            chosen.append(block)
        return chosen

    async def _prepare_article(
        self,
        article_id: str,
        narration: Json,
        job: Job | None,
        *,
        local_only: bool,
        require_cached: bool,
        refresh: bool = False,
    ) -> ArtifactRecord:
        fingerprint = _narration_fingerprint(narration)
        existing = self.artifacts.find(article_id, "article_audio", narration=fingerprint)
        if existing is not None and not refresh and not self.retention.is_expired(existing):
            return existing
        text = await self._prepare_text(
            article_id, job, local_only=local_only, require_cached=require_cached, refresh=refresh
        )
        if local_only or require_cached or narration.get("generation") == "cached_only":
            raise Unavailable("not_offline_ready", entity_id=article_id)
        if not self.config.tts_authorized:
            raise Unavailable("policy_required", detail="tts_generation_not_authorized", model=TTS_MODEL)
        entity = self.refs.entity(article_id)
        blocks = self.narration_blocks(self._read_blocks(text), cast(list[str], narration["parts"]))
        if not blocks:
            raise Unavailable("no_authorized_text", entity_id=article_id, detail="no_selected_parts")
        if job is not None:
            job.stage = "generating"
        self.retention.make_room(0)
        with self.artifacts.staging() as staging:
            try:
                output = await self.narrator.synthesize(
                    NarrationRequest(
                        article=entity.key,
                        version_id=text.source_version,
                        blocks=tuple(blocks),
                        voice_id=cast(str, narration["voice_id"]),
                        profile_id=cast(str, narration["profile_id"]),
                    ),
                    staging.path,
                )
            except PLError:
                raise
            except Exception as exc:
                raise PLError(
                    "synthesis_error",
                    "De vertelstem kon dit artikel niet maken.",
                    retry="after_user_action",
                    details={"exception_type": type(exc).__name__},
                ) from exc
            if job is not None:
                job.stage = "validating"
            self.retention.make_room(0, staged_bytes=sum(p.stat().st_size for p in staging.path.iterdir()))
            record = self.artifacts.publish(
                staging,
                kind="article_audio",
                owner_id=article_id,
                identity=self._artifact_identity(entity),
                source_version=text.source_version,
                narration=fingerprint,
                duration_seconds=output.duration_seconds,
                metadata={
                    "alignment": [[block, seconds] for block, seconds in output.alignment],
                    "block_kinds": {b.block_id: b.kind for b in blocks},
                    "parts": list(cast(list[str], narration["parts"])),
                    "text_artifact_id": text.artifact_id,
                    "model": TTS_MODEL,
                },
                restrictions={},
                expires_at=self.clock.now() + NEWSPAPER_AUDIO_TTL,
            )
        if job is not None:
            job.artifact_ids.append(record.artifact_id)
            job.ledger.add("artifact_published", [record.artifact_id], "committed", "article_audio")
        return record

    async def _sample(self, playables: list[Playable], job: Job, generation: int | None, settings: Settings) -> Json:
        if len(playables) != 1 or content_kind(playables[0].entity) != "book":
            raise Unavailable("wrong_target_type", detail="sample_needs_one_book")
        entity = playables[0].entity
        book_id = entity_id(entity.key)
        job.stage = "fetching"
        with self.artifacts.staging() as staging:
            try:
                package = await self.source.book_preview(entity.key, staging.path)
            except Unavailable:
                raise
            self.retention.make_room(0, staged_bytes=sum(p.stat().st_size for p in staging.path.iterdir()))
            record = self.artifacts.publish(
                staging,
                kind="book_preview",
                owner_id=book_id,
                identity=self._artifact_identity(entity),
                source_version=package.source_version,
                narration=None,
                duration_seconds=package.duration_seconds,
                metadata={"nodes": [], "excerpt": True},
                restrictions=dict(package.restrictions),
                expires_at=None,
            )
        assert generation is not None
        fields: Json = {**identity_for(entity).to_json_fields(), "artifact_id": record.artifact_id}
        item = PlanItem(
            queue_item_id=new_id("qi"),
            entity_id=book_id,
            kind="book",
            label=entity.label,
            owner_id=book_id,
            identity=Identity(**fields),
            artifact_id=record.artifact_id,
            state="ready",
        )
        if not self.reader.commit(generation, [item], settings, selection_id=None):
            return self._ok("unavailable", reason="superseded", effects=job.ledger.to_json())
        assert self.reader.pending is not None
        self.reader.pending.replacing = True
        outcome = self.reader.start(generation)
        return self._ok(sample=True, start=outcome, playback=self.reader.playback(), effects=job.ledger.to_json())

    def _schedule_lookahead(self) -> None:
        """Authorized one-item look-ahead of the existing plan (never new resolution)."""
        if self._closed or (self._lookahead is not None and not self._lookahead.done()):
            return
        candidate = next((i for i in self.reader.queue[:1] if i.state == "pending"), None)
        current = self.reader.current
        if current is not None and current.state == "pending":
            candidate = current
        if candidate is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._lookahead = loop.create_task(self._prepare_ahead(candidate), name="pl-lookahead")

    async def _prepare_ahead(self, item: PlanItem) -> None:
        item.state = "preparing"
        try:
            await self._prepare_item(item, None, {"access": item.access, "reuse": item.reuse})
        except asyncio.CancelledError:
            item.state = "pending"
            raise
        except (PLError, Unavailable) as exc:
            item.state = "unavailable"
            item.failure = {"reason": exc.reason} if isinstance(exc, Unavailable) else {"code": exc.code}
        except Exception as exc:  # noqa: BLE001 -- recorded, never reflected
            item.state = "unavailable"
            item.failure = {"reason": "preparation_failed", "exception_type": type(exc).__name__}
        self.reader.item_ready(item)
        self._lookahead = None
        self._schedule_lookahead()

    # ================================================================== lending
    async def _lending(self, args: Json, job: Job, operation_id: str) -> Json:
        if "confirmation_id" in args:
            confirmation = self.refs.consume("pl_lending", cast(str, args["confirmation_id"]))
            plan = confirmation.plan
            if canonical({"ids": plan["ids"], "collection_revision": self.collection_revision}) != confirmation.binding:
                raise Clarify("state_changed", detail="confirmation_scope_changed")
            targets = [self.refs.entity(i) for i in cast(list[str], plan["ids"])]
            return await self._lending_apply(cast(LendingAction, plan["action"]), targets, job, operation_id)
        action = cast(str, args["action"])
        if action == "reconcile":
            return await self._reconcile(cast(str, args["operation_id"]), job)
        expected = args.get("expected_collection_revision")
        if expected is not None and expected != self.collection_revision:
            raise Clarify("state_changed", collection_revision=self.collection_revision)
        selection = await self.resolver.resolve(cast(Json, args["target"]), network=True)
        if not selection.coverage.membership_complete:
            raise Clarify("partial_selection", coverage=selection.coverage.to_json())
        targets = [self._lending_target(cast(LendingAction, action), self.refs.entity(m)) for m in selection.members]
        if len(targets) > 1:
            ids = [entity_id(t.key) for t in targets]
            binding = {"ids": ids, "collection_revision": self.collection_revision}
            confirmation = self.refs.confirm("pl_lending", action, binding, {"ids": ids, "action": action})
            return self._ok(
                "confirmation_required",
                confirmation_id=confirmation.confirmation_id,
                action=action,
                affected_ids=ids,
                count=len(ids),
                proposed_effects=[{"kind": action, "target_ids": ids, "state": "not_committed"}],
                expires_in_seconds=300,
            )
        return await self._lending_apply(cast(LendingAction, action), targets, job, operation_id)

    def _lending_target(self, action: LendingAction, entity: SourceEntity) -> SourceEntity:
        kind = entity.key.type
        if action in {"subscribe", "unsubscribe"}:
            if kind == "publication":
                raise Clarify("ambiguous_target", reason_detail="choose_publication_form", entity_id=entity_id(entity.key))
            if kind not in {"publication_form", "subscription"}:
                raise Unavailable("wrong_target_type", entity_id=entity_id(entity.key), type=kind)
            return entity
        if kind == "loan" and action in {"return", "renew"}:
            return entity
        if kind != "book":
            raise Unavailable("wrong_target_type", entity_id=entity_id(entity.key), type=kind)
        return entity

    async def _lending_apply(self, action: LendingAction, targets: list[SourceEntity], job: Job, operation_id: str) -> Json:
        job.stage = "acquiring"
        rows: list[Json] = []
        for entity in targets:
            rows.append(await self._write(action, entity, job.ledger, operation_id))
        return self._ok(
            action=action,
            objects=rows,
            effects=job.ledger.to_json(),
            collection_revision=self.collection_revision,
            note="Geen audio gestart; lokale kopieën en geschiedenis ongewijzigd.",
        )

    async def _reconcile(self, operation_id: str, job: Job) -> Json:
        operation = self.operations.get(operation_id)
        if operation is None:
            raise Unavailable("expired_reference", reference=operation_id)
        rows: list[Json] = []
        for key in list(operation.unresolved):
            action = operation.actions.get(key, operation.action)
            desired = DESIRED_STATE.get(action)
            if desired is None:
                rows.append({"target_id": entity_id(key), "state": "unknown", "detail": "renewal_not_readable"})
                continue
            state = await self.source.remote_state(key, desired[0])
            committed = state.state == desired[1]
            job.ledger.add(
                f"reconcile_{action}",
                [entity_id(key)],
                "committed" if committed else "not_committed",
                state.state,
            )
            operation.unresolved.discard(key)
            self.fences.pop(key, None)
            if committed:
                self.collection_revision += 1
            if desired[0] in {"loan", "subscription"} and state.state in {
                "borrowed", "not_borrowed", "subscribed", "not_subscribed",
            }:
                entity = next(target for target in operation.targets if target.key == key)
                self._record_access(entity, entitled=state.state in {"borrowed", "subscribed"})
            rows.append({"target_id": entity_id(key), "remote_state": state.state, "as_of": state.as_of.isoformat()})
        return self._ok(operation_id=operation_id, reconciled=rows, effects=job.ledger.to_json())

    # ================================================================== library
    async def _library(self, args: Json, job: Job, operation_id: str) -> Json:
        if "confirmation_id" in args:
            confirmation = self.refs.consume("pl_library", cast(str, args["confirmation_id"]))
            args = copy.deepcopy(cast(Json, confirmation.plan["args"]))
            args["_confirmed"] = confirmation.binding
        action = cast(str, args["action"])
        network = args.get("access", "online_allowed") == "online_allowed"
        fmt = cast(str, args.get("format", "audio"))
        selection = await self.resolver.resolve(cast(Json, args["target"]), network=network)
        playables, coverage = await self.resolver.expand(selection, network=network)
        if not coverage.membership_complete:
            raise Clarify("partial_selection", coverage=coverage.to_json())
        books = [p for p in playables if content_kind(p.entity) == "book"]
        if books and fmt in {"text", "both"}:
            raise Unavailable("no_authorized_text", entity_ids=[entity_id(p.entity.key) for p in books])
        items = self._plan_items(playables, args, selection)
        if action == "estimate":
            return await self._estimate(items, args, network=network)
        acquisitions: list[Json] = []
        if action == "prepare":
            acquisitions = await self._required_acquisitions(items, args, network=network)
            if fmt != "text":
                self._check_tts_policy(items, args)
            if "_confirmed" in args:
                self._validate_acquisition_confirmation(args, acquisitions, selection)
            elif len(acquisitions) > 1:
                return self._confirm_acquisitions("pl_library", args, acquisitions, selection)
            await self._acquire(acquisitions, job, operation_id)
        refresh = action == "refresh"
        rows: list[Json] = []
        job.total_units = len(items)
        for item in items:
            try:
                if item.kind == "book":
                    record = await self._prepare_book(item.owner_id, job, local_only=not network, require_cached=False, refresh=refresh)
                elif fmt == "text":
                    record = await self._prepare_text(item.entity_id, job, local_only=not network, require_cached=False, refresh=refresh)
                else:
                    record = await self._prepare_article(
                        item.entity_id, item.narration, job, local_only=not network, require_cached=False, refresh=refresh
                    )
                rows.append({"entity_id": item.entity_id, "artifact": record.public(), "complete": True})
            except (PLError, Unavailable) as exc:
                rows.append(
                    {
                        "entity_id": item.entity_id,
                        "complete": False,
                        "failure": {"reason": exc.reason} if isinstance(exc, Unavailable) else {
                            "code": exc.code, "reason": exc.reason, "retry": exc.retry,
                        },
                    }
                )
            job.completed_units += 1
        complete = all(r["complete"] for r in rows)
        return self._ok(
            "ready" if complete else "partial",
            action=action,
            items=rows,
            offline_ready=complete,
            storage=self.retention.snapshot(),
            effects=job.ledger.to_json(),
        )

    async def _estimate(self, items: list[PlanItem], args: Json, *, network: bool) -> Json:
        if any(i.kind == "book" for i in items):
            raise Unavailable("wrong_target_type", detail="estimate_is_tts_only")
        chars = 0
        cached = 0
        unknown: list[str] = []
        for item in items:
            if self.artifacts.find(item.owner_id, "article_audio", narration=item.identity.narration):
                cached += 1
                continue
            try:
                blocks, _version = await self._article_blocks(self.refs.entity(item.entity_id), network=network)
            except Unavailable:
                unknown.append(item.entity_id)
                continue
            chars += sum(len(b.text) for b in self.narration_blocks(blocks, cast(list[str], item.narration["parts"])))
        price = self.config.tts_price_per_million_chars
        return self._ok(
            estimate={
                "model": TTS_MODEL,
                "characters": chars,
                "cache_hits": cached,
                "unknown_items": unknown,
                "price": None if price is None else round(price * chars / 1_000_000, 4),
                "currency": self.config.tts_price_currency,
                "price_as_of": self.config.tts_price_as_of,
                "price_status": "unknown" if price is None else "configured",
            },
            generated=False,
        )

    def _library_delete(self, args: Json, operation_id: str) -> Json:
        if "confirmation_id" in args:
            confirmation = self.refs.consume("pl_library", cast(str, args["confirmation_id"]))
            ids = cast(list[str], confirmation.plan["artifact_ids"])
            if canonical(self._delete_binding(ids)) != confirmation.binding:
                raise Clarify("state_changed", detail="confirmation_scope_changed")
            return self._delete(ids, operation_id)
        selection = self._resolve_local(cast(Json, args["target"]))
        fmt = cast(str | None, args.get("format"))
        kinds = {
            None: {"book_audio", "book_preview", "article_audio", "article_text"},
            "audio": {"book_audio", "book_preview", "article_audio"},
            "text": {"article_text"},
            "both": {"book_audio", "book_preview", "article_audio", "article_text"},
        }[fmt]
        members = set(selection.members)
        ids = [
            r.artifact_id
            for r in self.artifacts.records()
            if r.kind in kinds and (r.owner_id in members or r.artifact_id in members)
        ]
        if not ids:
            raise Unavailable("not_offline_ready", detail="no_local_copies")
        conflicts = [i for i in ids if self.artifacts.leased(i) or i in self.reader.focus_ids()]
        if conflicts:
            return self._ok(
                "unavailable",
                reason="in_use",
                conflicts=conflicts,
                scope=ids,
                note="Een spelend of gebruikt bestand wordt niet verwijderd.",
            )
        if len(ids) > 1:
            binding = self._delete_binding(ids)
            confirmation = self.refs.confirm("pl_library", "delete", binding, {"artifact_ids": ids})
            return self._ok(
                "confirmation_required",
                confirmation_id=confirmation.confirmation_id,
                action="delete",
                artifact_ids=ids,
                count=len(ids),
                bytes=binding["bytes"],
                expires_in_seconds=300,
            )
        return self._delete(ids, operation_id)

    def _delete_binding(self, ids: list[str]) -> Json:
        records = [self.artifacts.get(i) for i in ids]
        return {
            "ids": ids,
            "versions": [r.source_version if r else None for r in records],
            "bytes": sum(r.bytes for r in records if r),
        }

    def _delete(self, ids: list[str], operation_id: str) -> Json:
        ledger = Ledger()
        for identifier in ids:
            if self.artifacts.leased(identifier) or identifier in self.reader.focus_ids():
                ledger.add("artifact_deleted", [identifier], "not_committed", "in_use")
                continue
            if self.artifacts.get(identifier) is None:
                ledger.add("artifact_deleted", [identifier], "not_committed", "already_absent")
                continue
            self.artifacts.delete(identifier, reason="manual")
            ledger.add("artifact_deleted", [identifier], "committed", "local_copy_only")
        return self._ok(
            operation_id=operation_id,
            effects=ledger.to_json(),
            storage=self.retention.snapshot(),
            note="Alleen lokale kopieën; lening en luistergeschiedenis blijven.",
        )

    # ================================================================== lifecycle
    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._lookahead is not None:
            self._lookahead.cancel()
            await asyncio.gather(self._lookahead, return_exceptions=True)
        await self.jobs.close()
        self.reader.close()


class ContentFacade:
    """One ``ContentPlayer`` view (book or newspaper) of the shared Passend Lezen reader."""

    def __init__(
        self,
        provider: PassendLezenProvider,
        kind: Literal["book", "newspaper"],
        unavailable: Callable[[str], Exception],
    ) -> None:
        self._provider = provider
        self._kind: Literal["book", "newspaper"] = kind
        self._unavailable = unavailable

    @property
    def kind(self) -> str:
        return self._kind

    def _mine(self) -> bool:
        return self._provider._active_kind() == self._kind  # pyright: ignore[reportPrivateUsage]

    def is_playing(self) -> bool:
        return self._mine() and self._provider.reader.player.is_playing()

    def has_resumable(self) -> bool:
        return self._provider.has_resumable(self._kind)

    def pause(self) -> None:
        if self._mine():
            self._provider.interrupt()

    def resume(self) -> None:
        if not self._mine():
            raise self._unavailable("Er staat geen " + ("boek" if self._kind == "book" else "krant") + " klaar.")
        try:
            self._provider.reader.resume(None, authorized=True)
        except Unavailable as exc:
            raise self._unavailable(_DUTCH_REASONS.get(exc.reason, "Dit kan nu niet worden hervat.")) from exc

    def snapshot(self) -> Json:
        return self._provider.content_snapshot() if self._mine() else {"state": "idle"}


_DUTCH_REASONS: Mapping[str, str] = {
    "missing_context": "Er is niets om te hervatten.",
    "not_offline_ready": "De audio is niet (meer) lokaal beschikbaar.",
    "waiting_for_item": "Het volgende onderdeel is nog niet klaar.",
    "output_not_permitted": "Afspelen is nu niet toegestaan.",
}
