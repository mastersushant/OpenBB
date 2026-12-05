"""Bearer-token gate for identifier-bearing Portfolio API routes (#1486).

The owners/accounts option lists and the raw holdings routes (positions,
allocation, cost basis, tax summary) expose owner names, account names and
lot-level values. They are served only when the server has a token
configured AND the request carries ``Authorization: Bearer <token>``.

Configuration (same shape as Portfolio Intelligence's
``PI_WIDGET_BACKEND_TOKEN``, plus a file-mounted variant):

* ``PORTFOLIO_API_TOKEN_FILE``: path of a file holding the token (a Docker
  secret mounted at ``/run/secrets/...``). Wins when set.
* ``PORTFOLIO_API_TOKEN``: the token itself.

With neither set (local and dev setups), :func:`authorized` returns ``False``
for every request and the routes keep their privacy-blocked behaviour.
Tokens are compared in constant time and are never logged or echoed.
"""

from __future__ import annotations

import hmac
import logging
import os
from pathlib import Path

from fastapi import HTTPException, Request

LOG = logging.getLogger("openbb_portfolio")

TOKEN_ENV = "PORTFOLIO_API_TOKEN"  # noqa: S105  # nosec B105 - env var name
TOKEN_FILE_ENV = "PORTFOLIO_API_TOKEN_FILE"  # noqa: S105  # nosec B105

UNAUTHORIZED_DETAIL = "Portfolio identifiers require an authorized connection."


def configured_token() -> str:
    """Return the configured token, or ``""`` when none is configured.

    The file variant is read on every call so a rotated secret takes effect
    without a restart. An unreadable file counts as "not configured" for
    serving purposes, which keeps the routes blocked (fail closed).
    """
    path = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            LOG.warning("%s is set but the file cannot be read", TOKEN_FILE_ENV)
            return ""
    return os.environ.get(TOKEN_ENV, "").strip()


def token_gate_enabled() -> bool:
    """Whether a server-side token is configured."""
    return bool(configured_token())


def authorized(request: Request) -> bool:
    """Return True only for a request bearing the configured token.

    Raises 403 when a token is configured and the request lacks it or
    carries a different one. Returns False (no exception) when no token is
    configured, so callers can keep their historical behaviour.
    """
    expected = configured_token()
    if not expected:
        return False
    header = request.headers.get("authorization", "")
    scheme, _, supplied = header.partition(" ")
    supplied = supplied.strip()
    if scheme.lower() != "bearer" or not supplied:
        raise HTTPException(status_code=403, detail=UNAUTHORIZED_DETAIL)
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail=UNAUTHORIZED_DETAIL)
    return True
