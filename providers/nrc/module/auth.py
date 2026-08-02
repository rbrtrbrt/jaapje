"""Auth layer: CAS SSO login + session-cookie management.

Implements the strategy from ``spec/binding-spec.md`` E1:

- Cache the ``nrcnl_session_id`` cookie; replay it until a paywall-deny or
  a ``login-status`` response of ``{}``.
- On invalid session, re-authenticate via the CAS POST and cache the new cookie.
- The single-use CAS service ticket is never cached.

Credentials come from the environment (``NRC_USERNAME``, ``NRC_PASSWORD``) —
never baked into the binding (spike rule #4).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

from curl_cffi import requests as cffi_requests

from providers.nrc.module.exceptions import AuthError
from providers.nrc.module.transport import Transport

LOGIN_STATUS_URL = "https://www.nrc.nl/login-status"
CAS_LOGIN_URL = "https://login.nrc.nl/login"
NRC_LOGIN_RETURN = "https://www.nrc.nl/login/"
SESSION_COOKIE_NAME = "nrcnl_session_id"


class SessionManager:
    """Manages the NRC session cookie: validate, re-authenticate, persist."""

    def __init__(
        self,
        transport: Transport,
        *,
        username: str | None = None,
        password: str | None = None,
        cookie_cache_path: Path | None = None,
    ) -> None:
        self._transport = transport
        self._username = username or os.environ.get("NRC_USERNAME")
        self._password = password or os.environ.get("NRC_PASSWORD")
        self._cookie_cache_path = cookie_cache_path
        self._login_state: str = "unknown"

    @property
    def login_state(self) -> str:
        """One of ``unknown`` / ``valid`` / ``invalid`` / ``reauth_failed``."""
        return self._login_state

    def has_cookie(self) -> bool:
        return SESSION_COOKIE_NAME in self._transport.cookies

    def load_cached(self) -> bool:
        """Load a session cookie from the cache file. Returns ``True`` if loaded."""
        if self._cookie_cache_path is None or not self._cookie_cache_path.exists():
            return False
        try:
            data = json.loads(self._cookie_cache_path.read_text())
        except (json.JSONDecodeError, OSError):
            return False
        cookie = data.get(SESSION_COOKIE_NAME)
        if not cookie:
            return False
        self._transport._session.cookies.set(SESSION_COOKIE_NAME, cookie, domain=".nrc.nl")  # noqa: SLF001
        return True

    def save_cached(self) -> None:
        """Persist the current session cookie to the cache file."""
        if self._cookie_cache_path is None:
            return
        cookie = self._transport.cookies.get(SESSION_COOKIE_NAME)
        if cookie:
            self._cookie_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cookie_cache_path.write_text(json.dumps({SESSION_COOKIE_NAME: cookie}))

    def check_valid(self) -> bool:
        """Call ``GET /login-status`` to verify the session.

        Sets :attr:`login_state`.  Returns ``True`` if the session is valid.
        A ``{}`` response means unauthenticated.
        """
        response = self._transport.get(LOGIN_STATUS_URL)
        try:
            data = response.json()
        except ValueError:
            self._login_state = "invalid"
            return False
        if not data:
            self._login_state = "invalid"
            return False
        self._login_state = "valid"
        return True

    def ensure_session(self) -> None:
        """Ensure a valid session: load cached → validate → re-authenticate if needed.

        Raises :class:`AuthError` if re-authentication fails or credentials are absent.
        """
        if not self.has_cookie():
            self.load_cached()
        if self.has_cookie() and self.check_valid():
            return
        self._login()

    def _login(self) -> None:
        """Perform the CAS SSO login flow.

        POSTs credentials to ``login.nrc.nl``; the redirect chain sets
        ``nrcnl_session_id`` on ``www.nrc.nl``.  Raises :class:`AuthError`
        on failure.
        """
        if not self._username or not self._password:
            raise AuthError(
                "Cannot re-authenticate: NRC_USERNAME/NRC_PASSWORD not set in the environment."
            )
        session = self._transport._session  # noqa: SLF001
        try:
            session.post(
                CAS_LOGIN_URL,
                data={
                    "email": self._username,
                    "password": self._password,
                    "service": NRC_LOGIN_RETURN,
                },
                timeout=self._transport._timeout,  # noqa: SLF001
                allow_redirects=True,
            )
        except cffi_requests.RequestsError as exc:
            raise AuthError(f"CAS login transport failure: {exc}") from exc
        if SESSION_COOKIE_NAME not in {c.name for c in session.cookies}:
            raise AuthError("CAS login did not set the session cookie; credentials may be invalid.")
        self._login_state = "valid"
        self.save_cached()


def cookies_from_auth_state(path: Path) -> Mapping[str, str]:
    """Extract ``nrc.nl`` cookies from an agent-browser auth-state JSON file.

    Used to seed a Transport with recon-saved cookies for live verification.
    """
    data = json.loads(path.read_text())
    cookies: dict[str, str] = {}
    for cookie in data.get("cookies", []):
        domain = cookie.get("domain", "")
        if "nrc.nl" in domain:
            name = cookie.get("name", "")
            value = cookie.get("value", "")
            if name and value:
                cookies[name] = value
    return cookies
