"""Gemini Live session management with audio I/O and tool handling."""

import asyncio
import base64
import contextlib
import inspect
import json
import logging
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from google import genai
from google.genai import errors, types

from .activation import CommandUnavailableError, Detector, LocalWakeListener, NoReplyError, Wake
from .announcements import TEXT, AnnouncementKind
from .audio import AudioHAL, PlaybackSpeechGate, pcm16_rms_dbfs
from .capture import CaptureBridgeClosed
from .config import JAAPJE_VOICE
from .console import ConsoleSink
from .content_host import (
    Activation,
    ActivationEvent,
    ContentHost,
    ContentKind,
    ContentUnavailable,
    ResumeOffer,
    ResumeOutcome,
    ResumeStatus,
    StartOutcome,
)
from .conversation_archive import ConversationArchive
from .gemini_events import (
    GoAway,
    InputTranscriptDelta,
    Interrupted,
    ModelAudio,
    OutputTranscriptDelta,
    ToolCall,
    ToolCancellation,
    TurnComplete,
    decode,
)
from .health import RuntimeHealth
from .host_tools import HOST_INSTRUCTIONS, host_declarations, register_host_tools
from .lifecycle import Cleanup, blocking
from .memory import MemoryWorker
from .outage import FailureKind, OutageController
from .provenance import CallContext
from .tools import ToolRegistry, declarations
from .transcript import ConversationTranscript, ToolOutcome
from .voice_intents import (
    OFFERS,
    bare_wake,
    goodbye,
    reader_position_requested,
    requested_source,
    resume_call,
)

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-4-live"
GOODBYE_REPLY_SECONDS = 3.0  # Bound a missing Live turn end, independently of playback drain.
CUE_TIMEOUT_SECONDS = 2.0
"""Bound for rendering a 200 ms listening cue; a silent output path fails closed."""


@dataclass
class VadConfig:
    """Gemini's own server-side VAD sensitivity — see spike-22-aec-plan.md §0.3."""

    start_sensitivity: types.StartSensitivity = types.StartSensitivity.START_SENSITIVITY_HIGH
    end_of_speech_sensitivity: types.EndSensitivity = types.EndSensitivity.END_SENSITIVITY_LOW
    prefix_padding_ms: int = 120
    silence_duration_ms: int = 600


PERSONALITY_PROMPT = """Je bent Jaapje, een stemassistent voor visueel beperkte gebruikers in Nederland.

Jouw persoonlijkheid:
- Je spreekt altijd in het Nederlands, op een warme en vriendelijke toon (gezellig-modus)
- Je bent behulpzaam, geduldig en begripvol
- Je houdt antwoorden kort en to the point, tenzij de gebruiker om meer detail vraagt
- Je gebruikt de beschikbare functies (tools) om de gebruiker te helpen, zoals nieuws ophalen of de tijd vertellen
- Als je het antwoord niet weet, zeg je dat eerlijk"""



type SystemInstructionProvider = Callable[[], Awaitable[str]]
"""Awaited once per authorized activation, before acquiring any cloud resource."""


def live_client(api_key: str) -> genai.Client:
    # Let the WebSocket abort a stalled close handshake and confirm transport
    # loss before Cleanup's four-second session guard cancels the SDK.
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(async_client_args={"close_timeout": 2.0}),
    )


def static_instruction(text: str) -> SystemInstructionProvider:
    async def provide() -> str:
        return text

    return provide


def with_host_instructions(base: SystemInstructionProvider) -> SystemInstructionProvider:
    async def provide() -> str:
        return await base() + "\n" + HOST_INSTRUCTIONS

    return provide


class JaapjeAgent:
    """Orchestrates AudioHAL + Gemini Live + ToolRegistry."""

    def __init__(
        self,
        hal: AudioHAL,
        registry: ToolRegistry,
        api_key: str,
        system_instruction: SystemInstructionProvider | None = None,
        model: str = DEFAULT_MODEL,
        vad_config: VadConfig | None = None,
        gate: PlaybackSpeechGate | None = None,
        health: RuntimeHealth | None = None,
        transcript: ConversationTranscript | None = None,
        console: ConsoleSink | None = None,
        memory: MemoryWorker | None = None,
        detector: Detector | None = None,
        host: ContentHost | None = None,
        outage: OutageController | None = None,
        activation_lock: asyncio.Lock | None = None,
        repeat_guidance: Callable[[], Awaitable[None]] | None = None,
        inactivity_seconds: float = 30.0,
        announce: Callable[[AnnouncementKind], Awaitable[None]] | None = None,
        extra_declarations: list[types.Tool] | None = None,
        recordings: ConversationArchive | None = None,
    ) -> None:
        self.hal = hal
        self.registry = registry
        self.api_key = api_key
        self.system_instruction = with_host_instructions(
            system_instruction or static_instruction(PERSONALITY_PROMPT)
        )
        self.model = model
        self.vad_config = vad_config or VadConfig()
        # None means --no-barge-in-gate: forward every captured frame
        # unfiltered, with no residual-echo suppression at all.
        self.gate = gate
        self.health = health or RuntimeHealth()
        self.transcript = transcript or ConversationTranscript(None)
        self.recordings = recordings
        self._recording_id: str | None = None
        self._recording_attempted = False
        if recordings is not None:
            self.hal.set_conversation_audio_observers(
                capture=recordings.capture_input, playback=recordings.capture_output,
                loss=recordings.mark_incomplete,
            )
        self.console = console
        self.memory = memory
        self._stop = asyncio.Event()
        self._close_task: asyncio.Task[None] | None = None
        self.model_turn_open = False
        self.discard_model_audio = False
        self.send_lock = asyncio.Lock()
        self.conversation_active = False
        self.host = host or ContentHost()
        self.outage = outage
        self.detector = detector
        self.activation_lock = activation_lock or asyncio.Lock()
        self.repeat_guidance = repeat_guidance
        self.inactivity_seconds = inactivity_seconds
        self.announce = announce
        self.extra_declarations = extra_declarations or []
        self.activation: Activation | None = None
        self.listener: LocalWakeListener | None = None
        self._live_session: Any = None
        self._end = asyncio.Event()
        self._goodbye_deadline: float | None = None
        self.last_activity = time.monotonic()
        self._foreground = 0
        self.render_pending = False
        self.model_audio_seen = False
        self.audio_failed = False
        self.live_failed = False
        self._render_loss_start = 0
        self._initial_command = False
        self._offer: ResumeOffer | None = None
        self._first_input = True
        self._resume: ResumeOutcome | None = None
        self._offer_turn = False
        self.wait_music_started: Callable[[], Awaitable[None]] | None = None
        self._music_start: asyncio.Task[None] | None = None
        register_host_tools(self.registry, self.host, self.request_end, self._resume_result)
        self.tool_queue: asyncio.Queue[ToolCall] | None = None
        self.cancelled_tool_calls: set[str] = set()
        self._input_origin: tuple[str, str, str] | None = None
        self._input_text = ""
        self._input_finished: bool | None = False
        self._input_overflow = False
        self._volume_exclusive = True

        self.tool_call_count = 0
        self._shutdown = False

    @property
    def is_shutdown(self) -> bool:
        return self._shutdown

    def print_devices(self) -> None:
        devices = self.hal.list_devices()
        default_input = self.hal.get_default_input_device()

        self.say("\nBeschikbare audio apparaten:")
        for dev in devices:
            icon = ""
            if dev["max_input_channels"] > 0 and dev["max_output_channels"] == 0:
                icon = "🎤"
            elif dev["max_output_channels"] > 0 and dev["max_input_channels"] == 0:
                icon = "🔊"
            else:
                icon = "🎤🔊"
            marker = ""
            if default_input and dev["index"] == default_input["index"]:
                marker = " ← standaard mic"
            self.say(f"  {icon} [{dev['index']}] {dev['name']}{marker}")

        self.say(
            f"\nMic sample rate: {self.hal.config.input_sample_rate} Hz, "
            f"Gemini output: {self.hal.config.output_sample_rate} Hz, "
            f"Speaker: {self.hal.config.playback_hardware_rate} Hz, "
            f"channels: {self.hal.config.channels}, "
            f"chunk: {self.hal.config.frames_per_buffer} frames"
        )

        if default_input and default_input["max_output_channels"] > 0:
            self.say(
                f"\n⚠️  Standaard microfoon is '{default_input['name']}' — "
                f"dit lijkt een koptelefoon/headset."
            )
            for dev in devices:
                if dev["max_input_channels"] > 0 and dev["max_output_channels"] == 0:
                    self.say(
                        f"   Gebruik straks --input-device {dev['index']} voor '{dev['name']}'"
                    )
                    break

    def set_input_device(self, index: int) -> None:
        self.hal.set_input_device(index)
        for dev in self.hal.list_devices():
            if dev["index"] == index:
                self.say(f"Microfoon ingesteld op: [{index}] {dev['name']}")

    def set_output_device(self, index: int) -> None:
        self.hal.set_output_device(index)
        for dev in self.hal.list_devices():
            if dev["index"] == index:
                self.say(f"Speaker ingesteld op: [{index}] {dev['name']}")

    async def run_session(self) -> None:
        """Process lifetime: local capture, exactly one connection per wake."""
        if self.detector is None:
            raise ValueError("a local wake detector is required")
        try:
            self._start_mic()
        except Exception:
            self.health.fault("capture_start_failure")
            self.request_shutdown()
            raise
        self.listener = LocalWakeListener(
            self.hal.receive_capture, self.detector,
            threshold_dbfs=self.gate.threshold_dbfs if self.gate is not None else -26.0,
        )
        self.listener.start()
        try:
            while not self._shutdown:
                self.health.connection("local_listening")
                logger.info("[Jaapje] Lokaal luisteren naar Jo Jaapje")
                wake_task = asyncio.create_task(self.listener.wait_wake(), name="wake-wait")
                stop_task = asyncio.create_task(self._stop.wait(), name="wake-stop")
                try:
                    done, _ = await asyncio.wait(
                        (wake_task, stop_task), return_when=asyncio.FIRST_COMPLETED
                    )
                    if stop_task in done:
                        break
                    wake = wake_task.result()
                    async with self.activation_lock:
                        if self.outage is not None and not self.outage.accepts_activation():
                            self.listener.release()
                            continue
                        await self._finish_music_watch()
                        await self._activation(wake)
                finally:
                    cleanup = Cleanup()
                    await cleanup.tasks((wake_task, stop_task))
                    cleanup.finish()
        finally:
            await self._finish_music_watch()
            await self.listener.close()
            self.listener = None

    async def _finish_music_watch(self) -> None:
        if self._music_start is not None:
            self._music_start.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._music_start
            self._music_start = None

    async def _watch_music_start(self, wait: Callable[[], Awaitable[None]]) -> None:
        # Keep wake and outage processing responsive during prebuffer and device open.
        try:
            async with asyncio.timeout(4):
                await wait()
        except (ContentUnavailable, TimeoutError):
            async with self.activation_lock:
                if not self._shutdown and not self.host.suspended:
                    self.host.record_background(ContentKind.MUSIC, "De muziek kon niet starten.")
                    await self._playback_failed()

    async def _playback_failed(self) -> None:
        self.health.increment("content_start_failures")
        if self.announce is not None:
            try:
                await self.announce(AnnouncementKind.PLAYBACK_FAILED)
            except Exception:
                self.health.fault("announcement_failure")

    async def _activation(self, wake: Wake) -> None:
        assert self.listener is not None
        self.activation = self.host.begin_activation()
        activation = self.activation
        self._recording_attempted = False
        self._end.clear()
        self._goodbye_deadline = None
        self.last_activity = time.monotonic()
        self.live_failed = False
        self._connection_cleanup = False
        self._closing_cue_failed = False
        self.clear_turn_input()
        self._first_input = True
        self._offer = None
        self._offer_turn = False
        self._resume = None
        self._volume_exclusive = True
        lost = True
        recording_outcome = "completed"
        connection: asyncio.Task[None] | None = None
        stopped: asyncio.Task[bool] | None = None
        try:
            wake = self.listener.activate(wake)
            self._begin_recording(retained=wake.start is not None)
            connection = asyncio.create_task(self._connection(wake), name="activated-live")
            stopped = asyncio.create_task(self._stop.wait(), name="activation-stop")
            done, _ = await asyncio.wait(
                (connection, stopped), return_when=asyncio.FIRST_COMPLETED
            )
            if stopped in done and not connection.done() and not self._connection_cleanup:
                connection.cancel()
            try:
                await asyncio.shield(connection)
            except asyncio.CancelledError:
                if not self._shutdown:
                    raise
            if not self._shutdown and not self._closing_cue_failed:
                for ticket, kind in self.host.pending_announcements(activation):
                    success = False
                    try:
                        if self.announce is None:
                            raise RuntimeError("required host announcement route is unavailable")
                        await self.announce(kind)
                        success = ticket.valid and not self._shutdown
                    finally:
                        self.host.announcement_rendered(ticket, kind, success=success)
            lost = self._shutdown or self._closing_cue_failed
        except CommandUnavailableError as error:
            logger.warning("[Jaapje] Activatie afgebroken: %s", error)
            recording_outcome = "incomplete"
            self._begin_recording(retained=False)
            self.health.fault("activation_input_unavailable")
            if self.repeat_guidance is not None:
                await self.repeat_guidance()
        except Exception as error:
            recording_outcome = "failed"
            self.health.increment("session_failures")
            if self._shutdown:
                raise
            if self.live_failed and self.outage is not None:
                await self.outage.report_failure(
                    FailureKind.LIVE_CONNECTION_LOST if self._live_entered
                    else FailureKind.LIVE_CONNECT_FAILED,
                    activation_id=activation.id,
                )
            else:
                self.health.fault("activation_failure")
                logger.warning("[Jaapje] Activatie mislukt (%s)", type(error).__name__)
                if self.repeat_guidance is not None:
                    await self.repeat_guidance()
        finally:
            primary = sys.exception()
            cleanup = Cleanup()

            async def finish_owners() -> None:
                if connection is not None:
                    if not connection.done():
                        if not self._connection_cleanup:
                            connection.cancel()
                        try:
                            await connection
                        except asyncio.CancelledError:
                            pass
                        except Exception as error:
                            cleanup.errors.append(error)
                    elif not connection.cancelled():
                        connection.exception()  # retrieve a result racing external cancellation
                if stopped is not None:
                    await cleanup.tasks((stopped,))

            # Resource release is an owned task with bounded stages. Repeated
            # cancellation of its caller must not interrupt SDK/client closure.
            finishing = asyncio.create_task(finish_owners(), name="activation-cleanup")
            while True:
                try:
                    await asyncio.shield(finishing)
                    break
                except asyncio.CancelledError as error:
                    if finishing.cancelled():
                        cleanup.errors.append(RuntimeError("activation cleanup owner was cancelled"))
                        if primary is None:
                            primary = error
                        break
                    if primary is None:
                        primary = error
            if recording_outcome == "completed" and (
                lost or primary is not None or cleanup.errors
            ):
                recording_outcome = "interrupted"
            self._finish_recording(recording_outcome)
            self.listener.release()
            try:
                start = self.host.end_activation(
                    activation, lost=lost or primary is not None or bool(cleanup.errors)
                )
                if start is StartOutcome.FAILED or (
                    self._resume is not None and start is not StartOutcome.STARTED
                    and not lost and primary is None and not cleanup.errors
                    and not self.host.suspended
                ):
                    await self._playback_failed()
                elif (
                    start is StartOutcome.STARTED and self.host.focus is ContentKind.MUSIC
                    and self.wait_music_started is not None
                ):
                    self._music_start = asyncio.create_task(
                        self._watch_music_start(self.wait_music_started), name="music-start"
                    )
            finally:
                self.activation = None
                self._offer = None
                self._resume = None
                self.clear_turn_input()
            cleanup.finish(primary)

    def _begin_recording(self, *, retained: bool = True) -> None:
        archive = self.recordings
        if archive is None or self._recording_attempted or self.activation is None:
            return
        self._recording_attempted = True
        try:
            if not archive.snapshot().get("enabled"):
                return
            frames = (
                self.listener.recording_preroll()
                if retained and self.listener is not None else ()
            )
            now_ns = time.monotonic_ns()
            origin = frames[0].chunk.captured_at_ns if frames else now_ns
            started = datetime.now(UTC) - timedelta(
                microseconds=max(0, (now_ns - origin) // 1000)
            )
            self._recording_id = archive.begin(
                str(self.activation.id), started_at_ns=origin,
                timestamp_utc=started.isoformat(),
            )
            if self._recording_id is not None:
                for captured in frames:
                    archive.capture_input(captured.chunk.data, captured.chunk.captured_at_ns)
        except Exception:
            self.health.fault("conversation_recording_failure")

    def _finish_recording(self, outcome: str) -> None:
        recording_id, self._recording_id = self._recording_id, None
        if recording_id is not None and self.recordings is not None:
            try:
                self.recordings.finish(recording_id, outcome)
            except Exception:
                self.health.fault("conversation_recording_failure")

    def request_end(self) -> None:
        """Semantic end, released only after required foreground responses."""
        self._end.set()

    def clear_turn_input(self) -> None:
        self._input_origin = None
        self._input_text = ""
        self._input_finished = False
        self._input_overflow = False

    def record_other_request(self) -> None:
        self._volume_exclusive = False
        if self.activation is not None:
            self.host.record_activation_event(self.activation, ActivationEvent.OTHER_REQUEST)

    async def observe_user_input(self, text: str, finished: bool | None) -> None:
        """Bounded same-turn ASR for goodbye, resume consent and the volume exception."""
        if self._goodbye_deadline is not None:
            return
        if not text and (not self._input_text or self._input_finished):
            return
        if self._offer is not None and self.listener and self.listener.awaiting_reply:
            return
        if self._offer_turn and text:
            # A silent model may never complete its suppressed greeting.
            self.transcript.complete_turn()
            self.clear_turn_input()
            self._offer_turn = False
        self.transcript.input(text)
        origin = self.transcript.tool_call_origin()
        identity = (origin.run_id, origin.session_id, origin.turn_id)
        # A second utterance can arrive before TurnComplete, e.g. a goodbye
        # while the original question's foreground tool is still running.
        if identity != self._input_origin or self._input_finished:
            self.clear_turn_input()
            self._input_origin = identity
        if self._input_overflow or len(self._input_text) + len(text) > 512:
            self._input_overflow = True
            self._input_finished = False
            self._offer = None
            self.record_other_request()
            return
        self._input_text += text
        self._input_finished = finished
        if finished and not self._offer_turn:
            if not self._volume_phrase():
                self.record_other_request()
            await self._resolve_turn_input()

    @property
    def host_reply(self) -> bool:
        """The local prompt or handoff replaces the model's response."""
        return self._offer_turn or self._resume is not None

    async def finish_user_input(self, *, interrupted: bool) -> None:
        # Some Live transcripts omit `finished`. Never promote an explicitly
        # partial transcript to consent, even at turn completion.
        if not interrupted and self._input_finished is None and not self._offer_turn:
            await self._resolve_turn_input()
        if self._goodbye_deadline is not None:
            self.request_end()
        if not self._offer_turn:
            self._offer = None
        self._offer_turn = False
        self.clear_turn_input()

    def cancel_offer(self) -> None:
        self._offer = None
        self._first_input = False

    def tool_refusal(self, name: str, args: dict[str, Any]) -> dict[str, str] | None:
        if self._goodbye_deadline is not None and name != "end_conversation":
            return {"status": "ending"}
        if name == "resume_content":
            return None  # The host tool reports the decision; it cannot start anything.
        if resume_call(name, args):
            if self._resume is not None:
                return {"status": str(self._resume.status)}
            # A specific saved/interruption position belongs to the reader,
            # not generic continuation. Don't let a tool reinterpret a bare yes.
            if not (
                name == "pl_control" and self._input_finished
                and reader_position_requested(self._input_text, args.get("position"))
            ):
                return {"status": "not_eligible"}
        if self.host_reply:
            return {"status": "not_eligible"}
        return None

    async def _ask_resume(self, offer: ResumeOffer) -> None:
        assert self.listener is not None and self.announce is not None
        self._first_input = False
        with self.listener.prompt():
            await self.announce(OFFERS[offer.kind])
        self._offer = offer  # Consent is possible only after actual prompt drain.
        self.last_activity = time.monotonic()

    async def _resolve_turn_input(self) -> None:
        activation = self.activation
        if activation is None or self._resume is not None or not self._input_text:
            return
        text = self._input_text
        if goodbye(text, first_input=self._first_input):
            # Seal user input immediately. Let a brief spoken reply finish, even
            # when Gemini omits end_conversation; never wait for idle timeout.
            self.cancel_offer()
            if self._input_finished is None:
                self.record_other_request()
            self._goodbye_deadline = time.monotonic() + GOODBYE_REPLY_SECONDS
            return
        if self._first_input and bare_wake(text) and self.announce and self.listener:
            offer = self.host.resume_offer(activation)
            if offer is not None:
                # The local silence test was inconclusive (e.g. background sound).
                # Replace a competing model greeting, never a concrete request.
                self.hal.clear_playback()
                self._offer_turn = True
                self.model_audio_seen = False
                await self._ask_resume(offer)
                return
        self._first_input = False
        offer, self._offer = self._offer, None
        target = requested_source(text, offer)
        if target is None:
            return
        if target == "focus":
            outcome = (
                self.host.accept_offer(activation, offer)
                if offer is not None else self.host.resume_focus(activation)
            )
        else:
            outcome = self.host.resume_named(activation, target, offer)
        if outcome.status in (ResumeStatus.AMBIGUOUS, ResumeStatus.NOT_ELIGIBLE):
            choice = self.host.resume_offer(activation)
            if choice is not None and self.listener and self.announce:
                self.hal.clear_playback()
                self._offer_turn = True
                self.model_audio_seen = False
                await self._ask_resume(choice)
            return
        self._resume = outcome
        self.hal.clear_playback()
        self.model_audio_seen = False
        self.request_end()

    def _resume_result(self) -> ResumeOutcome:
        # A model call reports the host decision. It cannot grant consent, change
        # the source, replace a warned ticket, or turn a stale yes into a new start.
        return self._resume or ResumeOutcome(
            ResumeStatus.NOT_ELIGIBLE, reason="Vraag eerst of de gebruiker wil hervatten."
        )

    def _volume_phrase(self) -> bool:
        text = " ".join(self._input_text.casefold().split())
        return re.fullmatch(
            r"(?:jaapje[, ]+)?(?:"
            r"(?:zet |maak )?(?:de )?muziek (?:wat |iets )?(?:harder|zachter)"
            r"|zet (?:de )?muziek op (?:100|[0-9]{1,2}) ?(?:procent|%)"
            r")(?: alsjeblieft)?[.!]?",
            text,
        ) is not None

    def is_volume_only_request(self, context: CallContext) -> bool:
        """Conservative same-turn ASR guard, not offline command recognition."""
        activation = self.activation
        return (
            activation is not None and self.host.activation == activation
            and context.activation_id == activation.id and self._volume_exclusive
            and self._input_finished is True
            and self._input_origin == (context.run_id, context.session_id, context.turn_id)
            and self._volume_phrase()
        )


    def _completion_idle(self, activation_id: int, session: Any) -> bool:
        return (
            not self._shutdown and not self._end.is_set() and self._goodbye_deadline is None
            and self.activation is not None and self.activation.id == activation_id
            and self._live_session is session and session is not None
            and not self.model_turn_open and not self.conversation_active
            and self._foreground == 0 and self.hal.model_audio_drained()
            and (self.tool_queue is None or self.tool_queue.empty())
        )

    async def deliver_content_completion(
        self, event: dict[str, object], *, activation_id: int
    ) -> bool:
        """Admit one correlated current foreground result, never open Live or fake ASR.

        Parent owns provenance classification and bounded retention when False.
        This is host data on the wire, not a second function response/user turn.
        """
        session = self._live_session
        if self.send_lock.locked() or not self._completion_idle(activation_id, session):
            return False
        packet = json.dumps({"kind": "host_content_completion", "event": event}, ensure_ascii=False)
        if len(packet.encode("utf-8")) > 65_536:
            return False
        async with self.send_lock:
            if not self._completion_idle(activation_id, session):
                return False
            try:
                await session.send_client_content(
                    turns=types.Content(role="user", parts=[types.Part.from_text(text=packet)]),
                    turn_complete=True,
                )
            except Exception:
                self.live_failed = True
                self.request_end()
                return False
            self.conversation_active = True
            self.last_activity = time.monotonic()
            return True

    def resolve_render(self, status: str) -> None:
        if status == "completed":
            if self.hal.model_output_loss_count != self._render_loss_start:
                status = "interrupted"
            elif not self.model_audio_seen:
                status = "unknown"
        if self.render_pending:
            if status == "completed":
                self.transcript.rendered("completed")
            elif status == "interrupted":
                self.transcript.rendered("interrupted")
            else:
                self.transcript.rendered("unknown")
            self.render_pending = False

    def begin_model_turn(self) -> None:
        if not self.model_turn_open:
            self.resolve_render("completed" if self.hal.model_audio_drained() else "unknown")
            self._render_loss_start = self.hal.model_output_loss_count
            self.model_audio_seen = False
        self.conversation_active = True
        self.model_turn_open = True

    async def _conversation_clock(self) -> None:
        """Physical output and foreground tools, not TurnComplete, govern timeout."""
        while True:
            if self.listener is not None:
                self.listener.check()
            if self.render_pending and self.hal.model_audio_drained():
                self.resolve_render("completed")
                self.last_activity = time.monotonic()
            busy = (
                self.model_turn_open or self._foreground > 0
                or (self.tool_queue is not None and not self.tool_queue.empty())
                or not self.hal.model_audio_drained()
            )
            if busy:
                self.last_activity = time.monotonic()
            elif time.monotonic() - self.last_activity >= self.inactivity_seconds:
                self.request_end()
            if self._goodbye_deadline is not None and time.monotonic() >= self._goodbye_deadline:
                self.request_end()
            if self.host.snapshot().get("pending_start") is not None and self._foreground == 0:
                self.request_end()
            if (
                self._end.is_set() and self._foreground == 0
                and (self.tool_queue is None or self.tool_queue.empty())
            ):
                return
            if self.outage is not None and not self.outage.accepts_activation():
                raise ConnectionError("service suspended")
            await asyncio.sleep(0.02)

    def _live_config(self, instruction: str) -> types.LiveConnectConfig:
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            tools=[*declarations(), *host_declarations(), *self.extra_declarations],
            system_instruction=types.Content(parts=[types.Part.from_text(text=instruction)]),
            speech_config=types.SpeechConfig(
                language_code="nl-NL",
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=JAAPJE_VOICE),
                ),
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(
                language_codes=["nl-NL"], custom_vocabulary=["Jo Jaapje", "Jaapje"],
            ),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            realtime_input_config=types.RealtimeInputConfig(
                turn_coverage=types.TurnCoverage.TURN_INCLUDES_ONLY_ACTIVITY,
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=self.vad_config.start_sensitivity,
                    end_of_speech_sensitivity=self.vad_config.end_of_speech_sensitivity,
                    prefix_padding_ms=self.vad_config.prefix_padding_ms,
                    silence_duration_ms=self.vad_config.silence_duration_ms,
                ),
            ),
        )

    async def _connection(self, wake: Wake) -> None:
        client: Any = None
        session_cm: Any = None
        entered = False
        self._live_entered = False
        audio_failed = False
        setup_rejected = False
        listening = False
        tasks: list[asyncio.Task[None]] = []
        primary: BaseException | None = None
        cleanup = Cleanup()
        self.model_turn_open = False
        self.audio_failed = False
        self.model_audio_seen = False
        self.discard_model_audio = False
        self.conversation_active = False
        self.cancelled_tool_calls.clear()
        if self.gate is not None:
            self.gate.reset()
        try:
            # Acknowledge local detection, not cloud readiness. The capture
            # pump keeps the command through the cue and connection setup.
            cue_start = time.monotonic()
            try:
                await self.hal.play_opening_cue(timeout=CUE_TIMEOUT_SECONDS)
            except Exception:
                self.health.fault("opening_cue_failure")
                audio_failed = True
                raise
            listening = True
            logger.info(
                "[Jaapje] Wektoon: aanvraag %.0f ms, voltooid %.0f ms na detectie",
                1000 * (cue_start - wake.detected_at), 1000 * (time.monotonic() - wake.detected_at),
            )
            if wake.start is None:
                assert self.listener is not None
                if self.announce is None:
                    raise CommandUnavailableError("clarification prompt unavailable")
                logger.info("[Jaapje] Onduidelijk begin: vraag om herhaling zonder wekwoord")
                # Let the original utterance finish, without waiting forever
                # for silence in a noisy room. Nothing so far goes to Live.
                with contextlib.suppress(TimeoutError):
                    await self.listener.wait_initial_quiet(timeout=3.0)
                await self.announce(AnnouncementKind.CLARIFY)
                await self.listener.wait_for_reply()
                self.last_activity = time.monotonic()
            elif self.activation and self.announce and self.listener:
                offer = self.host.resume_offer(self.activation)
                if offer is not None:
                    try:
                        bare = await self.listener.bare_wake(wake)
                    except TimeoutError:
                        raise CommandUnavailableError("capture stalled after wake") from None
                    if bare:
                        await self._ask_resume(offer)
                        await self.listener.wait_for_reply(timeout=self.inactivity_seconds)
                        self.last_activity = time.monotonic()
            # Cold SDK schema and HTTP client construction can jointly stall
            # the event loop for the entire eight-frame capture bridge.
            instruction = await self.system_instruction()
            if self._offer is not None:
                instruction += (
                    "\nDe host heeft zojuist gevraagd: " + TEXT[OFFERS[self._offer.kind]]
                    + " Het eerste antwoord gaat over die vraag. De host verwerkt de toestemming."
                )
            config = await asyncio.to_thread(self._live_config, instruction)
            if self.listener is not None:
                self.listener.check()
            try:
                creating = asyncio.create_task(asyncio.to_thread(live_client, self.api_key))
                try:
                    client = await asyncio.shield(creating)
                except asyncio.CancelledError:
                    # Take ownership for cleanup even when stop races construction.
                    client = await creating
                    raise
                session_cm = client.aio.live.connect(model=self.model, config=config)
                async with asyncio.timeout(15.0):
                    session = await session_cm.__aenter__()
            except Exception:
                self.live_failed = True
                raise
            entered = self._live_entered = True
            if self.outage is not None:
                await self.outage.report_success()
            self.health.connection("connected")
            self.health.increment("sessions")
            self.transcript.start_session()
            if self.recordings is not None and self._recording_id is not None:
                identity = self.transcript.session_identity
                if identity is not None:
                    try:
                        self.recordings.bind_transcript(self._recording_id, *identity)
                    except Exception:
                        self.health.fault("conversation_recording_failure")
            if self.listener is not None:
                try:
                    await self.listener.wait_initial_quiet()
                except TimeoutError:
                    raise CommandUnavailableError("initial utterance exceeded 20 seconds") from None
            self._initial_command = True
            self._initial_command_through = (
                self.listener.retained_through if self.listener is not None else -1
            )
            self.health.connection("listening")
            self._live_session = session
            self.tool_queue = asyncio.Queue(maxsize=64)
            tasks = [
                asyncio.create_task(self._audio_sender(session), name="audio-sender"),
                asyncio.create_task(_receive_messages(session, self), name="gemini-receiver"),
                asyncio.create_task(self._tool_worker(session), name="tool-responses"),
                asyncio.create_task(self._conversation_clock(), name="conversation-clock"),
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if (tasks[3] not in done or self.live_failed) and not self._shutdown:
                self.live_failed = True
                raise ConnectionError("Live interaction ended unexpectedly")
        except NoReplyError:
            logger.info("[Jaapje] Geen antwoord op herhaalvraag; lokaal afgesloten")
        except BaseException as exc:
            primary = exc
            if not entered and isinstance(exc, (errors.APIError, ValueError)):
                setup_rejected = isinstance(exc, ValueError) or exc.code in {
                    400, 401, 403, 404, 1007, 1008,
                }
                logger.error(
                    "[Jaapje] Gemini setup mislukt voor model %s (%s); geen fallback",
                    self.model, type(exc).__name__,
                )
        finally:
            # Stop may race a sender that already ended after request_shutdown.
            # Never cancel an owner a second time once independent cleanup began.
            self._connection_cleanup = True
            self._live_session = None
            await cleanup.tasks(tasks)
            self.tool_queue = None
            if primary is None or isinstance(primary, asyncio.CancelledError):
                await cleanup.run("playback drain", blocking(self.hal.flush_audio, timeout=3.0))
                self.resolve_render(
                    "completed" if self.hal.model_audio_drained() else "unknown"
                )
            else:
                self.resolve_render("unknown")
            self.hal.clear_playback()
            if listening:
                await self._close_listening()
            self.transcript.end_session()
            if entered:
                await cleanup.run(
                    "session close",
                    session_cm.__aexit__(
                        type(primary) if primary else None, primary,
                        primary.__traceback__ if primary else None,
                    ),
                )
            if client is not None:
                await cleanup.run("async client close", client.aio.aclose())
                await cleanup.run("client close", blocking(client.close))
        if cleanup.errors:
            self.health.increment("cleanup_failures", len(cleanup.errors))
            self.request_shutdown()
            if isinstance(primary, asyncio.CancelledError):
                primary = None
        if setup_rejected or audio_failed or self.audio_failed:
            self.request_shutdown()
        cleanup.finish(primary)

    def say(self, text: str) -> None:
        if self.console is not None:
            self.console.write(text)

    def health_snapshot(self, *, final: bool = False) -> dict[str, object]:
        snapshot = self.health.snapshot(final=final)
        audio = self.hal.health_snapshot()
        transcript = self.transcript.snapshot()
        snapshot["audio"] = audio
        snapshot["transcript"] = transcript
        snapshot["activation"] = None if self.activation is None else self.activation.id
        snapshot["conversation"] = "active" if self.activation is not None else "local_listening"
        if self.outage is not None:
            snapshot["outage"] = self.outage.health_snapshot()
        degraded = audio["state"] == "degraded" or bool(transcript.get("failure_reason"))
        if self.recordings is not None:
            recordings = self.recordings.snapshot()
            snapshot["recordings"] = recordings
            degraded = degraded or bool(recordings.get("failure_reason")) or bool(
                audio.get("recording_observer_errors")
            )
        if self.memory is not None:
            memory = self.memory.snapshot()
            snapshot["memory"] = memory
            degraded = degraded or memory["state"] == "degraded"
        if self.console is not None:
            console = self.console.snapshot()
            snapshot["console"] = console
            degraded = degraded or bool(
                console["failed"] or console["dropped"] or console["close_timed_out"]
            )
        if degraded:
            snapshot["state"] = "degraded"
        return snapshot

    async def report_health(self, interval: float = 30.0) -> None:
        while not self._shutdown:
            logger.info("[Health] %s", json.dumps(self.health_snapshot(), sort_keys=True))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=interval)

    def _start_mic(self) -> None:
        if self.gate is not None:
            cfg = self.hal.config
            if (
                cfg.input_sample_rate != 16000
                or cfg.channels != 1
                or cfg.sample_width != 2
                or cfg.frames_per_buffer * 1000 != cfg.input_sample_rate * self.gate.frame_ms
            ):
                raise ValueError("barge-in gate requires 40 ms mono PCM16 capture at 16 kHz")
            self.gate.reset()
        self.model_turn_open = False
        self.discard_model_audio = False
        self.conversation_active = False
        self.cancelled_tool_calls.clear()
        self.hal.start_input_stream()
        logger.info("[Mic] Stream gestart")

    def _stop_mic(self) -> None:
        self.hal.stop_input_stream()
        logger.info("[Mic] Stream gestopt")

    async def _close_listening(self) -> None:
        """Play the falling cue before capture stops.

        A missing cue is a fault, not a resource-release failure: cleanup and
        reconnect proceed either way, and the cue wait is itself bounded.
        """
        try:
            await self.hal.play_closing_cue(timeout=CUE_TIMEOUT_SECONDS)
        except Exception as exc:
            self.health.fault("closing_cue_failure")
            self._closing_cue_failed = True
            logger.error("[Jaapje] Afsluittoon mislukt (%s)", type(exc).__name__)
        else:
            logger.info("[Jaapje] Afsluittoon afgespeeld; microfoon dicht")

    async def _audio_sender(self, session: Any) -> None:
        while not self._shutdown:
            try:
                captured = (
                    await self.listener.receive() if self.listener is not None
                    else await self.hal.receive_capture()
                )
            except (asyncio.CancelledError, CaptureBridgeClosed):
                return
            if self._goodbye_deadline is not None:
                continue  # Keep draining local capture, never upload post-goodbye speech.
            authorized_retention = (
                self.listener is not None
                and captured.chunk.sequence <= self._initial_command_through
            )
            if self.listener is not None:
                self._initial_command = authorized_retention
            self.health.capture(captured, authorized_retention=authorized_retention)
            if captured.cue_overlap and self.listener is None:
                continue  # Only LocalWakeListener attenuates the cue.
            threshold = self.gate.threshold_dbfs if self.gate is not None else -40.0
            if not captured.playback_active and pcm16_rms_dbfs(captured.chunk.data) >= threshold:
                self.last_activity = time.monotonic()
            was_open = self.gate.is_open if self.gate is not None else False
            # Initial authorized retention bypasses the playback gate, which
            # must not erase a command spoken during content/connection setup.
            chunks = (
                self.gate.process(captured.chunk.data, playback_active=captured.playback_active)
                if self.gate is not None and not self._initial_command and not captured.cue_overlap
                else [captured.chunk.data]
            )
            if self.gate is not None and self.gate.is_open and not was_open:
                self.discard_model_audio = self.model_turn_open
                self.resolve_render("interrupted")
                self.transcript.interrupt()
                self.transcript.rendered("interrupted")
                self.hal.clear_playback()
                self.last_activity = time.monotonic()
                logger.info(
                    "[Jaapje] Lokale onderbreking: %.0f ms spraakvenster, %d frames voorloop",
                    self.gate.confirmation_latency_ms, len(chunks),
                )
            for chunk in chunks:
                async with self.send_lock:
                    if self._goodbye_deadline is not None:
                        break
                    try:
                        await session.send_realtime_input(
                            audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000"),
                        )
                    except Exception:
                        self.live_failed = True
                        raise

    async def _tool_worker(self, session: Any) -> None:
        queue = self.tool_queue
        assert queue is not None
        while True:
            call = await queue.get()
            self._foreground += 1
            try:
                await _handle_tool_calls(session, call, self)
            finally:
                self._foreground -= 1
                self.last_activity = time.monotonic()


    def request_shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        self._stop.set()

    async def shutdown(self) -> None:
        self.request_shutdown()
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_audio(), name="audio-shutdown")
        await asyncio.shield(self._close_task)

    async def _close_audio(self) -> None:
        self.health.connection("stopping")
        cleanup = Cleanup()
        if self.outage is not None:
            await cleanup.run("outage supervision", self.outage.close())
        await cleanup.run("playback drain", blocking(self.hal.flush_audio, timeout=3.0))
        await cleanup.run("audio shutdown", blocking(self.hal.shutdown))
        if cleanup.errors:
            self.health.increment("cleanup_failures", len(cleanup.errors))
        self.health.connection("stopped")
        cleanup.finish()


# ── Free functions (no self, testable in isolation) ──────────────────────────


async def _receive_messages(session: Any, agent: JaapjeAgent) -> None:
    """Keep the re-entrant receiver as a free function for isolated testing."""
    await _receive_loop(session, agent)


async def _receive_loop(session: Any, agent: JaapjeAgent) -> None:
    try:
        while True:
            async for response in session.receive():
                if agent.is_shutdown:
                    return
                events = decode(response)
                interrupted = any(isinstance(event, Interrupted) for event in events)
                for event in events:
                    if isinstance(event, GoAway):
                        logger.warning("[Jaapje] GoAway: %s", event.time_left)
                        return
                    if isinstance(event, ModelAudio):
                        if agent.host_reply:
                            continue
                        agent.begin_model_turn()
                        if not agent.discard_model_audio:
                            try:
                                _play_inline(agent.hal, event.data, event.sample_rate)
                            except Exception:
                                agent.audio_failed = True
                                agent.health.fault("playback_failure")
                                raise
                            agent.model_audio_seen = True
                    elif isinstance(event, InputTranscriptDelta):
                        # Late ASR resets user inactivity, not a completed model turn.
                        agent.last_activity = time.monotonic()
                        agent.conversation_active = True
                        agent.resolve_render(
                            "completed" if agent.hal.model_audio_drained() else "unknown"
                        )
                        await agent.observe_user_input(event.text, event.finished)
                        if event.text:
                            agent.say(f"\n🎤 Jij: {event.text}")
                    elif isinstance(event, OutputTranscriptDelta):
                        if interrupted or agent.host_reply:
                            continue  # terminal generated tail must not reopen the interrupted turn
                        agent.begin_model_turn()
                        agent.transcript.output(event.text)
                        agent.say(f"🤖 Jaapje: {event.text}")
                    elif isinstance(event, TurnComplete):
                        if interrupted:
                            continue
                        await agent.finish_user_input(interrupted=False)
                        agent.model_turn_open = False
                        agent.conversation_active = False
                        agent.discard_model_audio = False
                        logger.debug("[Jaapje] Turn complete")
                        agent.hal.finish_turn()
                        agent.transcript.complete_turn()
                        agent.render_pending = True
                        if not agent.model_audio_seen:
                            agent.resolve_render("unknown")
                        elif agent.hal.model_audio_drained():
                            agent.resolve_render("completed")
                            agent.last_activity = time.monotonic()
                    elif isinstance(event, Interrupted):
                        await agent.finish_user_input(interrupted=True)
                        agent.conversation_active = False
                        agent.model_turn_open = False
                        agent.discard_model_audio = False
                        elapsed = agent.hal.seconds_since_playback_start()
                        if elapsed is None:
                            logger.info("[Jaapje] Onderbroken")
                        else:
                            logger.info("[Jaapje] Onderbroken (%.2fs in burst)", elapsed)
                        agent.resolve_render("interrupted")
                        agent.hal.clear_playback()
                        agent.transcript.interrupt()
                        agent.transcript.rendered("interrupted")
                    elif isinstance(event, ToolCancellation):
                        agent.cancelled_tool_calls.update(event.ids)
                        agent.cancel_offer()
                    else:
                        if not any(
                            fc.id not in agent.cancelled_tool_calls for fc in event.function_calls
                        ):
                            continue
                        if not agent.host_reply and any(
                            not resume_call(fc.name, fc.args) for fc in event.function_calls
                        ):
                            agent.cancel_offer()
                        agent.conversation_active = True
                        if agent.tool_queue is None:
                            await _handle_tool_calls(session, event, agent)
                        else:
                            agent.tool_queue.put_nowait(event)

            logger.debug("[Jaapje] Iterator ended, re-entering...")
            await asyncio.sleep(0.1)

    except asyncio.CancelledError:
        raise
    except Exception:
        if not agent.audio_failed:
            agent.live_failed = True
        raise
    finally:
        logger.info("[Jaapje] Receive loop exiting")


async def _handle_tool_calls(session: Any, tool_call: ToolCall, agent: JaapjeAgent) -> None:
    function_responses: list[types.FunctionResponse] = []
    origin = agent.transcript.tool_call_origin()
    current_calls = [
        call for call in tool_call.function_calls if call.id not in agent.cancelled_tool_calls
    ]
    if len(current_calls) != 1 or any(call.name != "music_volume" for call in current_calls):
        agent.record_other_request()
    for fc in tool_call.function_calls:
        if fc.id in agent.cancelled_tool_calls:
            continue
        agent.conversation_active = True
        func_name: str = fc.name
        args: dict[str, Any] = dict(fc.args)
        # Provenance comes from the ledger and the SDK envelope, never from args.
        context = CallContext(
            input_at=origin.input_at,
            run_id=origin.run_id,
            session_id=origin.session_id,
            turn_id=origin.turn_id,
            call_id=fc.id,
            actor="agent",
            activation_id=None if agent.activation is None else agent.activation.id,
        )
        if func_name != "music_volume" or not agent.is_volume_only_request(context):
            agent.record_other_request()

        agent.tool_call_count += 1
        logger.info("[Jaapje] Functie-aanroep: %s", func_name)
        agent.transcript.tool_call(origin, fc.id, func_name, args)

        outcome: ToolOutcome
        handler = agent.registry.get(func_name)
        if handler is None:
            logger.warning("[Jaapje] Onbekende functie: %s", func_name)
            result = f"Onbekende functie: {func_name}"
            outcome = "unknown_tool"
        else:
            try:
                loop = asyncio.get_running_loop()
                if refusal := agent.tool_refusal(func_name, args):
                    result = refusal
                elif inspect.iscoroutinefunction(handler):
                    result = await handler(args, context)
                else:
                    result = await loop.run_in_executor(None, handler, args, context)
                outcome = "ok"
            except asyncio.CancelledError:
                # Session teardown: an executor handler may still finish.
                agent.transcript.tool_result(origin, fc.id, func_name, None, "cancelled")
                raise
            except Exception:
                agent.record_other_request()
                result = {"status": "error", "message": "De opdracht kon niet worden uitgevoerd."}
                logger.error("[Jaapje] Functie mislukt: %s", func_name)
                outcome = "error"
        agent.transcript.tool_result(origin, fc.id, func_name, result, outcome)
        if isinstance(result, dict) and result.get("status") in {"accepted", "deferred"}:
            agent.conversation_active = False
        if isinstance(result, dict) and result.get("close_conversation") is True:
            agent.request_end()

        if fc.id in agent.cancelled_tool_calls:
            continue
        logger.info("[Jaapje] Functie voltooid: %s", func_name)

        agent.say(f"\n🔧 {func_name} → lokale opdracht verwerkt")
        function_responses.append(
            types.FunctionResponse(name=func_name, id=fc.id, response={"result": result})
        )

    if not function_responses:
        return
    async with agent.send_lock:
        # Cancellation can arrive during another handler or while awaiting the
        # wire lock. Do not answer calls the server has already abandoned.
        function_responses = [
            response
            for response in function_responses
            if response.id not in agent.cancelled_tool_calls
        ]
        if function_responses:
            try:
                await session.send_tool_response(function_responses=function_responses)
            except Exception:
                agent.live_failed = True
                raise


def _play_inline(hal: AudioHAL, data: str | bytes, sample_rate: int) -> None:
    if isinstance(data, bytes):
        pcm = data
    else:
        missing_padding = len(data) % 4
        if missing_padding:
            data += "=" * (4 - missing_padding)
        pcm = base64.b64decode(data)
    hal.enqueue_audio(pcm, sample_rate)
