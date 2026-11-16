"""Where the panel listens and which requests it answers (PRD R7).

The panel binds only to the IPv4 address of one named interface (Tailscale's
``tailscale0`` by default), never a wildcard: an absent or unaddressed
interface fails closed instead of falling back to another address.

Every request passes ``admit`` before routing. It must name the panel in
``Host`` (the bound address or this machine's MagicDNS host name), so a web
page in the administrator's browser cannot read the panel via DNS rebinding.
``Host`` alone does not stop a cross-site *write* (a form POST from any site
carries a valid ``Host``), so every method other than GET/HEAD must also prove
it came from the panel's own pages (``Sec-Fetch-Site: same-origin`` or a
matching ``Origin``). Bodies are capped and read only after both checks.
"""

import errno
import fcntl
import socket
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from urllib.parse import urlsplit

DEFAULT_INTERFACE = "tailscale0"
DEFAULT_PORT = 8080
SAFE_METHODS = frozenset({"GET", "HEAD"})
MAX_BODY_BYTES = 4 * 1024 * 1024
"""Room for a whole 1 MiB memory record even when percent-encoded."""
_SIOCGIFADDR = 0x8915
_IFNAMSIZ = 16


def interface_address(name: str) -> str:
    """The interface's IPv4 address; ``OSError`` when it is absent or has none."""
    encoded = name.encode()
    if not encoded or len(encoded) >= _IFNAMSIZ or b"\0" in encoded or b"/" in encoded:
        raise OSError(errno.ENODEV, "invalid interface name")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        reply = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR, struct.pack("256s", encoded))
    # struct ifreq: 16-byte name, then sockaddr_in (family, port, address).
    return socket.inet_ntoa(reply[20:24])


def host_allowed(host: str | None, address: str, hostname: str) -> bool:
    """Whether a ``Host`` header names this panel: the bound address, the
    machine's short host name or its MagicDNS ``<host>.<tailnet>.ts.net`` name."""
    if not host:
        return False
    name, _, port = host.rpartition(":")
    if not name or not port.isdigit():
        name = host
    name = name.rstrip(".").casefold()
    short = hostname.casefold()
    return name in (address, short) or (name.startswith(f"{short}.") and name.endswith(".ts.net"))


def _same_origin(headers: Mapping[str, str], address: str, port: int, hostname: str) -> bool:
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site == "same-origin"
    origin = headers.get("origin")
    if origin is None:
        return False
    parts = urlsplit(origin)
    try:
        origin_port = parts.port or 80
    except ValueError:
        return False
    return (
        parts.scheme == "http"
        and origin_port == port
        and host_allowed(parts.hostname, address, hostname)
    )


@dataclass(frozen=True)
class Request:
    """An admitted request; only ``admit`` creates one, so routes cannot skip it."""

    method: str
    path: str
    headers: Mapping[str, str]
    """Lower-cased names."""
    body: bytes
    query: str = ""
    """The raw query string (GET pages parse their own bounded parameters)."""


@dataclass(frozen=True)
class Refusal:
    status: HTTPStatus
    reason: str
    """Dutch text for the administrator."""


def admit(
    method: str,
    target: str,
    headers: Mapping[str, str],
    read: Callable[[int], bytes],
    *,
    address: str,
    port: int,
    hostname: str,
) -> Request | Refusal:
    """Check ``Host``, cross-site writes and body size, then read the body."""
    if not host_allowed(headers.get("host"), address, hostname):
        return Refusal(
            HTTPStatus.FORBIDDEN,
            "Open het paneel via het Tailscale-adres of de Tailscale-hostnaam.",
        )
    if method not in SAFE_METHODS and not _same_origin(headers, address, port, hostname):
        return Refusal(HTTPStatus.FORBIDDEN, "Wijzigingen kunnen alleen vanuit het paneel zelf.")
    # Browsers without Fetch Metadata may still disclose a cross-site Origin.
    # Contradictory metadata must not override that explicit origin.
    if (
        urlsplit(target).path.startswith("/conversations/audio/")
        and "origin" in headers
        and not _same_origin({"origin": headers["origin"]}, address, port, hostname)
    ):
        return Refusal(HTTPStatus.FORBIDDEN, "Audio kan alleen vanuit het paneel worden geladen.")
    if "transfer-encoding" in headers:
        return Refusal(HTTPStatus.LENGTH_REQUIRED, "Stuur een Content-Length.")
    length_text = headers.get("content-length", "0")
    if not (length_text.isascii() and length_text.isdigit()):
        return Refusal(HTTPStatus.BAD_REQUEST, "Ongeldige Content-Length.")
    length = int(length_text)
    if length > MAX_BODY_BYTES:
        return Refusal(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Het verzoek is te groot.")
    body = read(length) if length else b""
    if len(body) != length:
        return Refusal(HTTPStatus.BAD_REQUEST, "Het verzoek is onvolledig.")
    parts = urlsplit(target)
    return Request(method, parts.path, headers, body, parts.query)
