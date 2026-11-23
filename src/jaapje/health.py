"""Privacy-safe runtime health snapshots with lifetime event accounting."""

import re
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

from .capture import CapturedAudio

if TYPE_CHECKING:
    from .memory import AnalysisStatus

HEALTH_REPORT_INTERVAL_SECONDS = 60.0
FAULT_RECOVERY_SECONDS = 60.0
MAX_CAPTURE_AGE_MS = 120.0
CONNECTION_STATES = frozenset(
    {"startup", "local_listening", "connecting", "connected", "listening", "stopping", "stopped"}
)
type AdminPanelState = Literal["not_started", "disabled", "serving", "failed", "stopped"]
_IDENTIFIER = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*\Z")


def _category(name: str) -> str:
    """Accept categories, never exception strings or arbitrary diagnostic text."""
    if len(name) <= 64 and _IDENTIFIER.fullmatch(name):
        return name
    return "runtime_failure"


class RuntimeHealth:
    """Keep counters across sessions; recent faults recover independently of totals."""

    def __init__(self, *, clock_ns: Callable[[], int] = time.monotonic_ns) -> None:
        self._clock_ns = clock_ns
        self._started_at_ns = clock_ns()
        self._lock = threading.Lock()
        self._connection = "startup"
        self._counters: dict[str, int] = {}
        self._faults: dict[str, int] = {}
        self._capture_delivery_age_ms: float | None = None
        self._capture_max_age_ms = 0.0
        self._aec_state = "not_started"
        self._aec_emitted_seconds: float | None = None
        self._admin_state: AdminPanelState = "not_started"
        self._admin_reason: str | None = None
        self._analysis: dict[str, object] = {"state": "not_started", "alert": False}

    def connection(self, state: str) -> None:
        if state not in CONNECTION_STATES:
            raise ValueError("unsupported connection state")
        with self._lock:
            self._connection = state

    def increment(self, name: str, amount: int = 1) -> None:
        if amount < 0:
            raise ValueError("health counter increments must be nonnegative")
        name = _category(name)
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + amount

    def fault(self, name: str) -> None:
        name = _category(name)
        now = self._clock_ns()
        with self._lock:
            self._faults[name] = now
            self._counters["faults"] = self._counters.get("faults", 0) + 1

    def capture(self, captured: CapturedAudio, *, authorized_retention: bool = False) -> None:
        """Measure all delivery ages; only trusted initial retention permits old input."""
        age_ms = max(0.0, (self._clock_ns() - captured.chunk.captured_at_ns) / 1_000_000)
        with self._lock:
            self._capture_delivery_age_ms = age_ms
            self._capture_max_age_ms = max(self._capture_max_age_ms, age_ms)
            self._counters["capture_delivered"] = self._counters.get("capture_delivered", 0) + 1
            self._counters["capture_delivery_gaps"] = (
                self._counters.get("capture_delivery_gaps", 0) + captured.chunk.dropped_before
            )
            if authorized_retention:
                self._counters["capture_retained"] = self._counters.get("capture_retained", 0) + 1
        if age_ms > MAX_CAPTURE_AGE_MS and not authorized_retention:
            self.fault("stale_capture")

    def aec_convergence(
        self,
        state: Literal["monitoring", "converged", "failed"],
        *,
        emitted_seconds: float,
    ) -> None:
        with self._lock:
            self._aec_state = state
            self._aec_emitted_seconds = emitted_seconds

    def admin_panel(self, state: AdminPanelState, *, reason: str | None = None) -> None:
        """Admin panel lifecycle (#54); a failed panel degrades health without
        affecting voice. ``reason`` is a category, never exception text."""
        with self._lock:
            self._admin_state = state
            self._admin_reason = None if reason is None else _category(reason)

    def habit_analysis(self, status: AnalysisStatus, *, state: str) -> None:
        if state not in {"idle", "running", "disabled", "stopped", "unavailable"}:
            raise ValueError("unsupported analysis state")
        with self._lock:
            self._analysis = {**status.snapshot(), "state": state}

    def snapshot(self, final: bool = False) -> dict[str, object]:
        now = self._clock_ns()
        cutoff = now - int(FAULT_RECOVERY_SECONDS * 1_000_000_000)
        with self._lock:
            self._faults = {name: at for name, at in self._faults.items() if at > cutoff}
            return {
                "connection": self._connection,
                "state": (
                    "degraded"
                    if self._faults
                    or self._aec_state == "failed"
                    or self._admin_state == "failed"
                    or self._analysis.get("alert")
                    or self._analysis.get("state") == "unavailable"
                    else "healthy"
                ),
                "final": final,
                "uptime_seconds": max(0.0, (now - self._started_at_ns) / 1_000_000_000),
                "counters": dict(self._counters),
                "faults": sorted(self._faults),
                "capture_delivery_age_ms": self._capture_delivery_age_ms,
                "capture_max_age_ms": self._capture_max_age_ms,
                "aec_convergence": {
                    "state": self._aec_state,
                    "emitted_seconds": self._aec_emitted_seconds,
                },
                "admin_panel": {"state": self._admin_state, "reason": self._admin_reason},
                "habit_analysis": dict(self._analysis),
            }
