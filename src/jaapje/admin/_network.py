"""Where the panel listens and which requests it answers (PRD R7).

The panel binds only to the IPv4 address of one named interface (Tailscale's
``tailscale0`` by default), never a wildcard: an absent or unaddressed
interface fails closed instead of falling back to another address. Requests
must also name the panel by that address or this machine's (MagicDNS) host
name, so a web page in the administrator's browser cannot reach the panel via
DNS rebinding.
"""

import errno
import fcntl
import socket
import struct

DEFAULT_INTERFACE = "tailscale0"
DEFAULT_PORT = 8080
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
