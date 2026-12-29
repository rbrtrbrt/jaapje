"""Process-owned content integration, independent of any Gemini connection."""

from __future__ import annotations

import asyncio
import logging
import os
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from google.genai import types

from providers.passend_lezen.module.artifacts import ArtifactStore, require_ssd_root
from providers.passend_lezen.module.contracts import TOOLS, PLError, Unavailable
from providers.passend_lezen.module.local_player import LocalPlayer
from providers.passend_lezen.module.narration import GeminiNarrator
from providers.passend_lezen.module.ports import Invocation, SystemClock
from providers.passend_lezen.module.ports import StartOutcome as ProviderStartOutcome
from providers.passend_lezen.module.projection import SnapshotPublisher
from providers.passend_lezen.module.retention import RetentionConfig
from providers.passend_lezen.module.service import (
    ContentFacade,
    PassendLezenProvider,
    ProviderConfig,
)
from providers.passend_lezen.module.source import PassendLezenSource
from providers.passend_lezen.module.source_adapter import SourceAdapter
from providers.passend_lezen.module.source_models import Secret
from providers.passend_lezen.module.source_reader import ChromiumReader
from providers.passend_lezen.module.state import HistoryStore
from providers.passend_lezen.module.validation import declarations as pl_declarations

from .audio import AudioHAL
from .audio_hifi import HiFiOutput
from .audio_reading import HALReadingOutput
from .config import JAAPJE_VOICE, NRC_VOICE, TROUW_VOICE, ConfigurationError, ContentConfig
from .content_host import (
    Activation,
    ActivationEvent,
    ContentHost,
    ContentKind,
    ContentUnavailable,
    StartOutcome,
    StartTicket,
)
from .lifecycle import Cleanup, blocking
from .memory import MemoryWorker, SetPreference
from .music import MusicLibrary, MusicRootError, RecencyStore
from .music.plan_store import PlanStore
from .music.player import MusicPlayer
from .music.tools import MusicTools
from .progress_projection import HistoryMemoryProjection
from .provenance import CallContext
from .tools import ToolRegistry

if TYPE_CHECKING:
    from .agent import JaapjeAgent

logger = logging.getLogger(__name__)


class _ProviderTicket:
    def __init__(self, ticket: StartTicket) -> None:
        self._ticket = ticket

    @property
    def valid(self) -> bool:
        return self._ticket.valid

    def commit(self, start: Callable[[], None]) -> ProviderStartOutcome:
        def start_content() -> None:
            try:
                start()
            except Unavailable as exc:
                raise ContentUnavailable(exc.reason) from exc
            except PLError as exc:
                raise ContentUnavailable(exc.reason or exc.code) from exc

        outcome = self._ticket.commit(start_content)
        if outcome == StartOutcome.FAILED:
            raise PLError("output_unavailable", "De geluidsuitvoer kon niet starten.")
        return outcome.value

    def cancel(self) -> None:
        self._ticket.cancel()


class ProviderHostAdapter:
    """Translate provider start requests without granting model-authored activation.

    Provider jobs may finish after a conversation. Only the process host's original
    activation and ticket generation can authorize their playback; status completion
    is never fresh start authorization.
    """

    def __init__(self, host: ContentHost) -> None:
        self._host = host

    def request_start(self, kind: str, activation: object | None) -> _ProviderTicket:
        if not isinstance(activation, Activation):
            raise PLError(
                "state_changed",
                "Deze opdracht hoort niet bij een actieve gebruikersaanvraag.",
                reason="activation_required",
            )
        return _ProviderTicket(self._host.request_start(ContentKind(kind), activation))

    def pause(self, kind: str) -> None:
        self._host.pause(ContentKind(kind))

    def record_background(self, kind: str, message: str) -> None:
        self._host.record_background(ContentKind(kind), message)


class _ReadingContent:
    """Adapt provider-local kind names to the process host's closed kind type."""

    def __init__(self, player: ContentFacade) -> None:
        self.kind = ContentKind(player.kind)
        self._player = player

    def is_playing(self) -> bool:
        return self._player.is_playing()

    def has_resumable(self) -> bool:
        return self._player.has_resumable()

    def pause(self) -> None:
        self._player.pause()

    def resume(self) -> None:
        try:
            self._player.resume()
        except (PLError, ValueError) as exc:
            raise ContentUnavailable("Het voorlezen kon niet worden hervat.") from exc
        if not self._player.is_playing():
            raise ContentUnavailable("Het voorlezen is nog niet beschikbaar.")

    def snapshot(self) -> Mapping[str, object]:
        return self._player.snapshot()


def _authorized(env: Mapping[str, str], key: str) -> bool:
    value = env.get(key, "false").strip().lower()
    if value not in {"true", "false", "1", "0"}:
        raise ConfigurationError(f"{key} must be true or false")
    return value in {"true", "1"}


def _prepare_storage(config: ContentConfig) -> None:
    """Validate the actual mount before creating private state."""
    if not config.storage_mount.is_mount():
        raise ConfigurationError("required content SSD mount is unavailable")
    mount = config.storage_mount.resolve(strict=True)
    data = config.data_dir.resolve()
    if not data.is_relative_to(mount):
        raise ConfigurationError("private content root escapes the SSD mount")
    library = config.music_root.resolve()
    if library.is_relative_to(data) or data.is_relative_to(library):
        raise ConfigurationError("music library overlaps private content state")
    for path in (config.data_dir, config.pl_data_dir, config.music_state_dir, config.data_dir / "tmp"):
        if path is None:
            raise ConfigurationError("private content path is not configured")
        if not path.resolve().is_relative_to(data):
            raise ConfigurationError("private content state escapes its instance")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.stat().st_dev != mount.stat().st_dev:
            raise ConfigurationError("private content state is not on the required SSD")
        path.chmod(0o700)


class ContentRuntime:
    """Process-owned providers, local players and one-way progress projection."""

    def __init__(
        self, *, host: ContentHost, hal: AudioHAL, memory: MemoryWorker,
        provider: PassendLezenProvider, source: PassendLezenSource,
        narrator: GeminiNarrator, reading: LocalPlayer, artifacts: ArtifactStore,
        history: HistoryStore, library: MusicLibrary, music: MusicPlayer,
        music_tools: MusicTools, projection: HistoryMemoryProjection, hifi: HiFiOutput,
    ) -> None:
        self.host, self.hal, self.memory = host, hal, memory
        self.provider, self.source, self.narrator = provider, source, narrator
        self.reading, self.artifacts, self.history = reading, artifacts, history
        self.library, self.music, self.music_tools = library, music, music_tools
        self.projection = projection
        self.hifi = hifi
        self._jobs: OrderedDict[tuple[str, str], tuple[int, str]] = OrderedDict()
        self._preference_signature: tuple[object, ...] | None = None
        self._pending: deque[tuple[int, dict[str, Any]]] = deque(maxlen=8)
        self._recent: deque[dict[str, object]] = deque(maxlen=8)
        self._closed = False

    def activation_for(self, context: CallContext) -> Activation | None:
        activation = self.host.activation
        return activation if activation is not None and activation.id == context.activation_id else None

    async def refresh_preferences(self, *, expected_revision: int | None = None) -> bool:
        values = {
            key: await self.memory.effective_preference(key)
            for key in ("book_speed", "newspaper_speed", "speech_volume")
        }
        if expected_revision is not None and self.provider.reader.revision != expected_revision:
            return False
        signature = tuple((key, pref.status, pref.value) for key, pref in values.items())
        if signature == self._preference_signature:
            return True

        def number(key: str) -> float | None:
            pref = values[key]
            value = pref.value
            if pref.status in {"explicit", "fallback"} and isinstance(value, (float, int)) and not isinstance(value, bool):
                return float(value)
            return None

        volume = number("speech_volume")
        if values["speech_volume"].status == "fallback":
            volume = self.hal.baseline_speech_gain
        self.provider.apply_preferences(
            book_speed=number("book_speed"), newspaper_speed=number("newspaper_speed"),
            speech_volume=volume,
            book_speed_state=values["book_speed"].status,
            newspaper_speed_state=values["newspaper_speed"].status,
            speech_volume_state=values["speech_volume"].status,
        )
        if volume is not None and volume != self.hal.speech_gain:
            self.hal.set_speech_gain(volume)
        self._preference_signature = signature
        return True

    def install(self, registry: ToolRegistry) -> list[types.Tool]:
        for name in TOOLS:
            registry.register(name, self._provider_handler(name))
        for name, handler in self.music_tools.handlers().items():
            registry.register(name, handler)
        return [types.Tool(function_declarations=[*pl_declarations(), *self.music_tools.declarations()])]

    def _provider_handler(self, name: str) -> Callable[[dict[str, Any], CallContext], object]:
        async def handle(arguments: dict[str, Any], context: CallContext) -> object:
            await self.refresh_preferences()
            activation = self.activation_for(context)
            invocation = Invocation(
                call_id=context.call_id,
                invocation_id=None if context.call_id is None else (
                    f"{context.run_id}:{context.session_id}:{context.turn_id}:{context.call_id}"
                ),
                activation=activation, input_at=context.input_at,
            )
            if activation is not None and name not in {"pl_status", "pl_control"}:
                self.host.record_activation_event(activation, ActivationEvent.OTHER_REQUEST)
            if name == "pl_control" and arguments.get("command") == "settings":
                result = await self._apply_settings(arguments, context, invocation)
            else:
                result = await self.provider.call(name, arguments, invocation=invocation)
            job_id, operation_id = result.get("job_id"), result.get("operation_id")
            if (
                result.get("status") == "accepted" and activation is not None
                and isinstance(job_id, str) and isinstance(operation_id, str)
            ):
                self._jobs[(job_id, operation_id)] = (activation.id, name)
                while len(self._jobs) > 64:
                    self._jobs.popitem(last=False)
            return result
        return handle

    async def _apply_settings(
        self, arguments: dict[str, Any], context: CallContext, invocation: Invocation,
    ) -> dict[str, Any]:
        async def authorize(normalized: dict[str, Any]) -> dict[str, Any] | None:
            return await self._persist_settings(normalized, context)

        # The provider's single original-invocation ledger admits this callback
        # before any canonical preference or output effect.
        return await self.provider.call(
            "pl_control", arguments, invocation=invocation, before_settings=authorize,
        )

    async def _persist_settings(
        self, arguments: dict[str, Any], context: CallContext,
    ) -> dict[str, Any] | None:
        preview = self.provider.preview_settings(arguments)
        if preview.get("status") != "ready":
            return preview
        values = preview["settings"]["values"]
        changed: dict[str, float] = {}
        normalized = dict(arguments)
        if "volume" in values:
            changed["speech_volume"] = float(values["volume"])
            normalized.pop("volume_delta", None)
            normalized["volume"] = changed["speech_volume"]
        scope = arguments.get("scope", "item")
        if "speed" in values and scope != "item":
            for kind in ("book", "newspaper"):
                if scope in {f"{kind}_default", "all_defaults"}:
                    changed[f"{kind}_speed"] = float(values["speed"])
            normalized.pop("speed_delta", None)
            normalized["speed"] = float(values["speed"])
        if not changed:
            return None
        persisted: list[str] = []
        before_revision = self.provider.reader.revision
        for key, value in changed.items():
            stored = await self.memory.apply(SetPreference(key=key, value=str(value)), context)
            if stored.status != "ok":
                return {
                    "status": "partial" if persisted else "unavailable",
                    "reason": f"preference_{stored.status}",
                    "message": stored.message,
                    "persisted_preferences": persisted,
                    "preference_persistence": stored.to_json(),
                    "revisions": self.provider.revisions(),
                }
            persisted.append(key)
        if self.provider.reader.revision != before_revision or not await self.refresh_preferences(
            expected_revision=before_revision,
        ):
            return {
                "status": "partial", "reason": "playback_changed_after_preference_write",
                "message": "De voorkeur is bewaard; de luistertoestand veranderde, dus niet opnieuw toegepast.",
                "persisted_preferences": persisted, "revisions": self.provider.revisions(),
            }
        # The original guard was validated before the canonical write. Refreshing
        # this very setting may itself advance the playback revision.
        normalized.pop("expected_playback_revision", None)
        arguments.clear()
        arguments.update(normalized)
        return None

    async def serve(self, agent: JaapjeAgent) -> None:
        """Only still-authorized foreground results may reach an existing conversation."""
        try:
            while not self._closed:
                self.provider.poll_timers()
                while not self.provider.events.empty():
                    event = self.provider.events.get_nowait()
                    job_id, operation_id = event.get("job_id"), event.get("operation_id")
                    origin = self._jobs.pop((job_id, operation_id), None) if (
                        isinstance(job_id, str) and isinstance(operation_id, str)
                    ) else None
                    if origin is not None and origin[1] != "pl_library":
                        self._pending.append((origin[0], event))
                    else:
                        self._retain_status(event)
                for _ in range(len(self._pending)):
                    activation_id, event = self._pending.popleft()
                    active = self.host.activation
                    if active is None or active.id != activation_id:
                        self._retain_status(event)
                    elif not await agent.deliver_content_completion(event, activation_id=activation_id):
                        self._pending.append((activation_id, event))
                if self.host.snapshot().get("pending_start") is not None:
                    agent.request_end()
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            raise
        except Exception:
            agent.request_shutdown()
            raise

    def _retain_status(self, event: dict[str, Any]) -> None:
        self._recent.append({
            "job_id": event.get("job_id"), "operation_id": event.get("operation_id"),
            "event": event.get("kind"), "available_via": "pl_status",
        })

    def snapshot(self) -> dict[str, object]:
        return {
            "host": self.host.snapshot(), "reading": self.provider.content_snapshot(),
            "music": self.music.snapshot(), "projection": self.projection.health_snapshot(),
            "background": list(self._recent),
        }

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        cleanup = Cleanup()
        await cleanup.run("provider jobs and reading plan", self.provider.close(), timeout=8)
        await cleanup.run("music plan", blocking(self.music.close, timeout=4), timeout=5)
        await cleanup.run("reading decoder", self.reading.close(), timeout=5)
        await cleanup.run("narration client", self.narrator.close())
        await cleanup.run("source client", self.source.aclose())
        await cleanup.run("artifact index", blocking(self.artifacts.close))
        await cleanup.run("canonical history", blocking(self.history.close))
        cleanup.finish()


async def open_content(
    config: ContentConfig, *, hal: AudioHAL, host: ContentHost,
    memory: MemoryWorker, api_key: str,
    environ: Mapping[str, str] | None = None,
) -> ContentRuntime:
    env = os.environ if environ is None else environ
    download_policy = _authorized(env, "JAAPJE_PL_DOWNLOAD_CONDITIONS_ACCEPTED")
    offline_policy = _authorized(env, "JAAPJE_PL_OFFLINE_AUTHORIZED")
    await asyncio.to_thread(_prepare_storage, config)
    assert config.pl_data_dir is not None and config.music_state_dir is not None
    owned: list[tuple[str, Callable[[], Awaitable[object]]]] = []
    try:
        root = require_ssd_root(
            config.pl_data_dir, config.storage_mount, is_mount=lambda mount: mount.is_mount()
        )
        clock = SystemClock()
        artifacts = ArtifactStore(root, clock=clock)
        owned.append(("artifact index", lambda: blocking(artifacts.close)))
        projection = HistoryMemoryProjection(
            memory.submit_progress,
            current_book=lambda: (
                provider.reader.current.entity_id
                if provider.reader.current is not None and provider.reader.current.kind == "book" else None
            ),
            focus=lambda: host.focus,
        )
        history = HistoryStore(root, clock=clock, publisher=SnapshotPublisher(projection.accept))
        owned.append(("canonical history", lambda: blocking(history.close)))
        email, password = env.get("PASSEND_LEZEN_EMAIL"), env.get("PASSEND_LEZEN_PASSWORD")
        source = PassendLezenSource(
            Secret(email) if email else None, Secret(password) if password else None,
            reader=ChromiumReader(config.data_dir / "tmp"),
        )
        owned.append(("source client", source.aclose))
        narrator = GeminiNarrator(api_key, external_processing_authorized=config.tts_authorized)
        owned.append(("narration client", narrator.close))
        reading = LocalPlayer(HALReadingOutput(hal))
        owned.append(("reading decoder", reading.close))
        provider = PassendLezenProvider(
            source=SourceAdapter(source, download_conditions_accepted=download_policy),
            narrator=narrator, player=reading, artifacts=artifacts, history=history,
            host=ProviderHostAdapter(host), clock=clock,
            retention=RetentionConfig(cap_fraction=config.cache_cap_percent / 100),
            config=ProviderConfig(
                tts_authorized=config.tts_authorized, offline_authorized=offline_policy,
                default_profile="neutral", reserved_voice=JAAPJE_VOICE,
                publication_voices={"Trouw": TROUW_VOICE, "NRC": NRC_VOICE},
            ),
        )
        owned.append(("provider jobs", provider.close))
        library = MusicLibrary(config.music_root)
        try:
            await asyncio.to_thread(library.rescan)
        except MusicRootError:
            logger.warning("Music library unavailable; configured root was not substituted")
        recency = RecencyStore(config.music_state_dir / "recency.json")
        hifi = hal.create_hifi_output(config.music_device_name)
        music = MusicPlayer(lambda: library.catalog, hifi,
                            PlanStore(config.music_state_dir / "plan.json"), recency)
        owned.append(("music plan", lambda: blocking(music.close, timeout=4)))

        def activation_for(context: CallContext) -> Activation | None:
            activation = host.activation
            return activation if activation is not None and activation.id == context.activation_id else None

        music_tools = MusicTools(
            music, lambda: library.catalog, recency, host, activation_for=activation_for,
        )
        for player in provider.content_players(ContentUnavailable):
            host.register(_ReadingContent(player))
        runtime = ContentRuntime(
            host=host, hal=hal, memory=memory, provider=provider, source=source, narrator=narrator,
            reading=reading, artifacts=artifacts, history=history, library=library, music=music,
            music_tools=music_tools, projection=projection, hifi=hifi,
        )
        projection.accept(history.snapshot())
        memory.set_progress_source(projection.current_progress)
        await runtime.refresh_preferences()
        return runtime
    except BaseException as primary:
        cleanup = Cleanup()
        for stage, close in reversed(owned):
            await cleanup.run(stage, close(), timeout=8)
        cleanup.finish(primary)
        raise
