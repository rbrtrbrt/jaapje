"""Gemini Live session management with audio I/O and tool handling."""

import asyncio
import base64
import contextlib
import inspect
import logging
import traceback
from typing import Any

from google import genai
from google.genai import types

from .audio import AudioHAL, apply_gain
from .audio import downsample_24k_to_16k as downsample
from .tools import ToolRegistry, declarations

logger = logging.getLogger(__name__)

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
        vad_start_sensitivity: types.StartSensitivity = types.StartSensitivity.START_SENSITIVITY_LOW,
        vad_prefix_padding_ms: int = 400,
    ) -> None:
        self.hal = hal
        self.registry = registry
        self.api_key = api_key
        self.personality_prompt = personality_prompt
        self.model = model
        # Gemini's own server-side VAD, not the XVF3800's DSP — C1's 2026-08-05
        # measurement found hardware AEC alone insufficient because brief
        # residual-echo blips still clear Gemini's default VAD threshold and
        # get committed as "user started speaking". LOW sensitivity + a
        # padding window requires speech-like audio to persist longer before
        # that commitment happens, which real words do and echo blips don't.
        self.vad_start_sensitivity = vad_start_sensitivity
        self.vad_prefix_padding_ms = vad_prefix_padding_ms
        self._loop: asyncio.AbstractEventLoop | None = None
        self._audio_queue: asyncio.Queue[bytes] = asyncio.Queue()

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
        self._loop = asyncio.get_running_loop()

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
                    start_of_speech_sensitivity=self.vad_start_sensitivity,
                    prefix_padding_ms=self.vad_prefix_padding_ms,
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
        loop = self._loop
        queue = self._audio_queue

        def on_chunk(pcm: bytes) -> None:
            if loop:
                asyncio.run_coroutine_threadsafe(queue.put(pcm), loop)

        self.hal.start_input_stream(on_chunk)
        logger.info("[Mic] Stream gestart")

    def _stop_mic(self) -> None:
        self.hal.stop_input_stream()
        logger.info("[Mic] Stream gestopt")

    async def _audio_sender(self, session: Any) -> None:
        while True:
            try:
                pcm = await self._audio_queue.get()
            except asyncio.CancelledError:
                break
            if self._shutdown:
                break
            try:
                await session.send_realtime_input(
                    audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"),
                )
            except Exception as e:
                logger.error("[Audio Sender] Fout: %s", e)
                break
            self._debug_chunk_counter += 1
            if self._debug_chunk_counter % 13 == 0:
                logger.debug("[Mic] %d chunks verzonden", self._debug_chunk_counter)

    def shutdown(self) -> None:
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
                if response.go_away:
                    logger.warning("[Jaapje] GoAway: %s", response.go_away)
                    return
                if response.session_resumption_update:
                    logger.debug(
                        "[Jaapje] Resumption update: %s", response.session_resumption_update
                    )

                sc = response.server_content
                tc = response.tool_call

                if sc:
                    if sc.model_turn:
                        agent.hal.set_model_speaking(True)
                        for part in sc.model_turn.parts:
                            if part.inline_data and part.inline_data.data:
                                _play_inline(agent.hal, part.inline_data.data)
                    if sc.input_transcription and sc.input_transcription.text:
                        user_text = sc.input_transcription.text
                        print(f"\n🎤 Jij: {user_text}")
                        logger.info("[Jaapje] Gebruiker zei: %s", user_text)
                    if sc.output_transcription and sc.output_transcription.text:
                        model_text = sc.output_transcription.text
                        print(f"🤖 Jaapje: {model_text}")
                    if sc.turn_complete:
                        logger.debug("[Jaapje] Turn complete")
                        # §8 E4 — covers speaker decay under turn-gating; redundant
                        # latency once AEC handles it, so the policy controls it.
                        guard = agent.hal.barge_in_policy.turn_complete_guard_seconds()
                        if guard > 0:
                            await asyncio.sleep(guard)
                        agent.hal.set_model_speaking(False)
                    if sc.interrupted:
                        logger.info("[Jaapje] Onderbroken")
                        agent.hal.set_model_speaking(False)
                        agent.hal.clear_playback()

                if tc:
                    await _handle_tool_calls(session, tc, agent)

            logger.debug("[Jaapje] Iterator ended, re-entering...")
            await asyncio.sleep(0.1)

    except asyncio.CancelledError:
        logger.debug("[Jaapje] Receive cancelled")
    except Exception as e:
        logger.error("[Jaapje] Receive fout: %s\n%s", e, traceback.format_exc())
    finally:
        agent.hal.set_model_speaking(False)
        logger.info("[Jaapje] Receive loop exiting")


async def _handle_tool_calls(session: Any, tool_call: Any, agent: JaapjeAgent) -> None:
    function_responses = []
    for fc in tool_call.function_calls:
        func_name: str = fc.name
        args: dict[str, Any] = dict(fc.args or {})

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


def _play_inline(hal: AudioHAL, data: str | bytes) -> None:
    if isinstance(data, bytes):
        pcm = data
    else:
        missing_padding = len(data) % 4
        if missing_padding:
            data += "=" * (4 - missing_padding)
        pcm = base64.b64decode(data)
    pcm = downsample(pcm)
    pcm = apply_gain(pcm, hal.config.output_gain)
    hal.enqueue_audio(pcm)
