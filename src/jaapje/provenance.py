"""Trusted provenance shared by tool dispatch and memory writers."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal


@dataclass(frozen=True, kw_only=True)
class CallContext:
    """Trusted provenance for one tool call, supplied by Python, never by Gemini.

    Handlers receive it as a separate parameter from the model's arguments, so
    arguments reusing these names cannot override it. ``input_at`` is the
    originating input's UTC time (see ``transcript.TurnOrigin``), frozen before
    the handler runs; ``call_id`` is Gemini's function-call ID. Memory writers
    derive absolute dates from ``input_at``, never from handler execution time.
    """

    input_at: datetime
    run_id: str
    session_id: str
    turn_id: str
    call_id: str | None
    actor: Literal["user", "agent"]
    activation_id: int | None = None
