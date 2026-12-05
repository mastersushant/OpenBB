"""Real-account scope for the PI account widgets (#1494).

The PI account widgets are keyed by ``account_id``. They resolve the owner's
real accounts from the ``Portfolio_Positions`` latest snapshots, the same
store the Portfolio backend's token-gated owners/accounts options read. The
context header drives them through the ``owner`` and ``account`` params (its
household and account scope), so a widget needs no header-specific code.

Scope rules, in order:

* ``owner`` / ``account`` (header-linked): the owner's accounts, optionally
  narrowed to one account.
* ``account_id="household:<owner>"``: the same, addressed directly.
* ``account_id="demo"`` with nothing else: the synthetic demo book, only when
  ``PI_ALLOW_DEMO_ACCOUNT`` is set (the unit tests set it). Otherwise the
  widget reports that no account is selected.
* any other ``account_id``: one account name.

A real scope needs the token-gated backend (``required`` auth mode, never
``loopback-dev``) and, when ``PI_PRINCIPAL_ACCOUNTS`` (or the ``_FILE``
variant) lists the principal's accounts, only those accounts are visible.
An unknown and an unauthorized identifier both answer 403, so a response never
confirms that an identifier exists. Responses never carry an owner or account
name; logs carry counts only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from openbb_portfolio_intel.basket_resolver import (
    BasketNotFoundError,
    ScopeNotAuthorizedError,
    ScopeWeights,
    scope_weights,
)
from openbb_portfolio_intel.widget_backend import _shared
from openbb_portfolio_intel.widget_backend.provenance import (
    DataState,
    mark,
    mark_unavailable,
)

logger = logging.getLogger(__name__)

DEMO_ENV = "PI_ALLOW_DEMO_ACCOUNT"
PRINCIPAL_ENV = "PI_PRINCIPAL_ACCOUNTS"
PRINCIPAL_FILE_ENV = "PI_PRINCIPAL_ACCOUNTS_FILE"
HOUSEHOLD_PREFIX = "household:"
API_URL_ENV = "PI_PORTFOLIO_API_URL"
API_TOKEN_FILE_ENV = "PORTFOLIO_API_TOKEN_FILE"  # noqa: S105  # nosec B105
API_TOKEN_ENV = "PORTFOLIO_API_TOKEN"  # noqa: S105  # nosec B105
API_TIMEOUT_ENV = "PI_PORTFOLIO_API_TIMEOUT"
SOURCE_ENV = "PI_POSITIONS_SOURCE"
DEFAULT_API_TIMEOUT = 10.0
MAX_API_BYTES = 32 * 1024 * 1024
POSITIONS_SOURCE = "portfolio-positions"
# A snapshot older than this many days is reported ``stale``.
STALE_AFTER_DAYS = 7
NOT_SELECTED = (
    "account resolver not wired: no account is selected; "
    "pick a household or account in the header"
)
FORBIDDEN_DETAIL = "account scope not authorized"

_TRUE = {"1", "true", "yes", "on"}
_MAX_NAME = 120


def demo_allowed() -> bool:
    """Whether the synthetic demo account may be served (tests only)."""
    return os.environ.get(DEMO_ENV, "").strip().lower() in _TRUE


def principal_accounts() -> frozenset[str] | None:
    """Return the principal's account names (a host secret), or ``None``.

    ``None`` means no list is configured: every account the positions store
    holds belongs to the one owner this backend serves.
    """
    path = os.environ.get(PRINCIPAL_FILE_ENV, "").strip()
    if path:
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError:
            logger.warning(
                "%s is set but unreadable; failing closed", PRINCIPAL_FILE_ENV
            )
            return frozenset()
    else:
        raw = os.environ.get(PRINCIPAL_ENV, "")
        if not raw.strip():
            return None
    return frozenset(p.strip() for p in re.split(r"[,\n]", raw) if p.strip())


def _api_token() -> str:
    """Return the portfolio-api bearer token (file secret wins), or ``""``."""
    path = os.environ.get(API_TOKEN_FILE_ENV, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            logger.warning("%s is set but unreadable", API_TOKEN_FILE_ENV)
            return ""
    return os.environ.get(API_TOKEN_ENV, "").strip()


def _load_in_process() -> list[dict[str, Any]]:
    """Read the positions store in-process (a test seam, never the default)."""
    # pylint: disable=import-outside-toplevel
    try:
        from openbb_portfolio.data import get_positions_df
    except ImportError as exc:
        raise BasketNotFoundError("the positions store is not installed") from exc
    frame = get_positions_df()
    return [] if frame.empty else frame.to_dict("records")


def _load_from_api() -> list[dict[str, Any]]:
    """Fetch the latest positions from portfolio-api's token-gated route.

    portfolio-intel-ux holds no database credentials; portfolio-api (#1486)
    serves the same rows over the compose network behind a bearer token. Any
    missing setting, timeout, HTTP error or odd payload raises, which the
    resolver turns into "unavailable".
    """
    base = os.environ.get(API_URL_ENV, "").strip().rstrip("/")
    token = _api_token()
    if not base or not token:
        raise RuntimeError("portfolio-api is not configured")
    if not base.lower().startswith(("http://", "https://")):
        raise RuntimeError("portfolio-api url must be http(s)")
    try:
        timeout = float(os.environ.get(API_TIMEOUT_ENV, "") or DEFAULT_API_TIMEOUT)
    except ValueError:
        timeout = DEFAULT_API_TIMEOUT
    req = urllib.request.Request(  # noqa: S310 - scheme checked above
        f"{base}/portfolio/positions",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(  # noqa: S310  # nosec B310
        req, timeout=timeout
    ) as resp:
        if resp.status != 200:
            raise RuntimeError("portfolio-api refused the request")
        payload = json.loads(resp.read(MAX_API_BYTES + 1)[:MAX_API_BYTES])
    if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
        raise RuntimeError("portfolio-api returned an unexpected payload")
    return payload


def load_positions() -> list[dict[str, Any]]:
    """Return the latest ``Portfolio_Positions`` snapshot rows per account.

    Fetched from portfolio-api (``PI_PORTFOLIO_API_URL`` plus the file-mounted
    ``PORTFOLIO_API_TOKEN_FILE`` secret). ``PI_POSITIONS_SOURCE=in-process``
    selects the direct data-layer read, a test seam only. Failures raise;
    callers treat that as unavailable and never fall back to demo data.
    """
    if os.environ.get(SOURCE_ENV, "").strip().lower() == "in-process":
        return _load_in_process()
    return _load_from_api()


def mask_label(name: str, index: int) -> str:
    """Return an option label that shows only the last 4 characters."""
    tail = re.sub(r"[^A-Za-z0-9]", "", name)[-4:]
    return f"Account {index} ····{tail}" if tail else f"Account {index}"


def _rows() -> list[dict[str, Any]]:
    allowed = principal_accounts()
    rows = load_positions()
    if allowed is None:
        return rows
    return [r for r in rows if r.get("account_name") in allowed]


def _require_real_access(request: Request) -> None:
    """Real accounts are served only by the token-gated backend."""
    _shared.require_auth(request)
    if _shared._AUTH_MODE != "required":  # pylint: disable=protected-access
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)


def owner_options(request: Request) -> list[dict[str, str]]:
    """Owners of the authorized accounts, for the widget dropdown."""
    _require_real_access(request)
    owners = sorted({str(r["owner"]) for r in _rows() if r.get("owner")})
    return [{"label": f"Household {i}", "value": o} for i, o in enumerate(owners, 1)]


def account_options(request: Request) -> list[dict[str, str]]:
    """Return authorized account names, masked, plus one household each."""
    _require_real_access(request)
    rows = _rows()
    names = sorted({str(r["account_name"]) for r in rows if r.get("account_name")})
    owners = sorted({str(r["owner"]) for r in rows if r.get("owner")})
    out = [
        {"label": f"Household {i} (all accounts)", "value": f"{HOUSEHOLD_PREFIX}{o}"}
        for i, o in enumerate(owners, 1)
    ]
    out += [{"label": mask_label(n, i), "value": n} for i, n in enumerate(names, 1)]
    return out


@dataclass
class Resolved:
    """What an account widget should serve."""

    demo: bool = False
    weights: ScopeWeights | None = None
    reason: str = NOT_SELECTED

    def mark_real(self, *, state: DataState | None = None, note: str = "") -> None:
        """Record the real data's state: live or stale (by snapshot age)."""
        if self.weights is None:
            raise ValueError("no real scope to mark")
        as_of = self.weights.as_of
        chosen = state or (DataState.STALE if is_stale(as_of) else DataState.LIVE)
        detail = (
            f"latest position snapshot of {self.weights.n_accounts} account(s)"
            + (
                f"; {self.weights.unpriced} row(s) without a value left out"
                if self.weights.unpriced
                else ""
            )
            + (f"; {note}" if note else "")
        )
        mark(chosen, detail, source=POSITIONS_SOURCE, as_of=as_of)

    def mark_none(self, unwired: str = "") -> None:
        """Record that no real data is served for this request.

        ``unwired`` names a feed that is not wired for a real scope; it is the
        reason only once an account is selected (otherwise the selection is
        what is missing).
        """
        mark_unavailable(unwired if unwired and self.weights else self.reason)


def is_stale(as_of: str | None, today: date | None = None) -> bool:
    """Return True when ``as_of`` (ISO date) is unknown or older than the window."""
    if not as_of:
        return True
    try:
        day = datetime.strptime(as_of[:10], "%Y-%m-%d").date()
    except ValueError:
        return True
    return ((today or datetime.now(timezone.utc).date()) - day).days > STALE_AFTER_DAYS


def validate_scope_params(account_id: str, owner: str = "", account: str = "") -> None:
    """Reject malformed scope params before any lookup (400).

    Owner and account names are free text from the positions store (they may
    hold spaces); they are never echoed, so a length and control-character
    check is enough. A plain ``account_id`` keeps the shared identifier rule.
    """
    if account_id.startswith(HOUSEHOLD_PREFIX):
        names = [account_id[len(HOUSEHOLD_PREFIX) :], owner, account]
    elif account.startswith(HOUSEHOLD_PREFIX):
        _shared.validate_account(account_id)
        names = [account[len(HOUSEHOLD_PREFIX) :], owner]
    else:
        _shared.validate_account(account_id)
        names = [owner, account]
    for name in names:
        if len(name) > _MAX_NAME or any(ord(c) < 32 for c in name):
            raise HTTPException(status_code=400, detail="invalid account scope")


def authorize_from_call(*args: object, **kwargs: object) -> None:
    """Chain hook: validate and authorize the scope before any tier runs."""
    request = next((a for a in args if isinstance(a, Request)), None)
    if request is None and isinstance(kwargs.get("request"), Request):
        request = kwargs["request"]  # type: ignore[assignment]
    if request is None:
        raise HTTPException(status_code=500, detail="internal: no request")
    account_id = str(kwargs.get("account_id", "demo"))
    owner = str(kwargs.get("owner", ""))
    account = str(kwargs.get("account", ""))
    validate_scope_params(account_id, owner, account)
    resolve_scope(request, account_id, owner, account)


def resolve_scope(
    request: Request,
    account_id: str = "demo",
    owner: str = "",
    account: str = "",
    *,
    reader: Callable[[], list[dict[str, Any]]] | None = None,
) -> Resolved:
    """Resolve and authorize the request's account scope (cached per request)."""
    cached = getattr(request.state, "pi_scope", None)
    key = (account_id, owner, account)
    if cached is not None and cached[0] == key:
        return cached[1]
    result = _resolve(request, account_id, owner, account, reader)
    request.state.pi_scope = (key, result)
    return result


def _resolve(
    request: Request,
    account_id: str,
    owner: str,
    account: str,
    reader: Callable[[], list[dict[str, Any]]] | None,
) -> Resolved:
    owner = owner.strip()
    account = account.strip()
    if account.startswith(HOUSEHOLD_PREFIX):
        # The household option value is bound to the ``account`` param.
        owner, account = account[len(HOUSEHOLD_PREFIX) :].strip(), ""
    if account_id.startswith(HOUSEHOLD_PREFIX):
        owner = account_id[len(HOUSEHOLD_PREFIX) :].strip()
    elif account_id != "demo" and not (owner or account):
        account = account_id
    if not (owner or account):
        if account_id == "demo" and demo_allowed():
            return Resolved(demo=True)
        return Resolved()
    _require_real_access(request)
    allowed = principal_accounts()
    try:
        rows = reader() if reader is not None else load_positions()
        weights = scope_weights(
            rows,
            owner=owner,
            accounts=frozenset({account}) if account else None,
            allowed_accounts=allowed,
        )
    except ScopeNotAuthorizedError as exc:
        logger.info("account scope refused")
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL) from exc
    except BasketNotFoundError:
        logger.info("account scope has no priced positions")
        return Resolved(reason="the selected accounts have no priced positions")
    except Exception:  # noqa: BLE001 - a store outage must not leak details
        logger.warning("positions store unavailable")
        return Resolved(reason="the positions store is unavailable")
    logger.info(
        "account scope resolved: accounts=%d symbols=%d",
        weights.n_accounts,
        len(weights.weights),
    )
    return Resolved(weights=weights)
