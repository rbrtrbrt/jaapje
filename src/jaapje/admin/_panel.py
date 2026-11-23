"""The panel's HTTP server: stdlib ``http.server``, one thread per connection,
one page routed at a time, with bounded independent audio streaming.

Each connection gets its own daemon thread (``ThreadingHTTPServer``), so a
browser's idle pre-opened connection or a slow client never delays another
request; at most ``MAX_CONNECTIONS`` are held. Admitted requests are then
routed one at a time under a single lock; finalized WAV transfers instead use
bounded chunks outside that lock and remain subject to the same connection cap.
Page/storage work never runs on the event loop that feeds Gemini, nor on
the PortAudio callback thread. Runtime state is read on the event loop
(``run_coroutine_threadsafe``) and memory and the mission file only through
``MemoryWorker``, so the panel occupies at most one storage-queue slot. Manual
analysis runs are admitted by ``HabitAnalysis.request_run`` on the event loop,
which owns the run; a request never waits for Gemini. Every request passes
``_network.admit`` first. See ADR-0003 for the measurements behind this model.
"""

import asyncio
import contextlib
import logging
import secrets
import socket
import threading
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import datetime
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, unquote

from ..habit_analysis import HabitAnalysis, StartResult
from ..habit_extraction import LOCAL_ZONE
from ..health import RuntimeHealth
from ..lifecycle import blocking
from ..memory import (
    AdminCommand,
    EditRecord,
    HabitReview,
    MarkLine,
    MemoryResult,
    MemoryWorker,
    RenamePerson,
    ResetDomain,
    ResetRecord,
)
from . import _conversations, _operations, _pages
from ._audio_diag import ROUTES, AudioDiagnostics, Route
from ._logs import LogRing
from ._network import SAFE_METHODS, Refusal, Request, admit, interface_address
from ._progress import ProgressControl
from ._service import RestartControl, ServiceInfo

if TYPE_CHECKING:
    from ..conversation_archive import ConversationArchive
    from ..transcript import TranscriptBrowser

logger = logging.getLogger(__name__)

REQUEST_READ_TIMEOUT_SECONDS = 5.0
"""A client that sends nothing is dropped after this; bounds a stalled connection."""
MAX_CONNECTIONS = 16
"""Open connections beyond this are closed unanswered."""
RESPONSE_TIMEOUT_SECONDS = 5.0
"""Waiting for the event loop or the storage worker (whose own timeout is 3 s)."""
CLOSE_TIMEOUT_SECONDS = 5.0
_POLL_SECONDS = 0.1
_HEADERS = (
    ("Content-Type", "text/html; charset=utf-8"),
    ("Cache-Control", "no-store"),
    ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; media-src 'self'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, address: tuple[str, int], panel: AdminPanel) -> None:
        self.panel = panel
        self._lock = threading.Lock()
        self._active: set[socket.socket] = set()
        self._closing = False
        super().__init__(address, _Handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind would reverse-resolve the address (getfqdn),
        # which can block startup on DNS; the name is not used.
        TCPServer.server_bind(self)
        self.server_name = self.panel.address
        self.server_port = cast(tuple[str, int], self.socket.getsockname())[1]

    def finish_request(self, request: Any, client_address: Any) -> None:
        connection = cast(socket.socket, request)
        with self._lock:
            if self._closing or len(self._active) >= MAX_CONNECTIONS:
                return
            self._active.add(connection)
        try:
            super().finish_request(request, client_address)
        finally:
            with self._lock:
                self._active.discard(connection)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # The default prints a traceback (with request details) to stderr.
        logger.warning("[Beheer] Verzoek afgebroken")

    def stop(self) -> None:
        """Refuse new connections, unblock every open one, then stop serving."""
        with self._lock:
            self._closing = True
            for connection in self._active:
                with contextlib.suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    timeout = REQUEST_READ_TIMEOUT_SECONDS
    server_version = "jaapje-admin"
    sys_version = ""

    def do_GET(self) -> None:  # noqa: N802 -- http.server's dispatch name
        cast(_Server, self.server).panel.respond(self)

    # Every method reaches the gate, so a forged write is refused there, not
    # by http.server's generic 501.
    do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_GET  # noqa: N815

    def log_message(self, format: str, *args: Any) -> None:
        # Request lines name memory files; keep them out of the console log.
        return


class AdminPanel:
    """Dashboard, revision-checked memory and mission editors, in the agent's process.

    ``snapshot`` is called on the event loop ``loop``; ``start`` binds the
    named interface's address only and reports its outcome in ``health``
    instead of raising, so a panel failure never stops the voice runtime.
    ``analysis`` supplies the analysis status, manual-run admission and the
    configured mission path; no request ever names a mission path.
    """

    def __init__(
        self,
        health: RuntimeHealth,
        snapshot: Callable[[], Mapping[str, object]],
        memory: MemoryWorker,
        *,
        analysis: HabitAnalysis,
        loop: asyncio.AbstractEventLoop,
        logs: LogRing | None = None,
        runtime_state: Callable[[], Mapping[str, object]] | None = None,
        service: ServiceInfo | None = None,
        request_restart: Callable[[], None] | None = None,
        diagnostics: AudioDiagnostics | None = None,
        progress_snapshot: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        correct_progress: Callable[[str, int, str], Awaitable[dict[str, Any]]] | None = None,
        recordings: ConversationArchive | None = None,
        transcripts: TranscriptBrowser | None = None,
    ) -> None:
        self._health = health
        self._snapshot = snapshot
        self._memory = memory
        self._analysis = analysis
        self._loop = loop
        self._logs = logs
        self._runtime_state = runtime_state
        self._restart = RestartControl(service) if service is not None else None
        self._request_restart = request_restart
        self._diagnostics = diagnostics
        self._audio_token: str | None = None
        self._progress = ProgressControl(progress_snapshot, correct_progress)
        self._recordings = recordings
        self._transcripts = transcripts
        self._hostname = socket.gethostname().split(".")[0]
        self._serial = threading.Lock()
        self._server: _Server | None = None
        self.address = ""
        self.port = 0

    def start(self, interface: str, port: int) -> bool:
        try:
            self.address = interface_address(interface)
        except OSError:
            return self._failed("interface_unavailable", interface)
        try:
            server = _Server((self.address, port), self)
        except OSError, OverflowError:
            return self._failed("bind_failed", interface)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": _POLL_SECONDS},
            name="admin-panel",
            daemon=True,
        )
        try:
            thread.start()
        except RuntimeError:
            server.server_close()
            return self._failed("start_failed", interface)
        self._server = server
        self.port = server.server_port
        self._health.admin_panel("serving")
        logger.info("[Beheer] Paneel op http://%s:%d/ (%s)", self.address, self.port, interface)
        return True

    async def close(self) -> None:
        """Stop serving within ``CLOSE_TIMEOUT_SECONDS``; idempotent."""
        server, self._server = self._server, None
        if server is None:
            return
        try:
            await blocking(server.stop, timeout=CLOSE_TIMEOUT_SECONDS)
        finally:
            self._health.admin_panel("stopped")

    def respond(self, handler: BaseHTTPRequestHandler) -> None:
        self._health.increment("admin_requests")
        admitted = admit(
            handler.command,
            handler.path,
            {name.lower(): value for name, value in handler.headers.items()},
            handler.rfile.read,
            address=self.address,
            port=self.port,
            hostname=self._hostname,
        )
        if isinstance(admitted, Refusal):
            status, html = admitted.status, _pages.message("Geweigerd", admitted.reason)
        elif admitted.path.startswith("/conversations/audio/"):
            try:
                values = _query(admitted.query, {"download"})
                identifier = admitted.path.removeprefix("/conversations/audio/")
                if not identifier.endswith(".wav"):
                    raise ValueError("Ongeldige audio-identiteit.")
            except ValueError as exc:
                status, html = _form_refused(exc)
            else:
                try:
                    _conversations.audio(
                        handler, admitted, self._recordings, identifier.removesuffix(".wav"), values,
                    )
                except OSError:
                    logger.warning("[Beheer] Audio-overdracht afgebroken")
                return
        else:
            try:
                with self._serial:
                    status, html = self._route(admitted)
            except Exception as exc:
                logger.warning("[Beheer] Pagina mislukt (%s)", type(exc).__name__)
                status, html = (
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    _pages.message(
                        "Niet beschikbaar", "De runtime antwoordde niet; probeer opnieuw."
                    ),
                )
        body = html.encode("utf-8")
        handler.send_response(status)
        for name, value in _HEADERS:
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(body)

    def _failed(self, reason: str, interface: str) -> bool:
        self._health.admin_panel("failed", reason=reason)
        logger.error(
            "[Beheer] Paneel niet gestart (%s, interface %s); spraak werkt door", reason, interface
        )
        return False

    def _on_loop[T](self, operation: Callable[[], Coroutine[Any, Any, T]]) -> T:
        future = asyncio.run_coroutine_threadsafe(operation(), self._loop)
        try:
            return future.result(RESPONSE_TIMEOUT_SECONDS)
        finally:
            future.cancel()

    async def _current_snapshot(
        self,
    ) -> tuple[Mapping[str, object], Mapping[str, object], HabitReview | None]:
        snapshot = dict(self._snapshot())
        snapshot["runtime"] = self._operational_snapshot()
        return snapshot, self._analysis.snapshot(), await self._memory.habit_review()

    async def _request_run(self) -> tuple[StartResult, Mapping[str, object]]:
        # Synchronous admission on the loop; the runner owns the started task.
        return self._analysis.request_run(), self._analysis.snapshot()

    def _operational_snapshot(self) -> Mapping[str, object]:
        if self._runtime_state is None:
            return {"state": "unavailable"}
        try:
            return self._runtime_state()
        except Exception:
            return {"state": "unavailable", "reason": "snapshot_failed"}

    async def _runtime_snapshot(self) -> Mapping[str, object]:
        return self._operational_snapshot()

    def _route(self, request: Request) -> tuple[HTTPStatus, str]:
        """Called only with an admitted request, one at a time."""
        if request.method == "POST":
            return self._post(request)
        if request.method not in SAFE_METHODS:
            return HTTPStatus.METHOD_NOT_ALLOWED, _pages.message(
                "Niet toegestaan", "Gebruik GET voor lezen of POST voor een formulier."
            )
        path = request.path
        if path.startswith("/conversations/recordings/"):
            try:
                _query(request.query, set())
                return _conversations.recording(
                    self._recordings, path.removeprefix("/conversations/recordings/")
                )
            except ValueError as exc:
                return _form_refused(exc)
        if path == "/conversations" or path.startswith("/conversations/transcripts/"):
            try:
                if path == "/conversations":
                    return _conversations.overview(
                        self._recordings, self._transcripts,
                        _query(request.query, {"text_cursor", "audio_cursor"}),
                    )
                parts = path.removeprefix("/conversations/transcripts/").split("/")
                if len(parts) != 2:
                    raise ValueError("Ongeldige transcriptidentiteit.")
                return _conversations.transcript(
                    self._transcripts, parts[0], parts[1], _query(request.query, {"cursor"})
                )
            except ValueError as exc:
                return _form_refused(exc)
        if path == "/":
            return HTTPStatus.OK, _pages.dashboard(*self._on_loop(self._current_snapshot))
        if path == "/logs":
            return self._logs_page(request.query)
        if path == "/playback":
            return HTTPStatus.OK, _operations.playback(self._on_loop(self._runtime_snapshot))
        if path == "/service":
            return self._service_page(request.query)
        if path == "/audio":
            return self._audio_page()
        if path == "/mission":
            return self._mission()
        if path == "/progress":
            return self._on_loop(self._progress.browse)
        if path in {"/memory", "/preferences"}:
            domains = self._on_loop(self._memory.admin_overview)
            if domains is None:
                return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                    "Geheugen", "Het geheugen kon nu niet gelezen worden."
                )
            return HTTPStatus.OK, _pages.memory_index(domains, preferences=path == "/preferences")
        if path.startswith("/reset/"):
            return self._domain_reset(path.removeprefix("/reset/"))
        if path.startswith("/memory/"):
            return self._record(path.removeprefix("/memory/"))
        return HTTPStatus.NOT_FOUND, _pages.message("Niet gevonden", "Deze pagina bestaat niet.")

    def _progress_action(self, request: Request) -> tuple[HTTPStatus, str]:
        try:
            fields = _form_fields(request)
        except (UnicodeError, ValueError) as exc:
            return _form_refused(exc)
        try:
            return self._on_loop(lambda: self._progress.apply(fields))
        except TimeoutError:
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.page(
                "Voortgang onzeker",
                "<p>De provider kan de correctie nog afronden. Wacht en herlaad de canonieke "
                "history; herhaal niet blind.</p>"
                + _pages.value_html({name: fields.get(name, "")[:500]
                                     for name in ("entity_id", "revision", "state")})
                + '<p><a href="/progress">History herladen</a></p>',
            )

    def _logs_page(self, query: str) -> tuple[HTTPStatus, str]:
        if self._logs is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message("Logs", "Logring niet aangesloten.")
        try:
            values = _query(query, {"level", "q", "before", "after", "ring"})
            level, search = values.get("level", "INFO"), values.get("q", "")
            if level not in _operations.LEVELS or len(search) > 200:
                raise ValueError("Ongeldig niveau of te lange zoektekst.")
            cursors: dict[str, int] = {}
            for name in ("before", "after"):
                if name in values:
                    value = values[name]
                    if not value.isascii() or not value.isdigit() or len(value) > 20:
                        raise ValueError("Ongeldige cursor.")
                    cursors[name] = int(value)
            if len(cursors) > 1:
                raise ValueError("Gebruik één cursor.")
        except ValueError as exc:
            return _form_refused(exc)
        before, after = cursors.get("before"), cursors.get("after")
        if values.get("ring") != self._logs.instance_id:
            before = after = None
        batch = self._logs.query(
            min_level=_operations.LEVELS[level], text=search, before=before, after=after
        )
        return HTTPStatus.OK, _operations.logs(batch, level, search, before, after)

    def _service_page(self, query: str) -> tuple[HTTPStatus, str]:
        control = self._restart
        if control is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                "Service", "Procesidentiteit niet aangesloten; herstart onbeschikbaar."
            )
        try:
            previous = _query(query, {"previous"}).get("previous")
            if previous is not None and (
                len(previous) != 16 or any(char not in "0123456789abcdef" for char in previous)
            ):
                raise ValueError("Ongeldige procesidentiteit.")
        except ValueError as exc:
            return _form_refused(exc)
        enabled = self._request_restart is not None and control.info.supervised
        return HTTPStatus.OK, _operations.service(
            control, control.form_token() if enabled else None, previous, enabled
        )

    def _restart_service(self, request: Request) -> tuple[HTTPStatus, str]:
        control, callback = self._restart, self._request_restart
        if control is None or callback is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                "Herstart", "Herstart niet aangesloten."
            )
        try:
            fields = _form_fields(request)
            admission = control.admit(
                token=fields["token"], instance=fields["instance"],
                confirmed=fields.get("confirm") == "restart",
            )
        except (UnicodeError, ValueError, KeyError) as exc:
            return _form_refused(exc)
        if admission != "admitted":
            return HTTPStatus.CONFLICT, _operations.restart_result(control, admission)

        async def invoke() -> None:
            callback()

        try:
            self._on_loop(invoke)
        except TimeoutError:
            control.settle("uncertain")
        except Exception:
            control.settle("failed")
        code = HTTPStatus.ACCEPTED if control.state == "accepted" else HTTPStatus.SERVICE_UNAVAILABLE
        return code, _operations.restart_result(control, admission)

    def _audio_page(self, notice: str = "") -> tuple[HTTPStatus, str]:
        diagnostics = self._diagnostics
        if diagnostics is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message("Audio", "Diagnostiek niet aangesloten.")

        async def view() -> str:
            self._audio_token = secrets.token_urlsafe(18)
            return _operations.audio(
                diagnostics.routes(), diagnostics.status(), self._audio_token, notice
            )

        return HTTPStatus.OK, self._on_loop(view)

    def _audio_action(self, request: Request) -> tuple[HTTPStatus, str]:
        diagnostics = self._diagnostics
        if diagnostics is None:
            return self._audio_page()
        try:
            fields = _form_fields(request)
            action = fields["action"]
            if action not in {"test", "stop"}:
                raise ValueError("Onbekende audiobewerking.")
            if action == "test":
                token, self._audio_token = self._audio_token, None
                if (
                    fields.get("confirm") != "test" or token is None
                    or not secrets.compare_digest(token, fields.get("token", ""))
                    or fields.get("route") not in ROUTES
                ):
                    raise ValueError("Bevestig een verse test; oude of dubbele aanvraag geweigerd.")
        except (UnicodeError, ValueError, KeyError) as exc:
            return _form_refused(exc)

        async def operate() -> str:
            if action == "stop":
                return (await diagnostics.stop()).state
            return diagnostics.start_test(cast(Route, fields["route"]))

        result = self._on_loop(operate)
        _, html = self._audio_page(result)
        status = (
            HTTPStatus.ACCEPTED if result == "accepted" else
            HTTPStatus.CONFLICT if result == "busy" else
            HTTPStatus.SERVICE_UNAVAILABLE if result == "unavailable" else HTTPStatus.OK
        )
        return status, html

    def _mission(self) -> tuple[HTTPStatus, str]:
        mission = self._analysis.mission
        raw = self._on_loop(lambda: self._memory.read_mission(mission))
        if raw.status == "unreadable":
            # The nightly reader follows symlinks and has no size cap, so only an
            # undecodable file is known to fail every run.
            consequence = " Zolang mislukt elke analyse." if raw.category == "undecodable" else ""
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                "Missie niet leesbaar",
                f"De editor weigert dit bestand ({raw.category}); herstel of bewerk het "
                f"via SSH.{consequence}",
            )
        return HTTPStatus.OK, _pages.mission(raw)

    def _record(self, quoted: str) -> tuple[HTTPStatus, str]:
        try:
            path = unquote(quoted, errors="strict")
        except UnicodeDecodeError:
            return HTTPStatus.BAD_REQUEST, _pages.message("Geweigerd", "Ongeldige bestandsnaam.")
        raw = self._on_loop(lambda: self._memory.read_raw(path))
        match raw.status:
            case "ok":
                return HTTPStatus.OK, _pages.record(raw)
            case "refused":
                return HTTPStatus.FORBIDDEN, _pages.message(
                    "Geweigerd", "Dit is geen leesbaar geheugenbestand."
                )
            case "missing":
                return HTTPStatus.NOT_FOUND, _pages.message(
                    "Niet gevonden", "Dit bestand bestaat niet (meer); zie het overzicht."
                )
            case "unreadable":
                return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                    "Niet leesbaar", f"Lezen mislukt ({raw.category})."
                )

    def _domain_reset(self, domain: str) -> tuple[HTTPStatus, str]:
        domains = self._on_loop(self._memory.admin_overview)
        if domains is None:
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                "Niet beschikbaar", "Het geheugen kon niet gelezen worden."
            )
        current = next((item for item in domains if item.name == domain and item.name), None)
        if current is None:
            return HTTPStatus.NOT_FOUND, _pages.message("Niet gevonden", "Onbekend domein.")
        if not current.readable or not current.revision:
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                "Niet beschikbaar", "Dit domein kan nu niet veilig gereset worden."
            )
        return HTTPStatus.OK, _pages.reset_domain(current)

    def _post(self, request: Request) -> tuple[HTTPStatus, str]:
        if request.path == "/conversations/recording":
            try:
                return _conversations.setting(self._recordings, _form_fields(request))
            except (UnicodeError, ValueError) as exc:
                return _form_refused(exc)
        if request.path == "/progress":
            return self._progress_action(request)
        if request.path == "/service/restart":
            return self._restart_service(request)
        if request.path in {"/analysis/repair", "/habits/repair"}:
            return self._repair_state(request)
        if request.path == "/audio":
            return self._audio_action(request)
        if request.path == "/mission":
            return self._save_mission(request)
        if request.path == "/analysis/run":
            return self._run_analysis(request)
        if not (request.path.startswith("/memory/") or request.path.startswith("/reset/")):
            return HTTPStatus.METHOD_NOT_ALLOWED, _pages.message(
                "Niet toegestaan", "Dit adres accepteert geen wijzigingen."
            )
        try:
            fields = _form_fields(request)
            revision = fields["revision"]
            if not revision:
                raise ValueError("Een revisie is verplicht; heropen het bestand.")
            if request.path.startswith("/reset/"):
                if fields.get("confirm") != "reset":
                    raise ValueError("Bevestig de reset; er is niets verwijderd.")
                domain = unquote(request.path.removeprefix("/reset/"), errors="strict")
                operation = partial(self._memory.admin_apply, ResetDomain(domain, revision))
                path = domain
                action = "reset_domain"
            else:
                path = unquote(request.path.removeprefix("/memory/"), errors="strict")
                action = fields["action"]
                if action in {"pin", "unpin"}:
                    operation = partial(
                        self._memory.set_pinned,
                        path,
                        action == "pin",
                        revision=revision,
                    )
                else:
                    command = _record_command(path, fields)
                    operation = partial(self._memory.admin_apply, command)
        except (UnicodeError, ValueError, KeyError) as exc:
            return _form_refused(exc)
        submitted = fields.get("text") if action == "save" else None
        try:
            result = self._on_loop(operation)
        except TimeoutError:
            # Cancellation cannot roll back a native write already in progress.
            # Do not offer another write form before the administrator reloads.
            result = MemoryResult(
                status="outcome_uncertain",
                record=path,
                message="De runtime antwoordde niet op tijd. De wijziging kan al zijn "
                "uitgevoerd of nog worden afgerond. Wacht en herlaad de actuele inhoud "
                "voordat je beslist of opnieuw indienen nodig is; herhaal niet blind.",
            )
        if result.status == "outcome_uncertain":
            return _result_status(result), _pages.mutation_result(result, submitted=submitted)
        if action == "reset_domain":
            if result.status == "ok":
                return self._overview_result(result)
            return _result_status(result), _pages.mutation_result(result)
        if result.status == "ok" and action == "reset":
            return self._overview_result(result)
        try:
            raw = self._on_loop(lambda: self._memory.read_raw(result.record or path))
        except TimeoutError:
            return _result_status(result), _pages.mutation_result(
                result,
                submitted=submitted,
                refresh_failed=True,
            )
        if raw.status == "ok":
            return _result_status(result), _pages.record(raw, result=result, submitted=submitted)
        return _result_status(result), _pages.mutation_result(
            result,
            submitted=submitted,
            refresh_failed=True,
        )

    def _overview_result(self, result: MemoryResult) -> tuple[HTTPStatus, str]:
        try:
            domains = self._on_loop(self._memory.admin_overview)
        except TimeoutError:
            domains = None
        if domains is None:
            return HTTPStatus.OK, _pages.mutation_result(result, refresh_failed=True)
        return HTTPStatus.OK, _pages.memory_index(domains, notice=result.message)

    def _save_mission(self, request: Request) -> tuple[HTTPStatus, str]:
        try:
            fields = _form_fields(request)
            revision, text = fields["revision"], fields["text"]
            if not revision:
                raise ValueError("Een revisie is verplicht; heropen de missie.")
        except (UnicodeError, ValueError, KeyError) as exc:
            return _form_refused(exc)
        mission = self._analysis.mission
        current = ("/mission", "Missie herladen")
        try:
            result = self._on_loop(lambda: self._memory.save_mission(mission, revision, text))
        except TimeoutError:
            result = MemoryResult(
                status="outcome_uncertain",
                record=mission.name,
                message="De runtime antwoordde niet op tijd. De missie kan al zijn opgeslagen "
                "of nog worden opgeslagen. Wacht en herlaad de missie voordat je opnieuw "
                "indient; herhaal niet blind.",
            )
        if result.status == "outcome_uncertain":
            return _result_status(result), _pages.mutation_result(
                result, submitted=text, current=current
            )
        try:
            raw = self._on_loop(lambda: self._memory.read_mission(mission))
        except TimeoutError:
            raw = None
        if raw is None or raw.status == "unreadable":
            return _result_status(result), _pages.mutation_result(
                result, submitted=text, refresh_failed=True, current=current
            )
        return _result_status(result), _pages.mission(raw, result=result, submitted=text)

    def _run_analysis(self, request: Request) -> tuple[HTTPStatus, str]:
        try:
            if _form_fields(request).get("action") != "run":
                raise ValueError("Onbekende bewerking; er is niets gestart.")
        except (UnicodeError, ValueError) as exc:
            return _form_refused(exc)
        result, analysis = self._on_loop(self._request_run)
        match result:
            case "started":
                status = HTTPStatus.ACCEPTED
            case "busy" | "disabled":
                status = HTTPStatus.CONFLICT
            case "stopped" | "unavailable":
                status = HTTPStatus.SERVICE_UNAVAILABLE
        return status, _pages.analysis_run(result, analysis)
    def _repair_state(self, request: Request) -> tuple[HTTPStatus, str]:
        try:
            if _form_fields(request).get("confirm") != "repair":
                raise ValueError("Bevestig expliciet het herstel van operationele status.")
        except (UnicodeError, ValueError) as exc:
            return _form_refused(exc)

        async def repair() -> tuple[HTTPStatus, str]:
            if request.path == "/analysis/repair":
                outcome = await self._analysis.repair_state()
                code = (
                    HTTPStatus.OK if outcome == "ok" else HTTPStatus.CONFLICT
                    if outcome == "busy" else HTTPStatus.SERVICE_UNAVAILABLE
                )
                return code, _pages.message(
                    "Herstel analysestatus", f"Uitkomst: {outcome}. Geen analyse gestart. "
                    "Bij uncertain: wacht en herlaad; niet blind opnieuw indienen."
                )
            result = await self._memory.repair_habit_state(datetime.now(LOCAL_ZONE).date())
            return _result_status(result), _pages.message("Herstel gewoontestatus", result.message)

        try:
            return self._on_loop(repair)
        except TimeoutError:
            return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                "Herstel onzeker", "De bewerking kan nog afronden. Wacht en herlaad; niet blind herhalen."
            )



def _query(query: str, allowed: set[str]) -> dict[str, str]:
    if len(query) > 1024:
        raise ValueError("Te lange query.")
    values = parse_qs(query, keep_blank_values=True, max_num_fields=8)
    if values.keys() - allowed or any(len(items) != 1 for items in values.values()):
        raise ValueError("Onbekende of herhaalde parameter.")
    return {name: items[0] for name, items in values.items()}


def _form_fields(request: Request) -> dict[str, str]:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != (
        "application/x-www-form-urlencoded"
    ):
        raise ValueError("Alleen HTML-formulieren worden geaccepteerd.")
    values = parse_qs(
        request.body.decode("utf-8"),
        keep_blank_values=True,
        strict_parsing=True,
        max_num_fields=8,
        encoding="utf-8",
        errors="strict",
    )
    if any(len(items) != 1 for items in values.values()):
        raise ValueError("Dubbele formuliervelden zijn niet toegestaan.")
    return {name: items[0] for name, items in values.items()}


def _form_refused(exc: Exception) -> tuple[HTTPStatus, str]:
    reason = (
        str(exc)
        if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError)
        else "Ongeldig formulier; heropen de pagina en probeer opnieuw."
    )
    return HTTPStatus.BAD_REQUEST, _pages.message("Geweigerd", reason)


def _record_command(path: str, fields: Mapping[str, str]) -> AdminCommand:
    revision = fields["revision"]
    match fields["action"]:
        case "save":
            return EditRecord(path, revision, fields["text"])
        case "accept" | "reject" | "restore" | "clear_tentative" | "authoritative" as action:
            return MarkLine(path, revision, int(fields["line"]), action)
        case "rename":
            return RenamePerson(path, revision, fields["attribute"], fields["value"])
        case "reset":
            if fields.get("confirm") != "reset":
                raise ValueError("Bevestig de reset; er is niets verwijderd.")
            return ResetRecord(path, revision)
        case _:
            raise ValueError("Onbekende bewerking; er is niets gewijzigd.")


def _result_status(result: MemoryResult) -> HTTPStatus:
    match result.status:
        case "ok":
            return HTTPStatus.OK
        case "conflict" | "protected" | "ambiguous":
            return HTTPStatus.CONFLICT
        case "invalid_input":
            return HTTPStatus.BAD_REQUEST
        case "not_found":
            return HTTPStatus.NOT_FOUND
        case _:
            return HTTPStatus.SERVICE_UNAVAILABLE
