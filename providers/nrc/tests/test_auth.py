"""Hermetic tests for NRC session management."""

from __future__ import annotations

from typing import Any

import pytest

from providers.nrc.module.auth import SESSION_COOKIE_NAME, SessionManager
from providers.nrc.module.exceptions import AuthError


class LoginTransport:
    """Minimal transport double that sets a cookie after a successful login."""

    def __init__(self, *, sets_cookie: bool = True) -> None:
        self._cookies: dict[str, str] = {}
        self._sets_cookie = sets_cookie

    @property
    def cookies(self) -> dict[str, str]:
        return self._cookies.copy()

    def set_cookie(self, name: str, value: str, *, domain: str = ".nrc.nl") -> None:
        del domain
        self._cookies[name] = value

    def post(self, url: str, **kwargs: Any) -> object:
        del url, kwargs
        if self._sets_cookie:
            self._cookies[SESSION_COOKIE_NAME] = "test-session"
        return object()


def test_login_accepts_cookie_name_from_cookie_mapping() -> None:
    transport = LoginTransport()
    manager = SessionManager(  # type: ignore[arg-type]
        transport,
        username="reader@example.test",
        password="secret",
    )

    manager.ensure_session()

    assert manager.login_state == "valid"
    assert manager.has_cookie()


def test_login_rejects_response_without_session_cookie() -> None:
    manager = SessionManager(  # type: ignore[arg-type]
        LoginTransport(sets_cookie=False),
        username="reader@example.test",
        password="secret",
    )

    with pytest.raises(AuthError, match="did not set the session cookie"):
        manager.ensure_session()
