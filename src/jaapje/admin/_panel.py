"""The panel's HTTP server: stdlib ``http.server``, one thread per connection,
one request processed at a time.

Each connection gets its own daemon thread (``ThreadingHTTPServer``), so a
browser's idle pre-opened connection or a slow client never delays another
request; at most ``MAX_CONNECTIONS`` are held. Admitted requests are then
routed one at a time under a single lock, so panel work is bounded to one
request in flight and never runs on the event loop that feeds Gemini, nor on
the PortAudio callback thread. Runtime state is read on the event loop
(``run_coroutine_threadsafe``) and memory only through ``MemoryWorker``, so
the panel occupies at most one storage-queue slot. Every request passes
``_network.admit`` first. See ADR-0003 for the measurements behind this model.
"""

import asyncio
import contextlib
import logging
import socket
import threading
from collections.abc import Callable, Coroutine, Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from typing import Any, cast
from urllib.parse import unquote

from ..health import RuntimeHealth
from ..lifecycle import blocking
from ..memory import MemoryWorker
from . import _pages
from ._network import SAFE_METHODS, Refusal, Request, admit, interface_address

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
    ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'"),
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
    """Dashboard and read-only Memory browser (#54), in the agent's process.

    ``snapshot`` is called on the event loop ``loop``; ``start`` binds the
    named interface's address only and reports its outcome in ``health``
    instead of raising, so a panel failure never stops the voice runtime.
    """

    def __init__(
        self,
        health: RuntimeHealth,
        snapshot: Callable[[], Mapping[str, object]],
        memory: MemoryWorker,
        *,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._health = health
        self._snapshot = snapshot
        self._memory = memory
        self._loop = loop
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

    async def _current_snapshot(self) -> Mapping[str, object]:
        return self._snapshot()

    def _route(self, request: Request) -> tuple[HTTPStatus, str]:
        """Called only with an admitted request, one at a time."""
        if request.method not in SAFE_METHODS:
            return HTTPStatus.METHOD_NOT_ALLOWED, _pages.message(
                "Niet toegestaan", "Het paneel is alleen-lezen."
            )
        path = request.path
        if path == "/":
            return HTTPStatus.OK, _pages.dashboard(self._on_loop(self._current_snapshot))
        if path == "/memory":
            domains = self._on_loop(self._memory.admin_overview)
            if domains is None:
                return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
                    "Geheugen", "Het geheugen kon nu niet gelezen worden."
                )
            return HTTPStatus.OK, _pages.memory_index(domains)
        if path.startswith("/memory/"):
            return self._record(path.removeprefix("/memory/"))
        return HTTPStatus.NOT_FOUND, _pages.message("Niet gevonden", "Deze pagina bestaat niet.")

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
