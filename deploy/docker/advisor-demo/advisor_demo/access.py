"""Bearer-token gate and query limits for the advisor demo (PR #1491 F1).

Every route except ``/health`` needs ``Authorization: Bearer <token>``. The
Workspace sends the token itself: seed_workspace.py stores it in the Advisor
Demo connection's headers (widgets.json, apps.json, widget data) and in the
custom agent's headers (agents.json, ``/v1/query``).

Configuration (same shape as the import wizard and the Portfolio API, #1486):

* ``ADVISOR_DEMO_TOKEN_FILE``: path of a file holding the token (a Docker
  secret at ``/run/secrets/advisor_demo_token``). Wins when set.
* ``ADVISOR_DEMO_TOKEN``: the token itself (tests, local runs).
* ``ADVISOR_DEMO_QUERY_PER_MINUTE``: ``/v1/query`` requests per client and
  minute (default 20; one question is usually two requests).
* ``ADVISOR_DEMO_MAX_BODY_BYTES``: largest ``/v1/query`` body (default 2 MiB).

With no token configured, gated routes answer 503 (fail closed). Tokens are
compared in constant time and never logged or echoed.
"""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path

from fastapi import Request

LOG = logging.getLogger("advisor_demo")

TOKEN_ENV = "ADVISOR_DEMO_TOKEN"  # noqa: S105  # nosec B105 - env var name
TOKEN_FILE_ENV = "ADVISOR_DEMO_TOKEN_FILE"  # noqa: S105  # nosec B105
OPEN_PATHS = frozenset({"/health"})
DEFAULT_QUERY_PER_MINUTE = 20
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024


def configured_token() -> str:
    """Return the configured token, or ``""`` (read on every call: rotation)."""
    path = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            LOG.warning("%s is set but the file cannot be read", TOKEN_FILE_ENV)
            return ""
    return os.environ.get(TOKEN_ENV, "").strip()


def check(request: Request) -> int:
    """Return 0 when the request may pass, else the HTTP status to answer."""
    if request.method == "OPTIONS" or request.url.path in OPEN_PATHS:
        return 0
    expected = configured_token()
    if not expected:
        return 503
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    supplied = supplied.strip()
    if scheme.lower() != "bearer" or not supplied:
        return 401
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        return 403
    return 0


def client_key(request: Request) -> str:
    """Return the calling client: the gateway's X-Forwarded-For hop, else the peer.

    Caddy replaces X-Forwarded-For from untrusted clients, so its last entry
    is the browser's address; the plain port is bound to the host's loopback.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.rsplit(",", 1)[-1].strip()
    return request.client.host if request.client else "unknown"


def _int_env(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


def max_body_bytes() -> int:
    """Largest accepted ``/v1/query`` body."""
    return _int_env("ADVISOR_DEMO_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES)


class RateLimiter:
    """Sliding one-minute window per client key (in memory, one process)."""

    def __init__(self, window_seconds: float = 60.0) -> None:
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def limit(self) -> int:
        """Return the requests allowed per window (read from the env every call)."""
        return _int_env("ADVISOR_DEMO_QUERY_PER_MINUTE", DEFAULT_QUERY_PER_MINUTE)

    def allow(self, key: str, now: float | None = None) -> bool:
        """Record one request for ``key``; False when it is over the limit."""
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit():
                return False
            hits.append(now)
            if len(self._hits) > 10_000:  # bound memory: drop idle clients
                for stale in [k for k, v in self._hits.items() if not v]:
                    del self._hits[stale]
            return True

    def reset(self) -> None:
        """Forget every client (tests)."""
        with self._lock:
            self._hits.clear()


QUERY_LIMITER = RateLimiter()
