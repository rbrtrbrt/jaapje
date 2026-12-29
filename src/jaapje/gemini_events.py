"""Typed Gemini Live event decoding.

Adapted (not copied) from aec-jaapje's ``GeminiEventDecoder`` pattern
(``aec_poc/gemini.py``) and trimmed to what jaapje needs: model audio,
transcripts, turn-complete, interrupted, tool-calls/cancellations, go-away. Field shapes
were re-verified against the installed google-genai 2.17.0 SDK (see
docs/spike-22-aec-transplant-plan.md's SDK compat research) rather than
copied blind. Unlike the source, this drops unknown-field diagnostics and
session-resumption/usage/error events. Runtime health and transcript reporting
are implemented at Jaapje's audio/session seams, without logging raw SDK payloads.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_MODEL_AUDIO_RATE = 24_000

_RATE_PATTERN = re.compile(r"(?:^|;)\s*rate=(\d+)")


@dataclass(frozen=True)
class ModelAudio:
    data: bytes
    sample_rate: int


@dataclass(frozen=True)
class InputTranscriptDelta:
    text: str
    finished: bool | None


@dataclass(frozen=True)
class OutputTranscriptDelta:
    text: str
    finished: bool | None


@dataclass(frozen=True)
class TurnComplete:
    reason: str | None


@dataclass(frozen=True)
class Interrupted:
    pass


@dataclass(frozen=True)
class GoAway:
    time_left: str | None


@dataclass(frozen=True)
class FunctionCallRequest:
    name: str
    args: Mapping[str, Any]
    id: str | None


@dataclass(frozen=True)
class ToolCall:
    function_calls: tuple[FunctionCallRequest, ...]


@dataclass(frozen=True)
class ToolCancellation:
    ids: tuple[str, ...]


GeminiEvent = (
    ModelAudio
    | InputTranscriptDelta
    | OutputTranscriptDelta
    | TurnComplete
    | Interrupted
    | GoAway
    | ToolCall
    | ToolCancellation
)


def audio_rate(mime_type: str | None) -> int:
    if not mime_type:
        return DEFAULT_MODEL_AUDIO_RATE
    match = _RATE_PATTERN.search(mime_type)
    if match:
        rate = int(match.group(1))
        if 1 <= rate <= 384_000:
            return rate
    return DEFAULT_MODEL_AUDIO_RATE


def decode(response: Any) -> tuple[GeminiEvent, ...]:
    """Decode one Gemini Live response into zero or more typed events.

    Processing order matches aec-jaapje's decoder: lifecycle (go-away) first,
    then interruption, transcripts, audio, and turn-completion. Model audio
    arriving in the same response as ``interrupted`` is dropped rather than
    played, mirroring aec-jaapje's ambiguous-audio handling — audio the
    server is simultaneously telling us to discard should never reach the
    speaker.
    """
    events: list[GeminiEvent] = []

    if response.go_away:
        events.append(GoAway(time_left=response.go_away.time_left))

    cancellation = getattr(response, "tool_call_cancellation", None)
    if cancellation is not None:
        events.append(ToolCancellation(ids=tuple(cancellation.ids or ())))

    content = response.server_content
    if content is not None:
        interrupted = bool(content.interrupted)
        if interrupted:
            events.append(Interrupted())

        input_transcription = content.input_transcription
        if input_transcription and (input_transcription.text or input_transcription.finished):
            events.append(
                InputTranscriptDelta(
                    text=input_transcription.text or "",
                    finished=input_transcription.finished,
                )
            )
        output_transcription = content.output_transcription
        if output_transcription and output_transcription.text:
            events.append(
                OutputTranscriptDelta(
                    text=output_transcription.text,
                    finished=output_transcription.finished,
                )
            )

        if content.model_turn and not interrupted:
            for part in content.model_turn.parts:
                inline = part.inline_data
                if inline and inline.data:
                    events.append(
                        ModelAudio(
                            data=inline.data,
                            sample_rate=audio_rate(inline.mime_type),
                        )
                    )

        if content.turn_complete:
            events.append(TurnComplete(reason=content.turn_complete_reason))

    if response.tool_call:
        events.append(
            ToolCall(
                function_calls=tuple(
                    FunctionCallRequest(name=fc.name, args=dict(fc.args or {}), id=fc.id)
                    for fc in response.tool_call.function_calls
                )
            )
        )

    return tuple(events)
