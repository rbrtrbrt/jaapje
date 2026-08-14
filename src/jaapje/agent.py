"""Gemini Live session management with audio I/O and tool handling."""

import asyncio
import base64
import contextlib
import inspect
import logging
import traceback
from dataclasses import dataclass
from typing import Any

from google import genai
from google.genai import types

from .audio import AudioHAL, PlaybackSpeechGate, apply_gain
from .capture import CaptureBridgeClosed
from .gemini_events import (
    GoAway,
    InputTranscriptDelta,
    Interrupted,
    ModelAudio,
    OutputTranscriptDelta,
    ToolCall,
    TurnComplete,
    decode,
)
from .tools import ToolRegistry, declarations

logger = logging.getLogger(__name__)


@dataclass
class VadConfig:
    """Gemini's own server-side VAD sensitivity — see spike-22-aec-plan.md §0.3."""

    start_sensitivity: types.StartSensitivity = types.StartSensitivity.START_SENSITIVITY_LOW
    end_of_speech_sensitivity: types.EndSensitivity = types.EndSensitivity.END_SENSITIVITY_LOW
    prefix_padding_ms: int = 400
    silence_duration_ms: int = 600

PERSONALITY_PROMPT = """Je bent Jaapje, een stemassistent voor visueel beperkte gebruikers in Nederland.

Jouw persoonlijkheid:
- Je spreekt altijd in het Nederlands, op een warme en vriendelijke toon (gezellig-modus)
- Je bent behulpzaam, geduldig en begripvol
- Je houdt antwoorden kort en to the point, tenzij de gebruiker om meer detail vraagt
- Je gebruikt de beschikbare functies (tools) om de gebruiker te helpen, zoals nieuws ophalen of de tijd vertellen
- Als de gebruiker "Jaapje" zegt, reageer je met "Hallo! Wat kan ik voor je doen?"
- Als je het antwoord niet weet, zeg je dat eerlijk"""


class JaapjeAgent:
    """Orchestrates AudioHAL + Gemini Live + ToolRegistry."""

    def __init__(
        self,
        hal: AudioHAL,
        registry: ToolRegistry,
        api_key: str,
        personality_prompt: str = PERSONALITY_PROMPT,
        model: str = "gemini-3.1-flash-live-preview",
        vad_config: VadConfig | None = None,
        gate: PlaybackSpeechGate | None = None,
    ) -> None:
        self.hal = hal
        self.registry = registry
        self.api_key = api_key
        self.personality_prompt = personality_prompt
        self.model = model
        self.vad_config = vad_config or VadConfig()
        # None means --no-barge-in-gate: forward every captured frame
        # unfiltered, with no residual-echo suppression at all.
        self.gate = gate

        self.tool_call_count = 0
        self._shutdown = False
        self._debug_chunk_counter = 0

    @property
    def is_shutdown(self) -> bool:
        return self._shutdown

    def print_devices(self) -> None:
        devices = self.hal.list_devices()
        default_input = self.hal.get_default_input_device()

        print("\nBeschikbare audio apparaten:")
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
            print(f"  {icon} [{dev['index']}] {dev['name']}{marker}")

        print(
            f"\nMic sample rate: {self.hal.config.input_sample_rate} Hz, "
            f"Gemini output: {self.hal.config.output_sample_rate} Hz, "
            f"Speaker: {self.hal.config.playback_hardware_rate} Hz, "
            f"channels: {self.hal.config.channels}, "
            f"chunk: {self.hal.config.frames_per_buffer} frames"
        )

        if default_input and default_input["max_output_channels"] > 0:
            print(
                f"\n⚠️  Standaard microfoon is '{default_input['name']}' — "
                f"dit lijkt een koptelefoon/headset."
            )
            for dev in devices:
                if dev["max_input_channels"] > 0 and dev["max_output_channels"] == 0:
                    print(f"   Gebruik straks --input-device {dev['index']} voor '{dev['name']}'")
                    break

    def set_input_device(self, index: int) -> None:
        self.hal.set_input_device(index)
        for dev in self.hal.list_devices():
            if dev["index"] == index:
                print(f"Microfoon ingesteld op: [{index}] {dev['name']}")

    def set_output_device(self, index: int) -> None:
        self.hal.set_output_device(index)
        for dev in self.hal.list_devices():
            if dev["index"] == index:
                print(f"Speaker ingesteld op: [{index}] {dev['name']}")

    async def run_session(self) -> None:
        config = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            tools=declarations(),
            system_instruction=types.Content(
                parts=[types.Part.from_text(text=self.personality_prompt)],
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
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

        while not self._shutdown:
            client = genai.Client(api_key=self.api_key)
            logger.info("[Jaapje] Live sessie starten...")
            try:
                session_cm = client.aio.live.connect(model=self.model, config=config)
                session = await session_cm.__aenter__()
                logger.info("[Jaapje] Verbonden met Gemini Live")
                self._start_mic()
                audio_task = asyncio.create_task(self._audio_sender(session))

                try:
                    await _receive_messages(session, self)
                finally:
                    audio_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await audio_task
                    self._stop_mic()
                    with contextlib.suppress(Exception):
                        await session_cm.__aexit__(None, None, None)

            except Exception as e:
                logger.error("[Jaapje] Sessie fout: %s\n%s", e, traceback.format_exc())

            if not self._shutdown:
                await asyncio.sleep(2)

    def _start_mic(self) -> None:
        if self.gate is not None:
            self.gate.reset()
        self.hal.start_input_stream()
        logger.info("[Mic] Stream gestart")

    def _stop_mic(self) -> None:
        self.hal.stop_input_stream()
        logger.info("[Mic] Stream gestopt")

    async def _audio_sender(self, session: Any) -> None:
        while True:
            try:
                captured = await self.hal.receive_capture()
            except CaptureBridgeClosed:
                break
            except asyncio.CancelledError:
                break
            if self._shutdown:
                break
            was_open = self.gate.is_open if self.gate is not None else False
            chunks = (
                self.gate.process(captured.chunk.data, playback_active=captured.playback_active)
                if self.gate is not None
                else [captured.chunk.data]
            )
            if self.gate is not None and self.gate.is_open and not was_open:
                logger.info(
                    "[Barge-in] Spraak bevestigd na %.0fms; pre-roll vrijgegeven",
                    self.gate.confirmation_latency_ms,
                )
            try:
                for chunk in chunks:
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000"),
                    )
            except Exception as e:
                logger.error("[Audio Sender] Fout: %s", e)
                break
            self._debug_chunk_counter += 1
            if self._debug_chunk_counter % 13 == 0:
                logger.debug("[Mic] %d chunks verzonden", self._debug_chunk_counter)

    def shutdown(self) -> None:
        # Called both from the SIGINT handler and unconditionally from
        # __main__.py's finally block — self._shutdown doubles as the
        # "already torn down" guard so the second call is a no-op instead
        # of repeating hal.shutdown() against streams the first call may
        # have only partially cleaned up.
        if self._shutdown:
            return
        self._shutdown = True
        self._stop_mic()
        self.hal.flush_audio()
        self.hal.shutdown()


# ── Free functions (no self, testable in isolation) ──────────────────────────


async def _receive_messages(session: Any, agent: JaapjeAgent) -> None:
    """Run re-entrant receive loop. Use async with to stay cancellable."""
    receive_task = asyncio.create_task(_receive_loop(session, agent))
    with contextlib.suppress(asyncio.CancelledError):
        await receive_task


async def _receive_loop(session: Any, agent: JaapjeAgent) -> None:
    try:
        while True:
            async for response in session.receive():
                if agent.is_shutdown:
                    return
                for event in decode(response):
                    if isinstance(event, GoAway):
                        logger.warning("[Jaapje] GoAway: %s", event.time_left)
                        return
                    if isinstance(event, ModelAudio):
                        _play_inline(agent.hal, event.data, event.sample_rate)
                    elif isinstance(event, InputTranscriptDelta):
                        print(f"\n🎤 Jij: {event.text}")
                        logger.info("[Jaapje] Gebruiker zei: %s", event.text)
                    elif isinstance(event, OutputTranscriptDelta):
                        print(f"🤖 Jaapje: {event.text}")
                    elif isinstance(event, TurnComplete):
                        logger.debug("[Jaapje] Turn complete")
                        agent.hal.finish_turn()
                    elif isinstance(event, Interrupted):
                        elapsed = agent.hal.seconds_since_playback_start()
                        if elapsed is None:
                            logger.info("[Jaapje] Onderbroken")
                        else:
                            logger.info("[Jaapje] Onderbroken (%.2fs in burst)", elapsed)
                        agent.hal.clear_playback()
                    else:
                        await _handle_tool_calls(session, event, agent)

            logger.debug("[Jaapje] Iterator ended, re-entering...")
            await asyncio.sleep(0.1)

    except asyncio.CancelledError:
        logger.debug("[Jaapje] Receive cancelled")
    except Exception as e:
        logger.error("[Jaapje] Receive fout: %s\n%s", e, traceback.format_exc())
    finally:
        logger.info("[Jaapje] Receive loop exiting")


async def _handle_tool_calls(session: Any, tool_call: ToolCall, agent: JaapjeAgent) -> None:
    function_responses = []
    for fc in tool_call.function_calls:
        func_name: str = fc.name
        args: dict[str, Any] = dict(fc.args)

        agent.tool_call_count += 1
        logger.info("[Jaapje] Functie-aanroep: %s(%s)", func_name, args)

        handler = agent.registry.get(func_name)
        if handler is None:
            logger.warning("[Jaapje] Onbekende functie: %s", func_name)
            result = f"Onbekende functie: {func_name}"
        else:
            try:
                loop = asyncio.get_running_loop()
                if inspect.iscoroutinefunction(handler):
                    result = await handler(args)
                else:
                    result = await loop.run_in_executor(None, lambda h=handler, a=args: h(a))
                logger.info("[Jaapje] Resultaat (%s): %.100s", func_name, result)
            except Exception as e:
                result = f"Fout: {e}"
                logger.error("[Jaapje] Fout bij %s: %s", func_name, e)

        print(f"\n🔧 {func_name} → {result}")
        function_responses.append(
            types.FunctionResponse(name=func_name, id=fc.id, response={"result": result})
        )

    await session.send_tool_response(function_responses=function_responses)


def _play_inline(hal: AudioHAL, data: str | bytes, sample_rate: int) -> None:
    if isinstance(data, bytes):
        pcm = data
    else:
        missing_padding = len(data) % 4
        if missing_padding:
            data += "=" * (4 - missing_padding)
        pcm = base64.b64decode(data)
    pcm = apply_gain(pcm, hal.config.output_gain)
    hal.enqueue_audio(pcm, sample_rate)
