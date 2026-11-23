"""In-process web admin panel (#54–#56, PRD Remote Administration).

Dashboard (``RuntimeHealth`` snapshot plus nightly analysis status, alert and
manual run), raw Memory/Preferences editors, habit-mission editor, and bounded
caregiver inspection of canonical transcripts and optional local conversation audio.
Revision-checked writes use ``MemoryWorker``'s closed administrator operations.
Served by a stdlib HTTP server (a thread per connection, one request routed
at a time; bounded WAV streaming outside the route lock) bound to the Tailscale
interface only. Per PRD R7 there is no
password: Tailscale is the boundary, so the panel fails closed rather than
bind anywhere else. ``_network`` picks the address and gates every request
(``admit``: ``Host``, cross-site writes, body size); ``_pages`` renders HTML;
``_panel`` owns the server and routes admitted requests.
"""

from ._audio_diag import (
    AudioDiagnostics,
    DiagnosticStatus,
    Route,
    RouteInfo,
    ToneFormat,
    ToneReport,
    tone,
)
from ._logs import LogRing, sanitize
from ._network import DEFAULT_INTERFACE, DEFAULT_PORT, MAX_BODY_BYTES
from ._panel import AdminPanel
from ._service import RESTART_EXIT_STATUS, ServiceInfo, capture_service_info

__all__ = [
    "DEFAULT_INTERFACE",
    "DEFAULT_PORT",
    "MAX_BODY_BYTES",
    "AdminPanel",
    "AudioDiagnostics",
    "DiagnosticStatus",
    "RESTART_EXIT_STATUS",
    "Route",
    "RouteInfo",
    "ServiceInfo",
    "ToneFormat",
    "ToneReport",
    "capture_service_info",
    "LogRing",
    "sanitize",
    "tone",
]
