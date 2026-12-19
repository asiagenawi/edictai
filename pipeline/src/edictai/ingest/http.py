"""Minimal HTTP plumbing shared by the API clients.

Requests go through a `Transport` callable so tests can substitute a fake and
never touch the network. Error messages never include query strings, because
API keys travel in them.
"""

from __future__ import annotations

import http.client
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import TypeVar

T = TypeVar("T")

USER_AGENT = "edictai-pipeline/0.1 (+https://github.com/asiagenawi/edictai)"

# (url, params, headers) -> response body
Transport = Callable[[str, Mapping[str, str], Mapping[str, str]], bytes]


# Statuses that usually clear on their own: rate limits and server-side trouble.
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class HTTPError(Exception):
    """A failed request, described without its query string.

    `status` is the HTTP status, or None when no response arrived (a refused,
    reset, or timed-out connection, or a body cut off partway). `retryable`
    says whether trying again later could succeed.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        # Seconds the server asked us to wait (a Retry-After header), when it said.
        self.retry_after = retry_after


# The longest wait a Retry-After header may impose before a retry.
MAX_RETRY_AFTER = 600.0


def retry_after(value: str | None) -> float | None:
    """A Retry-After header given in seconds; None for a missing or HTTP-date value."""
    try:
        seconds = float(value) if value is not None else None
    except ValueError:
        return None
    return seconds if seconds is not None and seconds >= 0 else None


def redact(url: str) -> str:
    """The URL without its query string."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def urllib_transport(timeout: float = 120.0) -> Transport:
    def get(url: str, params: Mapping[str, str], headers: Mapping[str, str]) -> bytes:
        full = f"{url}?{urllib.parse.urlencode(params)}" if params else url
        request = urllib.request.Request(full, headers={"User-Agent": USER_AGENT, **headers})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise HTTPError(
                f"HTTP {exc.code} from {redact(url)}",
                status=exc.code,
                retryable=exc.code in RETRYABLE_STATUSES,
                retry_after=retry_after(exc.headers.get("Retry-After") if exc.headers else None),
            ) from None
        except http.client.HTTPException as exc:
            # A body cut off partway (IncompleteRead) or a garbled status line; neither
            # is an OSError. Only the type is reported: some of these messages quote
            # the URL, and with it the query string and any API key.
            reason = type(exc).__name__
            if isinstance(exc, http.client.IncompleteRead):
                reason += f" ({len(exc.partial)} bytes read, {exc.expected} more expected)"
            raise HTTPError(f"request to {redact(url)} failed: {reason}", retryable=True) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise HTTPError(f"request to {redact(url)} failed: {reason}", retryable=True) from None

    return get


class RateLimiter:
    """Spaces calls at least `interval` seconds apart."""

    def __init__(
        self,
        interval: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.interval = interval
        self.clock = clock
        self.sleep = sleep
        self._last: float | None = None

    def wait(self) -> None:
        if self._last is not None:
            remaining = self.interval - (self.clock() - self._last)
            if remaining > 0:
                self.sleep(remaining)
        self._last = self.clock()


def retrying(
    call: Callable[[], T],
    *,
    retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    backoff: float = 30.0,
) -> T:
    """`call()`, tried again after `backoff`, 2 x `backoff`, ... seconds while it raises a
    retryable `HTTPError`; the last error is raised once `retries` are used up. A longer
    wait the server asks for (Retry-After, up to `MAX_RETRY_AFTER`) is honoured."""
    attempt = 0
    while True:
        try:
            return call()
        except HTTPError as exc:
            if attempt >= retries or not exc.retryable:
                raise
            attempt += 1
            wait = backoff * attempt
            if exc.retry_after is not None:
                wait = max(wait, min(exc.retry_after, MAX_RETRY_AFTER))
            sleep(wait)
