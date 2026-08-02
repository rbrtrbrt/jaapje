"""Transport layer: rate-limited HTTP client via ``curl_cffi``.

The rate limiter (F5) enforces the self-imposed courtesy limit of 1 request
per 2 seconds (``RULES.md`` §Transport Selection, ``spec/binding-spec.md`` E4).
It raises :class:`~providers.nrc.module.exceptions.RateLimitError` *before*
the request is sent — the server never sees a burst.  The :class:`Transport`
catches the error, sleeps for the remaining interval, and retries once,
so the caller never sees it in normal operation.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from typing import cast

from curl_cffi import requests as cffi_requests

from providers.nrc.module.exceptions import (
    NetworkError,
    RateLimitError,
    ServerError,
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)


class RateLimiter:
    """Raises :class:`RateLimitError` when a request would come too soon.

    The :class:`Transport` catches the error, sleeps, and retries — so the
    limiter's job is to *refuse* a too-early request, not to block.  This
    keeps the rate-limit decision explicit and testable.
    """

    def __init__(self, min_interval_seconds: float = 2.0) -> None:
        self._min_interval = min_interval_seconds
        self._last_request_time: float = 0.0

    def acquire(self) -> None:
        """Raise :class:`RateLimitError` if the minimum interval hasn't elapsed.

        On success, record the current time as the last-request time.
        """
        now = time.monotonic()
        elapsed = now - self._last_request_time
        if elapsed < self._min_interval:
            remaining = self._min_interval - elapsed
            raise RateLimitError(
                f"Rate limit: {remaining:.1f}s remaining of {self._min_interval}s interval."
            )
        self._last_request_time = now

    def seconds_until_available(self) -> float:
        """Return how many seconds until the next ``acquire`` would succeed."""
        remaining = self._min_interval - (time.monotonic() - self._last_request_time)
        return max(remaining, 0.0)


class Transport:
    """Thin wrapper around ``curl_cffi.requests.Session`` with rate limiting.

    The rate limiter raises :class:`RateLimitError` on too-early requests;
    this class catches it, sleeps, and retries once — so callers never see
    the error in normal sequential operation.
    """

    def __init__(
        self,
        *,
        min_interval_seconds: float = 2.0,
        timeout: float = 30.0,
        cookies: Mapping[str, str] | None = None,
    ) -> None:
        self._session = cffi_requests.Session(impersonate="chrome")
        self._session.headers.update({"User-Agent": DEFAULT_USER_AGENT})
        if cookies:
            for name, value in cookies.items():
                self._session.cookies.set(name, value, domain=".nrc.nl")
        self._limiter = RateLimiter(min_interval_seconds)
        self._timeout = timeout

    @property
    def rate_limiter(self) -> RateLimiter:
        return self._limiter

    @property
    def cookies(self) -> dict[str, str]:
        return cast(dict[str, str], self._session.cookies.get_dict())

    def set_cookie(self, name: str, value: str, *, domain: str = ".nrc.nl") -> None:
        """Set a provider cookie without exposing the underlying HTTP session."""
        self._session.cookies.set(name, value, domain=domain)

    def _acquire_with_retry(self) -> None:
        """Acquire the rate limiter, sleeping + retrying on RateLimitError."""
        try:
            self._limiter.acquire()
        except RateLimitError:
            time.sleep(self._limiter.seconds_until_available())
            self._limiter.acquire()

    def get(self, url: str, *, params: Mapping[str, str] | None = None) -> cffi_requests.Response:
        """Rate-limited GET. Raises typed exceptions on transport/server failure."""
        self._acquire_with_retry()
        try:
            response = self._session.get(
                url, params=dict(params) if params else None, timeout=self._timeout
            )
        except cffi_requests.RequestsError as exc:
            raise NetworkError(f"Transport failure fetching {url}: {exc}") from exc
        if 500 <= response.status_code < 600:
            raise ServerError(f"NRC returned HTTP {response.status_code} for {url}")
        return response

    def post(
        self,
        url: str,
        *,
        data: Mapping[str, str],
        allow_redirects: bool = True,
    ) -> cffi_requests.Response:
        """Rate-limited form POST used by the NRC login flow."""
        self._acquire_with_retry()
        try:
            response = self._session.post(
                url,
                data=dict(data),
                timeout=self._timeout,
                allow_redirects=allow_redirects,
            )
        except cffi_requests.RequestsError as exc:
            raise NetworkError(f"Transport failure posting to {url}: {exc}") from exc
        if 500 <= response.status_code < 600:
            raise ServerError(f"NRC returned HTTP {response.status_code} for {url}")
        return response

    def download(self, url: str, dest_path: str) -> None:
        """Download a binary file to ``dest_path`` (counts as one rate-limited request).

        The transfer itself is not throttled mid-stream — only the initiation
        is rate-limited (per ``spec/binding-spec.md`` E4).
        """
        self._acquire_with_retry()
        try:
            response = self._session.get(url, timeout=self._timeout, stream=True)
        except cffi_requests.RequestsError as exc:
            raise NetworkError(f"Transport failure downloading {url}: {exc}") from exc
        if 500 <= response.status_code < 600:
            raise ServerError(f"NRC returned HTTP {response.status_code} for {url}")
        with open(dest_path, "wb") as fh:
            chunks = cast(Iterable[bytes], response.iter_content(chunk_size=65536))
            for chunk in chunks:
                if chunk:
                    fh.write(chunk)
