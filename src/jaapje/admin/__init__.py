"""In-process web admin panel (#54, PRD Remote Administration).

Read-only Dashboard (``RuntimeHealth`` snapshot) and Memory browser (every
domain and record, unfiltered, through the memory package's safe read layer),
served from one stdlib HTTP thread bound to the Tailscale interface only.
Per PRD R7 there is no password: Tailscale is the boundary, so the panel
fails closed rather than bind anywhere else. ``_network`` picks the address
and checks ``Host``; ``_pages`` renders HTML; ``_panel`` owns the server.
"""

from ._network import DEFAULT_INTERFACE, DEFAULT_PORT
from ._panel import AdminPanel

__all__ = ["DEFAULT_INTERFACE", "DEFAULT_PORT", "AdminPanel"]
