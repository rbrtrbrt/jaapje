"""Running-instance identity and the confirmed safe restart (#91).

``ServiceInfo`` is captured once at startup: a random per-process instance id,
the pid, the start time and the code version (``git describe``). The Service
page shows it, and after a restart the page compares the instance id that
answers now with the one the administrator confirmed against, so a completed
restart is proven by a *different* running instance, never by a dropped
connection.

``RestartControl`` admits at most one restart per process. A restart form
carries a one-time token issued by the latest Service page load and the
instance id it was rendered for; a reused, superseded, foreign-instance or
unconfirmed submission is refused, and after one acceptance every later one
is refused. Accepting only *requests* the restart: the injected
``request_restart`` (wired by ``__main__``) asks the runtime for its normal
orderly shutdown and to exit with ``RESTART_EXIT_STATUS`` so that systemd
starts it again. Accepted is not completed.
"""

import os
import secrets
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

RESTART_EXIT_STATUS = 75
"""``EX_TEMPFAIL``: non-zero, so ``Restart=on-failure`` restarts the unit."""
_GIT_TIMEOUT_SECONDS = 2.0
_VERSION_CHARS = 80


@dataclass(frozen=True)
class ServiceInfo:
    instance_id: str
    """Random hex, new for every process; the restart verification identity."""
    pid: int
    started_at: datetime
    """Aware UTC."""
    version: str | None
    """``git describe --always --dirty --tags`` at startup; None if unknown."""
    supervised: bool
    """Started by systemd (``INVOCATION_ID`` set): only then does an exit restart."""


def capture_service_info(
    repository: Path,
    *,
    environ: Mapping[str, str] = os.environ,
    now: datetime | None = None,
) -> ServiceInfo:
    """Call once at startup (blocking, at most ``_GIT_TIMEOUT_SECONDS``)."""
    return ServiceInfo(
        instance_id=secrets.token_hex(8),
        pid=os.getpid(),
        started_at=now or datetime.now(UTC),
        version=_describe(repository),
        supervised=bool(environ.get("INVOCATION_ID")),
    )


def _describe(repository: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), "describe", "--always", "--dirty", "--tags"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    version = result.stdout.strip()
    if result.returncode != 0 or not version or not version.isprintable():
        return None
    return version[:_VERSION_CHARS]


type RestartState = Literal["idle", "accepted", "failed", "uncertain"]
type RestartAdmission = Literal[
    "admitted", "unconfirmed", "stale", "other_instance", "already_requested", "unsupervised"
]


class RestartControl:
    """Single-flight, one-time-token admission of one restart for this process."""

    def __init__(self, info: ServiceInfo) -> None:
        self.info = info
        self._lock = threading.Lock()
        self._token: str | None = None
        self._state: RestartState = "idle"
        self._accepted_at: datetime | None = None

    @property
    def state(self) -> RestartState:
        with self._lock:
            return self._state

    @property
    def accepted_at(self) -> datetime | None:
        with self._lock:
            return self._accepted_at

    def form_token(self) -> str | None:
        """A fresh token for a newly rendered form; supersedes any earlier one.

        None once a restart was requested (no further form is offered).
        """
        with self._lock:
            if self._state != "idle":
                return None
            self._token = secrets.token_urlsafe(18)
            return self._token

    def admit(self, *, token: str, instance: str, confirmed: bool) -> RestartAdmission:
        """Consume ``token``; ``admitted`` moves the state to ``accepted``."""
        with self._lock:
            current, self._token = self._token, None
            if self._state != "idle":
                return "already_requested"
            if instance != self.info.instance_id:
                return "other_instance"
            if current is None or not secrets.compare_digest(current, token):
                return "stale"
            if not confirmed:
                return "unconfirmed"
            if not self.info.supervised:
                return "unsupervised"
            self._state = "accepted"
            self._accepted_at = datetime.now(UTC)
            return "admitted"

    def settle(self, state: Literal["failed", "uncertain"]) -> None:
        """The request call raised (``failed``) or did not answer (``uncertain``)."""
        with self._lock:
            if self._state == "accepted":
                self._state = state
