"""In-process web admin panel (#54, PRD Remote Administration).

Read-only Dashboard (``RuntimeHealth`` snapshot) and Memory browser (every
domain and record, unfiltered, through the memory package's safe read layer),
served by a stdlib HTTP server (a thread per connection, one request routed
at a time) bound to the Tailscale interface only. Per PRD R7 there is no
password: Tailscale is the boundary, so the panel fails closed rather than
bind anywhere else. ``_network`` picks the address and gates every request
(``admit``: ``Host``, cross-site writes, body size); ``_pages`` renders HTML;
``_panel`` owns the server and routes admitted requests.
"""

from ._network import DEFAULT_INTERFACE, DEFAULT_PORT, MAX_BODY_BYTES
from ._panel import AdminPanel

__all__ = ["DEFAULT_INTERFACE", "DEFAULT_PORT", "MAX_BODY_BYTES", "AdminPanel"]
