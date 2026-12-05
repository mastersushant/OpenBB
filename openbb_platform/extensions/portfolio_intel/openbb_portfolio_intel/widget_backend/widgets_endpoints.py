"""Widget endpoints for portfolio-intel — batch shipped for the P1/P2/P3 backlog.

Every function here is a **thin adapter** that returns Workspace-consumable
JSON matching the ``type`` declared in ``widgets.json``. Real analytics-
module wiring lands per widget in follow-up PRs; each stub is loud about
what's not wired yet (returns marker rows with an explicit ``note``, never
silent empty responses).

Split out of ``main.py`` so the FastAPI app definition stays compact.
The endpoints are registered by importing this module for its side
effects (``main.py`` does that).
"""

# Provider fetchers are imported lazily in request helpers to avoid loading the
# full extension/provider graph during module initialization.
# pylint: disable=import-outside-toplevel,too-many-lines

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, Query, Request
from openbb_core.api.dependency.jobs import get_job_service
from openbb_techtrade.engine.universe import GICS_SECTOR_ETFS
from openbb_techtrade.snapshot.datasets import (
    SURVIVORSHIP_UNCORRECTED,
    techtrade_entity_key,
)
from openbb_techtrade.snapshot.registry import DEFAULT_DATASET_REGISTRY
from openbb_techtrade.snapshot.semantics import build_eod_display
from openbb_techtrade.snapshot.store import (
    SnapshotRow,
    SnapshotStore,
    SqliteSnapshotStore,
    display_db_path,
    get_default_snapshot_store,
)

from openbb_portfolio_intel.basket_resolver import (
    BasketNotFoundError,
    resolve_basket,
)
from openbb_portfolio_intel.providers.probe import TierHealth, probe_tier
from openbb_portfolio_intel.providers.registry import (
    TRACK_A_DEFAULT,
)
from openbb_portfolio_intel.providers.retrofit import with_chain
from openbb_portfolio_intel.widget_backend import (
    account_scope as scope_params,
    provenance as pv,
    scope_analytics,
    techtrade_charts,
    terminal_charts,
)
from openbb_portfolio_intel.widget_backend._app import app
from openbb_portfolio_intel.widget_backend._shared import (
    _SYMBOL_RE,
    account_display,
    require_auth,
    require_live_trading_principal,
    validate_account,
)
from openbb_portfolio_intel.widget_backend.provenance import (
    DataState,
    Provenance,
    mark_unavailable,
    widget,
)
from openbb_portfolio_intel.widget_backend.table_contracts import (
    ALERT_KIND_LABELS,
    CONSENSUS_LABELS,
    EVENT_TYPE_LABELS,
    FORECAST_ROW_LABELS,
    FORECAST_ROW_PATTERNS,
    SMART_MONEY_KIND_LABELS,
    TECHNICAL_ROW_LABELS,
    WHATIF_ROW_LABELS,
    label_rows,
    metric_cards,
    relabel,
)
from openbb_portfolio_intel.widget_backend.terminal_charts import (
    DEMO_BOOK,
    demo_symbol,
    plotly_chart,
    weights_assess,
)

logger = logging.getLogger(__name__)


# Local aliases so the existing function bodies (that call _require_auth
# and _validate_account) keep working without a global rename.
_require_auth = require_auth
_validate_account = validate_account

# Data-state reasons (#1268, #1269): shown after "Demo:" / "Unavailable:".
_BOOK = "synthetic sample book"
_SYMBOL_DEMO = (
    "no live provider answered; these are sample values, not live market data"
)
_PREVIEW = "preview stub; this action is not wired yet"


# ---------------------------------------------------------------------------
# Provider-chain ledger (#1715)
# ---------------------------------------------------------------------------

# Endpoint -> currently-active tier ledger. Populated by @with_chain
# decorators (retrofit); read by provider_health() to render "which tier
# is serving endpoint X". Kept at module scope so decorators applied to
# endpoint functions defined below can reference it lazily.
_TIER_IN_USE: dict[str, str] = {}


def record_tier_used(endpoint: str, tier: str) -> None:
    """Update the tier-in-use ledger.

    Called by the ChainedFetcher wiring after every successful fetch so
    the provider-health widget can render "endpoint X: currently served
    by tier Y". Kept module-level so the retrofit sites are one-liners.

    Also records the tier on the per-request provenance record, which the
    response body and the ``X-PI-Data-*`` headers are both built from, so a
    concurrent request can never relabel this one (#1268, #1269). The shared
    ledger only feeds the provider-health and provenance summary widgets.
    """
    _TIER_IN_USE[endpoint] = tier
    pv.record_tier(tier)


# Human-readable role for each Track A tier — rendered in the provider-health
# table so an analyst reads the fallback *chain order* at a glance (#1976).
# Keys match ``TRACK_A_DEFAULT`` in providers/registry.py.
_TIER_ROLE: dict[str, str] = {
    "fmp_cached": "Primary (cache)",
    "fmp": "Live fallback",
    "cboe": "Public",
    "sec": "Filings",
    "yfinance-snapshot": "Last-resort",
}

# Status → badge glyph for the provider-health table (#1976). Kept as text
# (not HTML) so it renders identically in the offline viewer and Workspace.
_STATUS_BADGE: dict[str, str] = {
    "healthy": "🟢",
    "degraded": "🟡",
    "down": "🔴",
    "unknown": "⚪",
}


def _validate_symbol(symbol: str) -> str:
    """Return uppercased ticker or raise 400."""
    sym = symbol.strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise HTTPException(status_code=400, detail="symbol invalid")
    return sym


# ---------------------------------------------------------------------------
# @with_chain security hooks (#1715 review)
# ---------------------------------------------------------------------------
#
# These run in the wrapper BEFORE any tier is dispatched, so the auth &
# input-validation posture holds identically whether a live tier or the
# stub-body eventually serves the response. Without them, a wired tier
# would bypass the ``_require_auth(request)`` and ``_validate_symbol()``
# calls that live inside the stub body.


def _find_request(args: tuple, kwargs: dict) -> Request | None:
    """Locate the FastAPI Request instance regardless of call style."""
    for a in args:
        if isinstance(a, Request):
            return a
    val = kwargs.get("request")
    return val if isinstance(val, Request) else None


def _require_auth_from_call(*args: object, **kwargs: object) -> None:
    """Wrapper-hook that pulls ``request`` out of the endpoint args."""
    req = _find_request(args, kwargs)
    if req is None:
        raise HTTPException(
            status_code=500, detail="internal: request not passed to auth hook"
        )
    require_auth(req)


def _validate_symbol_from_call(
    *_args: object, symbol: str = "AAPL", **_kwargs: object
) -> None:
    """Wrapper-hook that validates the ``symbol=`` param before dispatch."""
    _validate_symbol(symbol)


def _validate_account_from_call(
    *_args: object, account_id: str = "demo", **_kwargs: object
) -> None:
    """Wrapper-hook that validates the ``account_id=`` param before dispatch."""
    _validate_account(account_id)


_scope_validate = scope_params.authorize_from_call


def _account_kwargs(
    *_args: object, account_id: str = "demo", **_kwargs: object
) -> dict:
    """Extract ``account_id`` for ChainedFetcher kwargs."""
    return {"account_id": account_id}


def _symbol_kwargs(*_args: object, symbol: str = "AAPL", **_kwargs: object) -> dict:
    """Forward the *normalized* ``symbol`` to a symbol-only tier call.

    The default ``kwargs_from`` forwards the raw ``symbol``; a live tier must
    receive the same normalized ticker (strip + upper) the stub body would
    use, otherwise a valid-but-unnormalized input like ``" aapl "`` reaches
    the provider verbatim, returns empty, and silently falls through the chain
    to the demo stub — fabricated data masquerading as live (PR #1899 review).
    """
    return {"symbol": _validate_symbol(symbol)}


def _price_history_kwargs(
    *_args: object,
    symbol: str = "AAPL",
    chart_type: str = "line",
    range_: str = "6M",
    **_kwargs: object,
) -> dict:
    """Extract ``symbol`` + ``chart_type`` + ``range`` for the tier call.

    The default ``kwargs_from`` forwards only ``symbol``; price-history's
    live tier needs ``chart_type`` (to shape line vs candle rows) and
    ``range`` (to slice the display window) too.

    ``range`` is forwarded to the *tier wrapper* (``_price_history_fmp_cached``),
    NOT to the underlying ``fmp_cached`` fetcher — the fetcher still receives
    only ``symbol`` and the wrapper slices the returned series locally. This
    keeps the provider call signature untouched while making the range control
    functional in live mode (#1950).

    The symbol is normalized via ``_validate_symbol`` (strip + upper) so the
    live ``fmp_cached`` tier queries the *same* ticker the stub body would
    (which re-normalizes at ``sym = symbol.strip().upper()``). Forwarding the
    raw symbol would let ``" aapl "`` reach the provider verbatim, get an
    empty result, and silently fall through the chain to the demo stub —
    fabricated data masquerading as live prices (code-review PR #1899).
    """
    return {
        "symbol": _validate_symbol(symbol),
        "chart_type": chart_type,
        "range_": range_,
    }


def _validate_price_history_from_call(
    *_args: object,
    symbol: str = "AAPL",
    chart_type: str = "line",
    range_: str = "6M",
    **_kwargs: object,
) -> None:
    """Validate ``symbol``, ``chart_type`` AND ``range`` before any dispatch.

    All checks MUST run in this pre-dispatch hook (not only in the stub
    body): once a live tier serves the request the stub body is bypassed,
    so validation living only there would let an invalid ``chart_type`` or
    ``range`` reach the shaper and silently return wrong rows (the #1898
    bug). The ``_ALLOWED_CHART_TYPES`` / ``_ALLOWED_RANGES`` globals are
    resolved at call time.

    ``range_`` is bound from the ``range`` query param via the endpoint's
    ``Query(alias="range")`` — FastAPI passes it through ``**fn_kwargs`` to
    this hook under the Python name ``range_``.
    """
    _validate_symbol(symbol)
    if chart_type not in _ALLOWED_CHART_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"chart_type must be one of {_ALLOWED_CHART_TYPES}; "
                f"got {chart_type!r}. Use ``line`` or ``candle``."
            ),
        )
    if range_ not in _ALLOWED_RANGES:
        raise HTTPException(
            status_code=400,
            detail=(f"range must be one of {_ALLOWED_RANGES}; got {range_!r}."),
        )


# ---------------------------------------------------------------------------
# X-Ray widgets (#529, #530)
# ---------------------------------------------------------------------------


@app.get("/pi/xray/country")
@plotly_chart(
    terminal_charts.xray_country_figure, demo=DEMO_BOOK, assess=weights_assess("weight")
)
@with_chain(
    endpoint="pi/xray/country",
    family="xray/country",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_scope_validate,
)
def xray_country(
    request: Request, account_id: str = "demo", owner: str = "", account: str = ""
) -> list[dict[str, float | str]]:
    """Country-weight rows for the effective book (post ETF look-through)."""
    _require_auth(request)
    scope_params.validate_scope_params(account_id, owner, account)
    scope = scope_params.resolve_scope(request, account_id, owner, account)
    if scope.weights is not None:
        grouped = scope_analytics.group_weights(
            scope.weights, "country", "country", scope_analytics.default_profile
        )
        scope.mark_real(
            state=DataState.PARTIAL if grouped.unclassified else None,
            note=(
                f"{grouped.unclassified:.1%} of the book has no country"
                if grouped.unclassified
                else ""
            ),
        )
        return grouped.rows
    if scope.demo:
        return [
            {"country": "United States", "weight": 0.72},
            {"country": "China", "weight": 0.08},
            {"country": "Japan", "weight": 0.05},
            {"country": "United Kingdom", "weight": 0.04},
            {"country": "Germany", "weight": 0.03},
            {"country": "Other", "weight": 0.08},
        ]
    scope.mark_none()
    return [{"country": "(no data — account resolver not wired)", "weight": 0.0}]


@app.get("/pi/lookthrough/top25")
@widget("table", demo=_BOOK)
@with_chain(
    endpoint="pi/lookthrough/top25",
    family="lookthrough/top25",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_scope_validate,
)
def lookthrough_top25(
    request: Request, account_id: str = "demo", owner: str = "", account: str = ""
) -> list[dict[str, float | str]]:
    """Effective top-25 holdings after ETF look-through (#530)."""
    _require_auth(request)
    scope_params.validate_scope_params(account_id, owner, account)
    scope = scope_params.resolve_scope(request, account_id, owner, account)
    if scope.weights is not None:
        scope.mark_real(note="direct holdings; fund look-through is not applied")
        return scope_analytics.top_holdings(scope.weights)
    if scope.demo:
        demo = [
            ("AAPL", "Apple Inc.", 0.078),
            ("MSFT", "Microsoft Corp.", 0.071),
            ("NVDA", "NVIDIA Corp.", 0.063),
            ("AMZN", "Amazon.com Inc.", 0.041),
            ("GOOGL", "Alphabet Inc. Class A", 0.033),
            ("META", "Meta Platforms Inc.", 0.028),
            ("TSLA", "Tesla Inc.", 0.024),
            ("BRK.B", "Berkshire Hathaway B", 0.021),
            ("JPM", "JPMorgan Chase & Co.", 0.018),
            ("LLY", "Eli Lilly & Co.", 0.017),
            ("V", "Visa Inc.", 0.016),
            ("UNH", "UnitedHealth Group", 0.015),
            ("XOM", "Exxon Mobil Corp.", 0.014),
            ("MA", "Mastercard Inc.", 0.013),
            ("PG", "Procter & Gamble", 0.012),
            ("JNJ", "Johnson & Johnson", 0.011),
            ("HD", "Home Depot Inc.", 0.010),
            ("COST", "Costco Wholesale", 0.010),
            ("ABBV", "AbbVie Inc.", 0.009),
            ("BAC", "Bank of America", 0.009),
            ("AVGO", "Broadcom Inc.", 0.009),
            ("KO", "Coca-Cola Co.", 0.008),
            ("PEP", "PepsiCo Inc.", 0.008),
            ("MRK", "Merck & Co.", 0.008),
            ("CVX", "Chevron Corp.", 0.007),
        ]
        return [
            {"symbol": s, "name": n, "effective_weight": w, "rank": i + 1}
            for i, (s, n, w) in enumerate(demo)
        ]
    scope.mark_none()
    return [
        {
            "symbol": "(no-data)",
            "name": "account resolver not wired",
            "effective_weight": 0.0,
            "rank": 1,
        }
    ]


_UNWIRED = "account resolver not wired for this account"


@app.get("/pi/options/get_owners", include_in_schema=False)
def options_owners(request: Request) -> list[dict[str, str]]:
    """Owner options for the PI account widgets (token-gated, labels masked)."""
    return scope_params.owner_options(request)


@app.get("/pi/options/get_accounts", include_in_schema=False)
def options_accounts(request: Request) -> list[dict[str, str]]:
    """Account options: a household entry and masked accounts (token-gated)."""
    return scope_params.account_options(request)


@app.get("/pi/concentration")
@widget("metric", demo=_BOOK)
@with_chain(
    endpoint="pi/concentration",
    family="concentration",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_scope_validate,
)
def concentration(
    request: Request, account_id: str = "demo", owner: str = "", account: str = ""
) -> list[dict[str, float | str]]:
    """Herfindahl-Hirschman concentration index for the effective book (#530).

    Workspace metric cards (#1268): ``[{label, value}]`` plus a data-state card.
    """
    _require_auth(request)
    scope_params.validate_scope_params(account_id, owner, account)
    scope = scope_params.resolve_scope(request, account_id, owner, account)
    if scope.weights is not None:
        scope.mark_real()
        return metric_cards(
            [("Concentration (HHI)", round(scope_analytics.hhi(scope.weights), 4))],
            available=True,
        )
    if scope.demo:
        weights = [
            0.078,
            0.071,
            0.063,
            0.041,
            0.033,
            0.028,
            0.024,
            0.021,
            0.018,
            0.017,
            0.016,
            0.015,
            0.014,
            0.013,
            0.012,
            0.011,
            0.010,
            0.010,
            0.009,
            0.009,
            0.009,
            0.008,
            0.008,
            0.008,
            0.007,
            0.464,
        ]
        hhi = sum(w * w for w in weights)
        return metric_cards([("Concentration (HHI)", round(hhi, 4))], available=True)
    scope.mark_none()
    return metric_cards([("Concentration (HHI)", 0.0)], available=False)


# ---------------------------------------------------------------------------
# Event Calendar (#531)
# ---------------------------------------------------------------------------


@app.get("/pi/events/calendar")
@widget("table", demo=_BOOK)
@relabel("type", EVENT_TYPE_LABELS)
@with_chain(
    endpoint="pi/events/calendar",
    family="events/calendar",
    record_tier_used=record_tier_used,
    kwargs_from=lambda *_a, account_id="demo", horizon_days="14", **_k: {
        "account_id": account_id,
        "horizon_days": horizon_days,
    },
    require_auth=_require_auth_from_call,
    validate_kwargs=_scope_validate,
)
def events_calendar(
    request: Request,
    account_id: str = "demo",
    horizon_days: str = "14",
    owner: str = "",
    account: str = "",
) -> list[dict[str, str]]:
    """Upcoming earnings + ex-div + 8-K for held symbols."""
    _require_auth(request)
    scope_params.validate_scope_params(account_id, owner, account)
    scope = scope_params.resolve_scope(request, account_id, owner, account)
    try:
        days = int(horizon_days)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="horizon_days not int") from exc
    if not 1 <= days <= 365:
        raise HTTPException(status_code=400, detail="horizon_days out of range")
    if scope.demo:
        return [
            {
                "symbol": "AAPL",
                "type": "earnings",
                "date": "2026-07-25",
                "detail": "Q3 2026",
            },
            {
                "symbol": "MSFT",
                "type": "earnings",
                "date": "2026-07-30",
                "detail": "FY26 Q4",
            },
            {
                "symbol": "AAPL",
                "type": "ex_dividend",
                "date": "2026-08-08",
                "detail": "$0.24/sh",
            },
            {
                "symbol": "NVDA",
                "type": "form_8k",
                "date": "2026-07-22",
                "detail": "Item 7.01",
            },
            {
                "symbol": "META",
                "type": "earnings",
                "date": "2026-07-24",
                "detail": "Q2 2026",
            },
        ]
    scope.mark_none(unwired="the event feed for held symbols is not wired yet")
    return [
        {
            "symbol": "(no-data)",
            "type": "info",
            "date": "",
            "detail": "account resolver not wired",
        }
    ]


# ---------------------------------------------------------------------------
# Smart-Money ribbon (#532)
# ---------------------------------------------------------------------------


@app.get("/pi/smart-money/ribbon")
@widget("table", demo=_BOOK)
@relabel("kind", SMART_MONEY_KIND_LABELS)
@with_chain(
    endpoint="pi/smart-money/ribbon",
    family="smart-money/ribbon",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_account_from_call,
)
def smart_money_ribbon(
    request: Request, account_id: str = "demo"
) -> list[dict[str, str | float]]:
    """Recent notable insider + institutional moves in held names."""
    _require_auth(request)
    _validate_account(account_id)
    if account_id == "demo":
        return [
            {
                "symbol": "NVDA",
                "kind": "insider_buy",
                "actor": "CFO",
                "value_usd": 2_400_000,
                "date": "2026-07-18",
            },
            {
                "symbol": "AAPL",
                "kind": "13F_increase",
                "actor": "Berkshire Hathaway",
                "value_usd": 180_000_000,
                "date": "2026-07-15",
            },
            {
                "symbol": "TSLA",
                "kind": "insider_sell",
                "actor": "Director",
                "value_usd": 1_100_000,
                "date": "2026-07-17",
            },
        ]
    mark_unavailable(_UNWIRED)
    return [
        {
            "symbol": "(no-data)",
            "kind": "info",
            "actor": "",
            "value_usd": 0.0,
            "date": "",
        }
    ]


# ---------------------------------------------------------------------------
# Risk Dashboard (#533)
# ---------------------------------------------------------------------------


@app.get("/pi/risk/dashboard")
@widget("metric", demo=_BOOK)
@with_chain(
    endpoint="pi/risk/dashboard",
    family="risk/dashboard",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_scope_validate,
)
def risk_dashboard(
    request: Request, account_id: str = "demo", owner: str = "", account: str = ""
) -> list[dict[str, float | str]]:
    """Risk metric cards for the paper account (percentage points + beta)."""
    _require_auth(request)
    scope_params.validate_scope_params(account_id, owner, account)
    scope = scope_params.resolve_scope(request, account_id, owner, account)
    if scope.weights is not None:
        result = scope_analytics.risk(scope.weights, scope_analytics.default_history)
        if result is None:
            scope.reason = "too little price history to compute risk"
            scope.mark_none()
            return metric_cards(
                [("Annualized Volatility (%)", "unavailable")], available=False
            )
        scope.mark_real(
            state=DataState.PARTIAL if result.coverage < 0.995 else None,
            note=f"computed on the largest holdings ({result.coverage:.0%} of the book)",
        )
        beta = "unavailable" if result.beta_spy is None else round(result.beta_spy, 2)
        return metric_cards(
            [
                ("Annualized Volatility (%)", round(result.vol_annualized_pct, 2)),
                ("1-Day 95% VaR (%)", round(result.var_95_1d_pct, 2)),
                ("Beta vs SPY", beta),
            ],
            available=True,
        )
    vol_annualized, var_95_1d, beta_spy = 0.184, -0.021, 1.08
    values: list[tuple[str, float | str]] = [
        ("Annualized Volatility (%)", round(vol_annualized * 100, 2)),
        ("1-Day 95% VaR (%)", round(var_95_1d * 100, 2)),
        ("Beta vs SPY", beta_spy),
    ]
    if scope.demo:
        return metric_cards(values, available=True)
    scope.mark_none()
    return metric_cards(values, available=False)


@app.get("/pi/risk/vol")
@plotly_chart(terminal_charts.risk_vol_figure, demo=DEMO_BOOK)
@with_chain(
    endpoint="pi/risk/vol",
    family="risk/vol",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_scope_validate,
)
def risk_vol(
    request: Request, account_id: str = "demo", owner: str = "", account: str = ""
) -> list[dict[str, float | str]]:
    """Return rolling 20d / 60d realized volatility in percentage points."""
    _require_auth(request)
    scope_params.validate_scope_params(account_id, owner, account)
    scope = scope_params.resolve_scope(request, account_id, owner, account)
    if scope.weights is not None:
        result = scope_analytics.risk(scope.weights, scope_analytics.default_history)
        if result is None or not result.vol_series:
            scope.reason = "too little price history to compute volatility"
            scope.mark_none()
            return [{"date": "", "vol_20d": 0.0, "vol_60d": 0.0}]
        scope.mark_real(
            state=DataState.PARTIAL if result.coverage < 0.995 else None,
            note=f"computed on the largest holdings ({result.coverage:.0%} of the book)",
        )
        return result.vol_series
    if scope.demo:
        return [
            {
                "date": f"2026-06-{d:02d}",
                "vol_20d": round((0.16 + 0.02 * ((d % 5) - 2) / 3) * 100, 2),
                "vol_60d": round((0.18 + 0.01 * ((d % 7) - 3) / 3) * 100, 2),
            }
            for d in range(1, 31)
        ]
    scope.mark_none()
    return [{"date": "", "vol_20d": 0.0, "vol_60d": 0.0}]


# ---------------------------------------------------------------------------
# Paper Trading widgets (#549, #550, #551, #555)
# ---------------------------------------------------------------------------


@app.get("/pi/paper/ticket")
@widget("markdown", demo=_PREVIEW)
def paper_ticket(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    request: Request,
    account_id: str = "demo",
    symbol: str = "AAPL",
    side: str = "buy",
    quantity: str = "100",
    confirm: str = "false",
) -> str:
    """Paper order ticket: a preview only; it never places or records an order.

    ``confirm=true`` confirms the preview (state ``not_submitted``) and says
    that no order was placed (#1271). Paper orders are submitted only
    through the gated ``POST /tt/execute/write-batch``.
    """
    _require_auth(request)
    _validate_account(account_id)
    sym = symbol.strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise HTTPException(status_code=400, detail="symbol invalid")
    if side not in {"buy", "sell"}:
        raise HTTPException(status_code=400, detail="side must be buy or sell")
    try:
        qty = int(quantity)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="quantity not int") from exc
    if qty <= 0:
        raise HTTPException(status_code=400, detail="quantity must be positive")
    # #1271: nothing is written here, so the ticket never claims a commit.
    confirmed = confirm.lower() == "true"
    state = "not_submitted" if confirmed else "preview"
    title = "PREVIEW CONFIRMED" if confirmed else "PREVIEW"
    tail = (
        "> Preview confirmed. No order placed. Paper orders are submitted "
        "only through `POST /tt/execute/write-batch` (requires "
        "`PI_ALLOW_T5_EXECUTE=true`, `verdict=PASS` and `confirm=yes`)."
        if confirmed
        else "> Preview only. No order placed. `confirm=true` confirms the "
        "preview; it does not submit an order."
    )
    return (
        f"## Paper Order — {title}\n\n"
        f"**Ticket state:** `{state}`\n\n"
        f"- **Account:** {account_display(account_id)}\n"
        f"- **Side:** {side.upper()}\n"
        f"- **Symbol:** `{sym}`\n"
        f"- **Quantity:** {qty}\n\n"
        f"{tail}"
    )


@app.get("/pi/paper/blotter")
@widget("table", demo=_BOOK)
@with_chain(
    endpoint="pi/paper/blotter",
    family="paper/blotter",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_account_from_call,
)
def paper_blotter(
    request: Request, account_id: str = "demo"
) -> list[dict[str, str | float | int]]:
    """Recent paper orders + status."""
    _require_auth(request)
    _validate_account(account_id)
    if account_id == "demo":
        return [
            {
                "time": "2026-07-20T14:30:00Z",
                "symbol": "AAPL",
                "side": "BUY",
                "qty": 100,
                "status": "FILLED",
                "avg_price": 227.45,
            },
            {
                "time": "2026-07-19T15:02:00Z",
                "symbol": "NVDA",
                "side": "BUY",
                "qty": 50,
                "status": "FILLED",
                "avg_price": 118.20,
            },
            {
                "time": "2026-07-18T13:45:00Z",
                "symbol": "TSLA",
                "side": "SELL",
                "qty": 25,
                "status": "FILLED",
                "avg_price": 244.10,
            },
        ]
    mark_unavailable(_UNWIRED)
    return [
        {
            "time": "",
            "symbol": "(no-data)",
            "side": "",
            "qty": 0,
            "status": "not wired",
            "avg_price": 0.0,
        }
    ]


@app.get("/pi/paper/performance")
@plotly_chart(terminal_charts.paper_performance_figure, demo=DEMO_BOOK)
@with_chain(
    endpoint="pi/paper/performance",
    family="paper/performance",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_account_from_call,
)
def paper_performance(
    request: Request, account_id: str = "demo"
) -> list[dict[str, str | float]]:
    """Equity curve (records list for a raw chart)."""
    _require_auth(request)
    _validate_account(account_id)
    if account_id == "demo":
        return [
            {
                "date": f"2026-06-{d:02d}",
                "equity": 100_000 * (1 + 0.001 * d + 0.0008 * ((d % 5) - 2)),
            }
            for d in range(1, 31)
        ]
    mark_unavailable(_UNWIRED)
    return [{"date": "", "equity": 0.0}]


@app.get("/pi/paper/perf-kpis")
@widget("metric", demo=f"{_BOOK}, 30 trading days")
@with_chain(
    endpoint="pi/paper/perf-kpis",
    family="paper/perf-kpis",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_account_from_call,
)
def paper_perf_kpis(
    request: Request, account_id: str = "demo"
) -> list[dict[str, float | str]]:
    """Total return, Sharpe, max drawdown as Workspace metric cards."""
    _require_auth(request)
    _validate_account(account_id)
    values: list[tuple[str, float | str]] = [
        ("Total Return (%)", 3.24),
        ("Annualized Sharpe Ratio", 1.42),
        ("Maximum Drawdown (%)", -1.87),
    ]
    if account_id == "demo":
        return metric_cards(values, available=True)
    mark_unavailable(_UNWIRED)
    return metric_cards(values, available=False)


# ---------------------------------------------------------------------------
# What-If structured diff card (#552)
# ---------------------------------------------------------------------------


@app.get("/pi/whatif/card")
@widget("table", demo=_PREVIEW)
@relabel("metric", WHATIF_ROW_LABELS)
@with_chain(
    endpoint="pi/whatif/card",
    family="whatif/card",
    record_tier_used=record_tier_used,
    kwargs_from=lambda *_a, symbol="AAPL", delta_shares="100", **_k: {
        "symbol": symbol,
        "delta_shares": delta_shares,
    },
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
)
def whatif_card(
    request: Request, symbol: str = "AAPL", delta_shares: str = "100"
) -> list[dict[str, float | str]]:
    """Structured before/after diff for the What-If trade."""
    _require_auth(request)
    sym = symbol.strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise HTTPException(status_code=400, detail="symbol invalid")
    try:
        delta = int(delta_shares)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="delta_shares not int") from exc
    return [
        {
            "metric": "symbol_weight_%",
            "before": 4.8,
            "after": 4.8 + 0.001 * delta,
            "delta": 0.001 * delta,
        },
        {
            "metric": "sector_weight_%",
            "before": 37.2,
            "after": 37.2 + 0.001 * delta,
            "delta": 0.001 * delta,
        },
        {
            "metric": "cash_%",
            "before": 5.0,
            "after": 5.0 - 0.001 * delta,
            "delta": -0.001 * delta,
        },
        {
            "metric": "beta_spy",
            "before": 1.08,
            "after": 1.08 + 0.0002 * delta,
            "delta": 0.0002 * delta,
        },
    ]


# ---------------------------------------------------------------------------
# P3 widgets — News, Sentiment, Alerts, Backtest (#575, #576, #577)
# ---------------------------------------------------------------------------


@app.get("/pi/news")
@widget("table", demo=_BOOK)
@with_chain(
    endpoint="pi/news",
    family="news",
    record_tier_used=record_tier_used,
    kwargs_from=lambda *_a, account_id="demo", horizon_days="7", **_k: {
        "account_id": account_id,
        "horizon_days": horizon_days,
    },
    require_auth=_require_auth_from_call,
    validate_kwargs=_scope_validate,
)
def pi_news(
    request: Request,
    account_id: str = "demo",
    horizon_days: str = "7",
    owner: str = "",
    account: str = "",
) -> list[dict[str, str]]:
    """Recent news for held symbols."""
    _require_auth(request)
    scope_params.validate_scope_params(account_id, owner, account)
    scope = scope_params.resolve_scope(request, account_id, owner, account)
    try:
        days = int(horizon_days)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="horizon_days not int") from exc
    if not 1 <= days <= 90:
        raise HTTPException(status_code=400, detail="horizon_days out of range")
    if scope.demo:
        return [
            {
                "symbol": "AAPL",
                "when": "2026-07-19",
                "title": "Apple beats Q3 EPS; services growth accelerates",
                "severity": "material",
            },
            {
                "symbol": "NVDA",
                "when": "2026-07-18",
                "title": "NVIDIA announces new datacenter GPU",
                "severity": "material",
            },
            {
                "symbol": "MSFT",
                "when": "2026-07-17",
                "title": "Microsoft raises Azure guidance",
                "severity": "material",
            },
        ]
    scope.mark_none(unwired="the news feed for held symbols is not wired yet")
    return [
        {
            "symbol": "(no-data)",
            "when": "",
            "title": "account resolver not wired",
            "severity": "info",
        }
    ]


@app.get("/pi/sentiment")
@widget("metric", demo="synthetic sample, 7-day window")
@with_chain(
    endpoint="pi/sentiment",
    family="sentiment",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_account_from_call,
)
def pi_sentiment(
    request: Request, account_id: str = "demo"
) -> list[dict[str, float | str]]:
    """Aggregate sentiment score across recent held-symbol news (metric cards)."""
    _require_auth(request)
    _validate_account(account_id)
    values: list[tuple[str, float | str]] = [("News Sentiment Score (-1 to +1)", 0.62)]
    if account_id == "demo":
        return metric_cards(values, available=True)
    mark_unavailable(_UNWIRED)
    return metric_cards(values, available=False)


@app.get("/pi/alerts")
@widget("table", demo=_BOOK)
@relabel("kind", ALERT_KIND_LABELS)
@with_chain(
    endpoint="pi/alerts",
    family="alerts",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_scope_validate,
)
def pi_alerts(
    request: Request, account_id: str = "demo", owner: str = "", account: str = ""
) -> list[dict[str, str]]:
    """Active alerts for the paper account."""
    _require_auth(request)
    scope_params.validate_scope_params(account_id, owner, account)
    scope = scope_params.resolve_scope(request, account_id, owner, account)
    if scope.demo:
        return [
            {
                "severity": "warning",
                "kind": "form_8k_for_held",
                "symbol": "NVDA",
                "detail": "8-K Item 7.01 filed 2026-07-22",
            },
            {
                "severity": "info",
                "kind": "earnings_upcoming",
                "symbol": "AAPL",
                "detail": "Earnings 2026-07-25",
            },
            {
                "severity": "critical",
                "kind": "news_material",
                "symbol": "TSLA",
                "detail": "Recall notice",
            },
        ]
    scope.mark_none(unwired="alerts for held symbols are not wired yet")
    return [
        {
            "severity": "info",
            "kind": "wiring",
            "symbol": "(no-data)",
            "detail": "account resolver not wired",
        }
    ]


@app.get("/pi/backtest/oneclick")
@widget("markdown", demo=_PREVIEW)
@with_chain(
    endpoint="pi/backtest/oneclick",
    family="backtest/oneclick",
    record_tier_used=record_tier_used,
    kwargs_from=_account_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_account_from_call,
)
def pi_backtest_oneclick(request: Request, account_id: str = "demo") -> str:
    """Kick off a walk-forward backtest (stub)."""
    _require_auth(request)
    _validate_account(account_id)
    return (
        "## Backtest — kicked off\n\n"
        f"- **Account:** {account_display(account_id)}\n"
        "- **Status:** queued (stub — full wiring to `openbb_backtest.run` pending)\n\n"
        "> Preview stub: real button hands off the paper book's rules to "
        "`openbb-backtest` for a walk-forward run."
    )


# ---------------------------------------------------------------------------
# Equity Profile section widgets 990 through 996
# ---------------------------------------------------------------------------


@app.get("/pi/equity/header")
@widget("markdown", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/header",
    family="equity/header",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_header(request: Request, symbol: str = "AAPL") -> str:
    """Equity Profile section 1 — header + live price ticker (markdown)."""
    _require_auth(request)
    sym = _validate_symbol(symbol)
    return (
        f"## {sym}\n\n"
        f"- **Exchange:** NASDAQ (stub)\n"
        f"- **Sector / Industry:** Technology / Consumer Electronics (stub)\n"
        f"- **Price:** $228.14 (stub)\n"
        f"- **Day Change:** +1.23 (+0.54%) (stub)\n"
        f"- **Live Price:** $228.14 (+1.23, +0.54%) — last update stub\n"
        f"- **Overnight (BOATS):** $228.20 (+0.06)\n\n"
        "> Preview stub — real wiring calls obb.equity.profile(symbol) plus "
        "obb.equity.price.quote(symbol) plus obb.equity.price.aftermarket_quote(symbol)."
    )


@app.get("/pi/equity/key-stats")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/key-stats",
    family="equity/key-stats",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_key_stats(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Equity Profile section 2 — key stats grid (table).

    The no-tier fallback preserves the live tier's ``metric``/``value`` row
    schema, but not its complete metric set. The no-tier fallback intentionally
    omits Shares Float and Forward P/E because both require provider data. The
    live ``fmp_cached`` tier emits them only when share-statistics and quote/EPS
    sources are available. Short Interest, Insider Ownership, Revenue/Net
    Income FY, 30d average volume, and Next Earnings also remain absent rather
    than being represented by canned values (area:fmp-cached-gap #1959).
    """
    _require_auth(request)
    sym = _validate_symbol(symbol)
    return [
        {"metric": "Market Cap", "value": "$3.47T"},
        {"metric": "P/E (TTM)", "value": 32.1},
        {"metric": "EV/EBITDA", "value": 24.8},
        {"metric": "P/S (TTM)", "value": 8.7},
        {"metric": "EPS (TTM)", "value": 6.51},
        {"metric": "Beta", "value": 1.20},
        {"metric": "Dividend Yield", "value": "0.42%"},
        {"metric": "Volume", "value": "48M"},
        {"metric": "52-Week High", "value": 260.1},
        {"metric": "52-Week Low", "value": 164.08},
        {"metric": "Symbol", "value": sym},
    ]


@app.get("/pi/equity/financials")
@plotly_chart(terminal_charts.equity_financials_figure, demo=demo_symbol)
@with_chain(
    endpoint="pi/equity/financials",
    family="equity/financials",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_financials(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, float | str]]:
    """Equity Profile section 3 — 5-yr financials (chart raw).

    Live-served from ``fmp_cached`` via the ``equity/financials`` tier call
    (#1955): fetches annual income statements and shapes each period to
    ``{year, revenue_b, net_income_b, net_margin_pct}``. This stub body is the
    loud fallback when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    years = [2021, 2022, 2023, 2024, 2025]
    revs = [365.8, 394.3, 383.3, 391.0, 400.5]
    nis = [94.7, 99.8, 97.0, 93.0, 102.3]
    return [
        {
            "year": y,
            "revenue_b": r,
            "net_income_b": n,
            "net_margin_pct": round(n / r * 100, 2),
        }
        for y, r, n in zip(years, revs, nis)
    ]


@app.get("/pi/equity/technicals")
@widget("table", demo=_SYMBOL_DEMO)
@relabel("metric", TECHNICAL_ROW_LABELS)
@with_chain(
    endpoint="pi/equity/technicals",
    family="equity/technicals",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
)
def equity_technicals(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Equity Profile section 4 — consensus + pivot matrix (table). IV blocked on gap 999."""
    _require_auth(request)
    _validate_symbol(symbol)
    high, low, close = 230.5, 226.2, 228.14
    p = (high + low + close) / 3
    r1, s1 = 2 * p - low, 2 * p - high
    r2, s2 = p + (high - low), p - (high - low)
    r3, s3 = high + 2 * (p - low), low - 2 * (high - p)
    return [
        {"metric": "Consensus", "value": "BUY", "note": "24 analysts"},
        {"metric": "R3 (Classic)", "value": round(r3, 2), "note": ""},
        {"metric": "R2 (Classic)", "value": round(r2, 2), "note": ""},
        {"metric": "R1 (Classic)", "value": round(r1, 2), "note": ""},
        {"metric": "P (Classic)", "value": round(p, 2), "note": "pivot"},
        {"metric": "S1 (Classic)", "value": round(s1, 2), "note": ""},
        {"metric": "S2 (Classic)", "value": round(s2, 2), "note": ""},
        {"metric": "S3 (Classic)", "value": round(s3, 2), "note": ""},
        {"metric": "ATM IV term structure", "value": "BLOCKED", "note": "gap 999"},
    ]


def _provider_date(value: object) -> date | None:
    """Normalize a provider date value without inventing a calendar period."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _latest_issuer_fiscal_period_and_release_date(
    symbol: str,
) -> tuple[date, date] | None:
    """Return ``(fiscal_period_end, earnings_release_date)`` from FMP data.

    Historical EPS supplies the provider earnings-release dates; the quarterly
    income statement supplies the issuer's actual fiscal period ends. Selecting
    the latest period that ends on or before the latest release avoids assuming
    calendar-quarter dates for issuers such as AAPL.
    """
    try:
        from openbb_portfolio_intel.widget_backend.tier_calls import (
            _fetch_earnings_rows,
            _fetch_statement,
        )

        release_dates = [
            release_date
            for row in _fetch_earnings_rows(symbol)
            if row.get("eps_actual") is not None
            if (release_date := _provider_date(row.get("date"))) is not None
        ]
        if not release_dates:
            return None
        release_date = max(release_dates)

        fiscal_period_ends = [
            fiscal_period_end
            for row in _fetch_statement("income", symbol, "quarter")
            if (fiscal_period_end := _provider_date(row.get("period_ending")))
            is not None
            and fiscal_period_end <= release_date
        ]
        if not fiscal_period_ends:
            return None
        return max(fiscal_period_ends), release_date
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "analyst-forecasts: provider fiscal/release lookup failed for %s: %s",
            symbol,
            exc,
        )
        return None


#: Demo-only rating and revenue rows (#1274): sample values, no provider call.
_ANALYST_DEMO_ROWS: tuple[dict[str, str | float], ...] = (
    {
        "metric": "Rating: Strong Buy / Buy",
        "value": "12 / 14",
        "note": "sample n=32 firms",
    },
    {
        "metric": "Rating: Hold / Sell / Strong Sell",
        "value": "5 / 1 / 0",
        "note": "sample",
    },
    {
        "metric": "Historical rev estimate (last Q)",
        "value": "not read",
        "note": "demo mode reads no estimate history",
    },
)


def _eps_surprise_rows() -> list[dict[str, str | float]]:
    """Return the sample EPS-surprise rows (computed from sample values)."""
    rows: list[dict[str, str | float]] = []
    for quarter, actual, estimate in (
        ("Q3 2025", 1.55, 1.50),
        ("Q2 2025", 1.52, 1.49),
    ):
        surprise_pct = (actual - estimate) / abs(estimate) * 100
        rows.append(
            {
                "metric": f"{quarter} EPS Surprise",
                "value": f"{surprise_pct:+.1f}%",
                "note": f"actual {actual:.2f} vs est {estimate:.2f}",
            }
        )
    return rows


@app.get("/pi/equity/analyst-forecasts")
@widget("table", demo=_SYMBOL_DEMO)
@relabel("metric", FORECAST_ROW_LABELS, FORECAST_ROW_PATTERNS)
@with_chain(
    endpoint="pi/equity/analyst-forecasts",
    family="equity/analyst-forecasts",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
)
def equity_analyst_forecasts(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Equity Profile section 5 — analyst forecasts + surprise (table).

    Rating distribution (5B) is LIVE via FMPCachedAnalystRecommendationsFetcher
    (#997 / #1022). Historical revenue estimates (5C) still blocked on #998.
    """
    _require_auth(request)
    sym = _validate_symbol(symbol)

    rows: list[dict[str, str | float]] = [
        {"metric": "1Y target (consensus)", "value": 245.0, "note": "sample n=32"},
        {"metric": "Target range", "value": "215..280", "note": ""},
        {"metric": "Upside vs current", "value": "7.4%", "note": ""},
    ]

    if pv.demo_mode() == "only":
        # PI_DEMO_MODE=only (#1274): the labelled demo makes no provider,
        # fmp_cached or MySQL call. The live sections below dialled MySQL and
        # FMP directly and could hold the request open for the whole
        # provider timeout, so Workspace spun on this widget.
        ratings, revenue = _ANALYST_DEMO_ROWS[:2], _ANALYST_DEMO_ROWS[2:]
        rows.extend(dict(row) for row in ratings)
        rows.extend(_eps_surprise_rows())
        rows.extend(dict(row) for row in revenue)
        return rows

    # Rating distribution — live via #997
    # pylint: disable=import-outside-toplevel,broad-exception-caught,redefined-outer-name,reimported
    try:
        import asyncio

        from openbb_fmp_cached import fmp_cached_provider

        cls = fmp_cached_provider.fetcher_dict["AnalystRecommendations"]
        q = cls.transform_query({"symbol": sym})
        raw = asyncio.run(cls.aextract_data(q, None))
        summary = cls.transform_data(q, raw)[0]
        rows.extend(
            [
                {
                    "metric": "Rating: Strong Buy / Buy",
                    "value": f"{summary.strong_buy} / {summary.buy}",
                    "note": f"as of {summary.as_of}; n={summary.total} firms",
                },
                {
                    "metric": "Rating: Hold / Sell / Strong Sell",
                    "value": f"{summary.hold} / {summary.sell} / {summary.strong_sell}",
                    "note": (
                        f"unknown_count={summary.unknown_count}"
                        if summary.unknown_count
                        else ""
                    ),
                },
            ]
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("analyst-forecasts: recommendations fetch failed: %s", exc)
        # Never echo raw exception text to HTTP clients — exception
        # messages can carry credential fragments (e.g. an httpx error
        # embedding the request URL with apikey=... in the query
        # string). Return a static note; operators find the detail in
        # server logs via the WARN line above.
        rows.extend(
            [
                {
                    "metric": "Rating: Strong Buy / Buy",
                    "value": "n/a",
                    "note": "fetch failed (see server logs)",
                },
                {
                    "metric": "Rating: Hold / Sell / Strong Sell",
                    "value": "n/a",
                    "note": "fetch failed",
                },
            ]
        )

    rows.extend(_eps_surprise_rows())

    # Revenue surprise (5C) — live via #998 opportunistic history
    # (#1025 / #1026). Only rendered when a historical snapshot exists;
    # otherwise render "insufficient history" so the widget documents
    # the state honestly rather than fabricating a surprise%.
    # pylint: disable=import-outside-toplevel,broad-exception-caught
    try:
        from openbb_fmp_cached.models.analyst_estimates import (
            get_estimate_for_period_before_release,
        )

        resolved_period = _latest_issuer_fiscal_period_and_release_date(sym)
        snap = (
            get_estimate_for_period_before_release(
                symbol=sym,
                fiscal_period_end=resolved_period[0],
                release_date=resolved_period[1],
                period="quarter",
            )
            if resolved_period
            else None
        )
        if snap and snap.get("estimated_revenue_avg"):
            rows.append(
                {
                    "metric": "Historical rev estimate (last Q)",
                    "value": float(snap["estimated_revenue_avg"]),
                    "note": (
                        f"snapshot {snap.get('snapshot_date')}; "
                        "surprise% computed once actual revenue lands"
                    ),
                }
            )
        else:
            rows.append(
                {
                    "metric": "Historical rev estimate (last Q)",
                    "value": "insufficient history",
                    "note": (
                        "no historical estimate snapshot is available yet; "
                        "revenue surprise will become available after "
                        "snapshots accumulate"
                    ),
                }
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("analyst-forecasts: history lookup failed: %s", exc)
        # Don't echo raw exception to HTTP client — see rating-fetch
        # rationale above. Detail is in the WARN log.
        rows.append(
            {
                "metric": "Historical rev estimate (last Q)",
                "value": "n/a",
                "note": "lookup failed (see server logs)",
            }
        )
    return rows


@app.get("/pi/equity/complementary")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/complementary",
    family="equity/complementary",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
)
def equity_complementary(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Equity Profile section 6 — ETF exposure + bond ladder (table). Bonds blocked on gap 1000."""
    _require_auth(request)
    _validate_symbol(symbol)
    return [
        {
            "kind": "ETF",
            "id": "SPY",
            "name": "SPDR S&P 500",
            "weight_pct": 7.0,
            "value_usd": "$62B",
        },
        {
            "kind": "ETF",
            "id": "QQQ",
            "name": "Invesco QQQ Trust",
            "weight_pct": 8.9,
            "value_usd": "$25B",
        },
        {
            "kind": "ETF",
            "id": "VOO",
            "name": "Vanguard S&P 500",
            "weight_pct": 7.0,
            "value_usd": "$52B",
        },
        {
            "kind": "ETF",
            "id": "XLK",
            "name": "SPDR Technology",
            "weight_pct": 22.1,
            "value_usd": "$14B",
        },
        {
            "kind": "Bond",
            "id": "BLOCKED",
            "name": "corporate bond ladder",
            "weight_pct": 0.0,
            "value_usd": "gap 1000",
        },
    ]


@app.get("/pi/equity/competitors")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/competitors",
    family="equity/competitors",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
)
def equity_competitors(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Equity Profile section 7 — competitor strip (table)."""
    _require_auth(request)
    _validate_symbol(symbol)
    return [
        {
            "symbol": "MSFT",
            "name": "Microsoft Corp.",
            "price": 428.10,
            "change_pct": 0.85,
        },
        {
            "symbol": "GOOGL",
            "name": "Alphabet Inc. Class A",
            "price": 178.40,
            "change_pct": -0.42,
        },
        {
            "symbol": "META",
            "name": "Meta Platforms Inc.",
            "price": 512.75,
            "change_pct": 1.20,
        },
        {
            "symbol": "AMZN",
            "name": "Amazon.com Inc.",
            "price": 194.30,
            "change_pct": 0.33,
        },
        {"symbol": "NVDA", "name": "NVIDIA Corp.", "price": 118.20, "change_pct": 2.10},
    ]


# ---------------------------------------------------------------------------
# Price-history widget with line ↔ candlestick toggle (#1702)
#
# Serves either a light ``{date, close}`` shape (default, backward-compat with
# the existing line-only chart contract) or a full ``{date, open, high, low,
# close, volume}`` OHLC shape when ``chart_type=candle``.
#
# Design notes:
# - Data is a deterministic demo dataset (hermetic, offline, hashes stable
#   across runs). Wiring to the fmp_cached provider is a follow-up (see the
#   ``TODO`` block in-body) — the shape contract is what the widget consumes,
#   so the toggle is testable end-to-end today.
# - Server chooses the row shape from the query param; the widget spec
#   surfaces the same param to the Workspace user via a dropdown.
# ---------------------------------------------------------------------------


_ALLOWED_CHART_TYPES = ("line", "candle")

# Time-range control (#1950). The demo/stub series is sized by a selectable
# window so the chart reads as a genuine multi-month trend rather than a
# 3-week sine-wave. Counts are ~trading days (≈21/month, ≈252/year); ``YTD``
# is computed from the fixed anchor. Longer windows show a proportionally
# larger drift so the slope stays realistic across ranges.
_ALLOWED_RANGES = ("1M", "3M", "6M", "YTD", "1Y", "5Y")
_DEFAULT_RANGE = "6M"
_RANGE_TO_DAYS = {"1M": 21, "3M": 63, "6M": 126, "1Y": 252, "5Y": 1260}

# Fixed anchor so the offline demo stays hermetic/deterministic (never reads
# the wall clock — matches the "hashes stable across runs" contract). Bump
# this constant if the demo dates start to feel stale; the live fmp_cached
# tier supplies real, current dates when it is available.
_DEMO_SERIES_END = date(2026, 8, 1)
# Annualized drift used to shape the demo trend (~+30%/yr), scaled by the
# window length so 1M is gently sloped and 5Y clearly trends.
_DEMO_ANNUAL_DRIFT = 0.30


def _business_days_back(end: date, n: int) -> list[date]:
    """Return ``n`` weekday (Mon–Fri) dates ending at ``end``, ascending."""
    out: list[date] = []
    d = end
    while len(out) < n:
        if d.weekday() < 5:  # skip Sat/Sun
            out.append(d)
        d -= timedelta(days=1)
    return list(reversed(out))


def _ytd_business_days(anchor: date) -> int:
    """Count weekday dates from Jan 1 of the anchor's year through ``anchor``."""
    d = date(anchor.year, 1, 1)
    n = 0
    while d <= anchor:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def _range_to_days(range_: str) -> int:
    """Map a range token to a trading-day count (``YTD`` computed from anchor)."""
    if range_ == "YTD":
        return _ytd_business_days(_DEMO_SERIES_END)
    return _RANGE_TO_DAYS[range_]


def _demo_ohlc_series(symbol: str, days: int = 126) -> list[dict]:
    """Return a deterministic, trend-dominant OHLC series for ``symbol``.

    The path is a linear drift (seeded per symbol, scaled so the annualized
    slope is range-independent) plus a small sinusoid and deterministic noise
    for texture — drift dominates so the line reads as a real price *trend*,
    not the short valley the old 20-point sine-wave produced (#1950). Dates
    are real business days ending at ``_DEMO_SERIES_END`` (ascending, unique),
    so Workspace/LWC can render a proper time axis with day/month granularity.
    Kept dependency-free and clock-free so unit tests never touch the network
    and hashes stay stable across runs.
    """
    seed = sum(ord(c) for c in symbol.upper())
    base = 80.0 + (seed % 120)  # per-symbol start in 80..199
    # Total drift over the whole window, scaled by its length in years.
    total_drift = base * _DEMO_ANNUAL_DRIFT * (days / 252.0)
    dates = _business_days_back(_DEMO_SERIES_END, days)
    out: list[dict] = []
    for i, d in enumerate(dates):
        frac = i / max(1, days - 1)
        trend = total_drift * frac
        wave = math.sin((seed + i) / 9.0) * (base * 0.015)  # ±1.5% texture
        # Three independent deterministic pseudo-uniforms in [0, 1) — no RNG,
        # no clock, so hashes stay stable across runs and unit tests never
        # touch randomness.
        u1 = ((seed * 9301 + i * 49297) % 233280) / 233280.0
        u2 = ((seed * 4021 + i * 63551 + 12345) % 233280) / 233280.0
        u3 = ((seed * 7919 + i * 104729 + 777) % 233280) / 233280.0
        close = round(base + trend + wave + (u1 - 0.5) * (base * 0.006), 2)
        # Per-day "activity" is right-skewed (u3²) so most days are quiet and a
        # few are decisive — a real tape has both big and small candles. The
        # body direction alternates deterministically so up/down days interleave
        # instead of every candle looking identical (#1952).
        activity = u3 * u3
        direction = 1.0 if ((seed * 31 + i * 17) % 2 == 0) else -1.0
        body_amp = base * (0.0008 + 0.03 * activity)
        open_ = round(close - direction * body_amp, 2)
        # Wicks vary independently so the high/low range is not a fixed band.
        wick_hi = abs(math.sin((seed + i) / 5.0)) * (base * (0.002 + 0.02 * u2))
        wick_lo = abs(math.cos((seed + i) / 6.0)) * (base * (0.002 + 0.02 * (1.0 - u2)))
        high = round(max(open_, close) + wick_hi, 2)
        low = round(min(open_, close) - wick_lo, 2)
        # Spiky, mean-reverting volume: a per-symbol base scaled by right-skewed
        # daily noise with occasional high-volume spikes. Bar height now carries
        # real day-to-day signal (#1952) instead of the old near-flat monotonic
        # ramp (which made every volume bar render the same height).
        base_vol = 5_000_000 + (seed % 7) * 3_000_000
        vol_factor = 0.5 + 1.2 * u2
        if (seed * 13 + i * 29) % 13 == 0:
            vol_factor *= 2.5  # earnings/news-style spike day
        volume = int(base_vol * vol_factor)
        out.append(
            {
                "date": d.isoformat(),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
            }
        )
    return out


@app.get("/pi/equity/price-history")
@plotly_chart(terminal_charts.price_history_figure, demo=demo_symbol)
@with_chain(
    endpoint="pi/equity/price-history",
    family="equity/price-history",
    record_tier_used=record_tier_used,
    kwargs_from=_price_history_kwargs,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_price_history_from_call,
)
def equity_price_history(
    request: Request,
    symbol: str = "AAPL",
    chart_type: str = "line",
    range_: str = Query(_DEFAULT_RANGE, alias="range"),
) -> list[dict]:
    """Return a price-history series in either line or candlestick shape.

    * ``chart_type=line`` (default): rows are ``{date, close}``.
    * ``chart_type=candle``: rows are ``{date, open, high, low, close, volume}``.
    * ``range`` (``1M``/``3M``/``6M``/``YTD``/``1Y``/``5Y``, default ``6M``)
      sizes the window so users can pick a time range (#1950).

    Any other ``chart_type`` or ``range`` value is a 400 — no silent fallback,
    because that would hide a UI wiring bug where the widget sent us a typo
    (which was #1633's failure mode: the chart-mapping silently normalized bad
    values). Loud rejection surfaces the mismatch at PR time via the manifest ↔
    endpoint parity test.
    """
    require_auth(request)
    sym = symbol.strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise HTTPException(
            status_code=400,
            detail=(
                "symbol must match [A-Z0-9.-]{1,10}; "
                f"got {symbol!r} (rejected before price-history fetch)"
            ),
        )
    if chart_type not in _ALLOWED_CHART_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"chart_type must be one of {_ALLOWED_CHART_TYPES}; "
                f"got {chart_type!r}. Use ``line`` or ``candle``."
            ),
        )
    if range_ not in _ALLOWED_RANGES:
        raise HTTPException(
            status_code=400,
            detail=f"range must be one of {_ALLOWED_RANGES}; got {range_!r}.",
        )

    # Live data is served by the ``fmp_cached`` tier registered in
    # ``widget_backend.tier_calls`` (full-wiring #1898), routed through the
    # provider chain by the ``@with_chain`` decorator above. This stub body
    # is the chain-exhaustion fallback only: it runs when fmp_cached (and any
    # lower tier) is unavailable/empty, keeping the widget renderable offline
    # and in hermetic tests. Shape here MUST match the tier call's shaper.
    bars = _demo_ohlc_series(sym, days=_range_to_days(range_))

    if chart_type == "line":
        return [{"date": b["date"], "close": b["close"]} for b in bars]
    # chart_type == "candle"
    return bars


# ---------------------------------------------------------------------------
# F1 Batch B — BUILD widgets over fmp_cached endpoints (stub-shaped)
# ---------------------------------------------------------------------------
#
# The four endpoints below all have corresponding FMPCached fetchers in
# openbb_platform/providers/fmp_cached/openbb_fmp_cached/models/
#     price_performance.py, key_executives.py,
#     revenue_geographic.py, revenue_business_line.py
# Real fetcher wiring lands per-widget in a follow-up cycle (same
# stub-first policy as every other F0/F1 widget on this backend). The
# shape contract shipped here is what unlocks Workspace rendering and
# downstream tab work.


@app.get("/pi/equity/price-performance")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/price-performance",
    family="equity/price-performance",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_price_performance(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Return Price Performance rows (#1645) — trailing return by horizon (table)."""
    _require_auth(request)
    _validate_symbol(symbol)
    # Live-served via fmp_cached tier (#1900, register_all in tier_calls.py);
    # this stub body is the loud fallback when the live tier is empty/errors.
    return [
        {"period": "1D", "return_pct": 0.54},
        {"period": "1W", "return_pct": 1.82},
        {"period": "1M", "return_pct": 3.41},
        {"period": "3M", "return_pct": 7.20},
        {"period": "6M", "return_pct": 12.85},
        {"period": "YTD", "return_pct": 18.44},
        {"period": "1Y", "return_pct": 24.10},
        {"period": "3Y", "return_pct": 82.31},
        {"period": "5Y", "return_pct": 245.60},
    ]


@app.get("/pi/equity/management-team")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/management-team",
    family="equity/management-team",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_management_team(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float | None]]:
    """Return Management Team rows (#1648) — key executives (table).

    Live-served from ``fmp_cached`` via the ``equity/management-team`` tier
    call (#1902); this stub body is the loud fallback when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    return [
        {
            "name": "Timothy D. Cook",
            "title": "CEO",
            "pay_usd": 63209845,
            "tenure_years": 12,
        },
        {
            "name": "Luca Maestri",
            "title": "CFO",
            "pay_usd": 27129231,
            "tenure_years": 10,
        },
        {
            "name": "Jeff Williams",
            "title": "COO",
            "pay_usd": 26985763,
            "tenure_years": 8,
        },
        {
            "name": "Katherine L. Adams",
            "title": "General Counsel",
            "pay_usd": 26985763,
            "tenure_years": 7,
        },
        {
            "name": "Deirdre O'Brien",
            "title": "SVP Retail & People",
            "pay_usd": 26985763,
            "tenure_years": 6,
        },
    ]


@app.get("/pi/equity/revenue-geography")
@plotly_chart(terminal_charts.revenue_geography_figure, demo=demo_symbol)
@with_chain(
    endpoint="pi/equity/revenue-geography",
    family="equity/revenue-geography",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_revenue_geography(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Return Revenue Per Geography rows (#1649) — region/revenue (chart raw).

    Live-served from ``fmp_cached`` via the ``equity/revenue-geography`` tier
    call (#1904); this stub body is the loud fallback when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    return [
        {"region": "Americas", "revenue": 162560},
        {"region": "Europe", "revenue": 94294},
        {"region": "Greater China", "revenue": 66952},
        {"region": "Japan", "revenue": 24257},
        {"region": "Rest of Asia Pacific", "revenue": 29615},
    ]


@app.get("/pi/equity/revenue-business-line")
@plotly_chart(terminal_charts.revenue_business_line_figure, demo=demo_symbol)
@with_chain(
    endpoint="pi/equity/revenue-business-line",
    family="equity/revenue-business-line",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_revenue_business_line(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Return Revenue Per Business Line rows (#1650) — segment/revenue (chart raw).

    Live-served from ``fmp_cached`` via the ``equity/revenue-business-line``
    tier call (#1906); this stub body is the loud fallback when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    return [
        {"segment": "iPhone", "revenue": 200583},
        {"segment": "Services", "revenue": 96169},
        {"segment": "Wearables, Home & Accessories", "revenue": 39845},
        {"segment": "Mac", "revenue": 29357},
        {"segment": "iPad", "revenue": 28300},
    ]


# ---------------------------------------------------------------------------
# Tier 1 — F5 Ownership + F6 Company Calendar + F7 Estimates (stub-shaped)
# ---------------------------------------------------------------------------
#
# 9 BUILD widgets over fmp_cached endpoints. Same stub-first policy every
# other F0/F1 widget follows. Real fetcher wiring per widget in follow-up.


@app.get("/pi/equity/institutional-ownership")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/institutional-ownership",
    family="equity/institutional-ownership",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
)
def equity_institutional_ownership(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float | int]]:
    """Return Institutional Ownership rows (#1659) — 13F holders (table)."""
    _require_auth(request)
    _validate_symbol(symbol)
    # TODO(gh-1659): wire to FMPCachedInstitutionalOwnershipFetcher.
    return [
        {"holder": "Vanguard Group Inc", "shares": 1359000000, "pct_owned": 8.82},
        {"holder": "BlackRock Inc", "shares": 1050000000, "pct_owned": 6.82},
        {"holder": "Berkshire Hathaway Inc", "shares": 906000000, "pct_owned": 5.88},
        {"holder": "State Street Corp", "shares": 590000000, "pct_owned": 3.83},
        {"holder": "FMR LLC (Fidelity)", "shares": 340000000, "pct_owned": 2.21},
    ]


@app.get("/pi/equity/stock-ownership")
@plotly_chart(
    terminal_charts.stock_ownership_figure,
    demo=demo_symbol,
    assess=weights_assess("pct", whole=100.0, of="shares outstanding"),
)
@with_chain(
    endpoint="pi/equity/stock-ownership",
    family="equity/stock-ownership",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
)
def equity_stock_ownership(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Return Stock Ownership rows (#1660) — insider/inst/retail split (chart raw)."""
    _require_auth(request)
    _validate_symbol(symbol)
    # TODO(gh-1660): wire to FMPCachedEquityOwnershipFetcher.
    return [
        {"bucket": "Institutions", "pct": 61.4},
        {"bucket": "Retail", "pct": 32.5},
        {"bucket": "ETFs", "pct": 5.4},
        {"bucket": "Insiders", "pct": 0.7},
    ]


@app.get("/pi/equity/insider-trading")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/insider-trading",
    family="equity/insider-trading",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_insider_trading(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float | int]]:
    """Return Insider Trading rows (#1661) — recent transactions (table).

    Live-served from ``fmp_cached`` via the ``equity/insider-trading`` tier
    call (#1910); this stub body is the loud fallback when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    return [
        {
            "name": "Cook Timothy D",
            "date": "2026-05-01",
            "shares": -223986,
            "transaction_type": "S-Sale",
            "price_usd": 173.45,
        },
        {
            "name": "Maestri Luca",
            "date": "2026-04-14",
            "shares": -50000,
            "transaction_type": "S-Sale",
            "price_usd": 169.85,
        },
        {
            "name": "Williams Jeff",
            "date": "2026-04-10",
            "shares": -25000,
            "transaction_type": "S-Sale",
            "price_usd": 168.10,
        },
        {
            "name": "Adams Katherine",
            "date": "2026-03-15",
            "shares": -10000,
            "transaction_type": "S-Sale",
            "price_usd": 173.20,
        },
    ]


@app.get("/pi/equity/earnings-history")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/earnings-history",
    family="equity/earnings-history",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_earnings_history(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float | None]]:
    """Return Earnings History rows (#1663) — EPS actual vs. estimate (table).

    Live-served from ``fmp_cached`` via the ``equity/earnings-history`` tier
    call (#1912); this stub body is the loud fallback when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    fallback_rows = (
        ("Q3 2026", 1.65, 1.60),
        ("Q2 2026", 1.53, 1.50),
        ("Q1 2026", 2.18, 2.10),
        ("Q4 2025", 1.46, 1.39),
        ("Q3 2025", 1.40, 1.35),
    )
    return [
        {
            "quarter": quarter,
            "eps_actual": actual,
            "eps_estimate": estimate,
            "surprise_pct": round((actual - estimate) / abs(estimate) * 100, 2),
        }
        for quarter, actual, estimate in fallback_rows
    ]


@app.get("/pi/equity/stock-splits")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/stock-splits",
    family="equity/stock-splits",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_stock_splits(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float | int]]:
    """Return Stock Splits rows (#1664) — historical split events (table).

    Live-served from ``fmp_cached`` via the ``equity/stock-splits`` tier call
    (#1916); this stub body is the loud fallback when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    return [
        {"date": "2020-08-31", "numerator": 4, "denominator": 1, "ratio": "4:1"},
        {"date": "2014-06-09", "numerator": 7, "denominator": 1, "ratio": "7:1"},
        {"date": "2005-02-28", "numerator": 2, "denominator": 1, "ratio": "2:1"},
        {"date": "2000-06-21", "numerator": 2, "denominator": 1, "ratio": "2:1"},
        {"date": "1987-06-16", "numerator": 2, "denominator": 1, "ratio": "2:1"},
    ]


@app.get("/pi/equity/dividend-payment")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/dividend-payment",
    family="equity/dividend-payment",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_dividend_payment(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float]]:
    """Return Dividend Payment rows (#1665) — recent dividends (table).

    Live-served from ``fmp_cached`` via the ``equity/dividend-payment`` tier
    call (#1908); this stub body is the loud fallback when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    return [
        {"ex_date": "2026-05-10", "payment_date": "2026-05-16", "amount": 0.25},
        {"ex_date": "2026-02-09", "payment_date": "2026-02-15", "amount": 0.24},
        {"ex_date": "2025-11-10", "payment_date": "2025-11-16", "amount": 0.24},
        {"ex_date": "2025-08-11", "payment_date": "2025-08-17", "amount": 0.24},
    ]


@app.get("/pi/equity/company-filings")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/company-filings",
    family="equity/company-filings",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_company_filings(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | None]]:
    """Return Company Filings rows (#1666) — recent SEC filings (table).

    Live data is served by the ``equity/company-filings`` fmp_cached tier
    call (:mod:`.tier_calls`); this stub body is the loud fallback the chain
    returns to only when the live tier fails or yields nothing.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    # Stub rows MUST use the SAME keys the live fmp_cached tier emits
    # (``_shape_company_filings`` -> filing_date/report_type/report_url/
    # filing_url). Keeping stub and live shapes identical makes the endpoint
    # column-stable regardless of cache state and the shape test deterministic
    # (anti-mock rule: stub shape == live shape).
    return [
        {
            "filing_date": "2026-05-01",
            "report_type": "10-Q",
            "report_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
            "filing_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
        },
        {
            "filing_date": "2026-04-15",
            "report_type": "8-K",
            "report_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
            "filing_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
        },
        {
            "filing_date": "2026-02-01",
            "report_type": "10-Q",
            "report_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
            "filing_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
        },
        {
            "filing_date": "2025-11-01",
            "report_type": "10-K",
            "report_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
            "filing_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
        },
        {
            "filing_date": "2025-10-27",
            "report_type": "8-K",
            "report_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
            "filing_url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
        },
    ]


@app.get("/pi/equity/earnings-transcripts")
@widget("markdown", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/earnings-transcripts",
    family="equity/earnings-transcripts",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
)
def equity_earnings_transcripts(request: Request, symbol: str = "AAPL") -> str:
    """Return Earnings Transcript preview (#1667) — latest call summary (markdown)."""
    _require_auth(request)
    sym = _validate_symbol(symbol)
    # TODO(gh-1667): wire to FMPCachedEarningsCallTranscriptFetcher.
    return (
        f"## {sym} — Latest Earnings Call (stub)\n\n"
        "- **Date:** 2026-05-01\n"
        "- **Quarter:** Q2 2026\n"
        "- **Speakers:** Timothy Cook (CEO), Luca Maestri (CFO)\n\n"
        "> Preview stub — real wiring pulls the full transcript from "
        "FMPCachedEarningsCallTranscriptFetcher and renders the opening "
        "remarks + Q&A digest here."
    )


@app.get("/pi/equity/price-target-history")
@plotly_chart(terminal_charts.price_target_history_figure, demo=demo_symbol)
@with_chain(
    endpoint="pi/equity/price-target-history",
    family="equity/price-target-history",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_price_target_history(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float | None]]:
    """Return Price Target vs. Close time series (#1669) — target evolution (chart)."""
    _require_auth(request)
    _validate_symbol(symbol)
    # TODO(gh-1669): fallback stub — the live path is the fmp_cached tier call
    # (equity/price-target-history) wired in tier_calls.py (#1926).
    return [
        {"date": "2025-11-01", "close": 152.20, "target": 175.00},
        {"date": "2026-01-15", "close": 168.35, "target": 185.00},
        {"date": "2026-02-01", "close": 172.10, "target": 190.00},
        {"date": "2026-04-01", "close": 174.05, "target": 195.00},
        {"date": "2026-05-01", "close": 173.45, "target": 200.00},
    ]


# ---------------------------------------------------------------------------
# Tier 2 — F2 Financials + F3 Technicals + F4 Comparison (stub-shaped)
# ---------------------------------------------------------------------------


#: Allowed statement periods (widget-facing values, mapped in the tier call).
_STATEMENT_PERIODS = ("annual", "quarterly")


def _statements_kwargs(
    *_args: object,
    symbol: str = "AAPL",
    period: str = "annual",
    **_kwargs: object,
) -> dict:
    """Forward the normalized ``symbol`` + ``period`` to the statements tier.

    The default ``kwargs_from`` forwards only the raw ``symbol``; the live tier
    needs ``period`` too (to pick annual vs quarterly statements) and the
    *normalized* ticker so an unnormalized ``" aapl "`` cannot reach the
    provider verbatim, return empty, and silently fall to the demo stub.
    """
    return {"symbol": _validate_symbol(symbol), "period": period}


def _validate_statements_from_call(
    *_args: object,
    symbol: str = "AAPL",
    period: str = "annual",
    **_kwargs: object,
) -> None:
    """Validate ``symbol`` AND ``period`` before any tier is dispatched.

    Both checks must run pre-dispatch: once a live tier serves the request the
    stub body (with its own inline period check) is bypassed, so validation
    living only there would let an invalid ``period`` reach the tier call.
    """
    _validate_symbol(symbol)
    if period not in _STATEMENT_PERIODS:
        raise HTTPException(
            status_code=400,
            detail=f"period must be 'annual' or 'quarterly', got {period!r}",
        )


@app.get("/pi/equity/statements")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/statements",
    family="equity/statements",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_statements_from_call,
    kwargs_from=_statements_kwargs,
)
def equity_statements(
    request: Request, symbol: str = "AAPL", period: str = "annual"
) -> list[dict[str, str | float | int | None]]:
    """Return Financial Statements rows (#1653) — IS/BS/CF (table).

    Live-served from ``fmp_cached`` via the ``equity/statements`` tier call
    (#1920): fetches income/balance/cash statements and maps nine canonical
    line items to a 2-period comparison in reporting-currency millions. This
    stub body is the loud fallback when no tier serves and uses the same scale.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    if period not in _STATEMENT_PERIODS:
        raise HTTPException(
            status_code=400,
            detail=f"period must be 'annual' or 'quarterly', got {period!r}",
        )
    scale = 1.0 if period == "annual" else 0.25
    return [
        {
            "line_item": "Revenue",
            "period_1": 391000 * scale,
            "period_2": 383300 * scale,
        },
        {
            "line_item": "Gross Profit",
            "period_1": 170782 * scale,
            "period_2": 169148 * scale,
        },
        {
            "line_item": "Operating Income",
            "period_1": 118658 * scale,
            "period_2": 114301 * scale,
        },
        {
            "line_item": "Net Income",
            "period_1": 93000 * scale,
            "period_2": 96995 * scale,
        },
        {"line_item": "Total Assets", "period_1": 364980, "period_2": 352755},
        {"line_item": "Total Debt", "period_1": 104590, "period_2": 111088},
        {"line_item": "Cash & Equivalents", "period_1": 61555, "period_2": 61555},
        {
            "line_item": "Operating Cash Flow",
            "period_1": 122151 * scale,
            "period_2": 110543 * scale,
        },
        {
            "line_item": "Free Cash Flow",
            "period_1": 111443 * scale,
            "period_2": 99584 * scale,
        },
    ]


#: Allowed charting windows (resolved at call time by the validate hook).
_CHARTING_WINDOWS = ("1M", "3M", "6M", "YTD", "1Y")


def _charting_kwargs(
    *_args: object,
    symbol: str = "AAPL",
    window: str = "3M",
    **_kwargs: object,
) -> dict:
    """Forward the normalized ``symbol`` + ``window`` to the charting tier.

    The default ``kwargs_from`` forwards only the raw ``symbol``; the live
    tier needs ``window`` too (to slice the series) and the *normalized*
    ticker (strip + upper) so an unnormalized ``" aapl "`` cannot reach the
    provider verbatim, return empty, and silently fall to the demo stub.
    """
    return {"symbol": _validate_symbol(symbol), "window": window}


def _validate_charting_from_call(
    *_args: object,
    symbol: str = "AAPL",
    window: str = "3M",
    **_kwargs: object,
) -> None:
    """Validate ``symbol`` AND ``window`` before any tier is dispatched.

    Both checks must run pre-dispatch: once a live tier serves the request the
    stub body (with its own inline window check) is bypassed, so validation
    living only there would let an invalid ``window`` reach the shaper.
    """
    _validate_symbol(symbol)
    if window not in _CHARTING_WINDOWS:
        raise HTTPException(
            status_code=400,
            detail=f"window must be one of {_CHARTING_WINDOWS}, got {window!r}",
        )


@app.get("/pi/equity/charting")
@plotly_chart(terminal_charts.charting_figure, demo=demo_symbol)
@with_chain(
    endpoint="pi/equity/charting",
    family="charting",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_charting_from_call,
    kwargs_from=_charting_kwargs,
)
def equity_charting(
    request: Request, symbol: str = "AAPL", window: str = "3M"
) -> list[dict[str, str | float | int | None]]:
    """Return Charting rows (#1655) — OHLC + indicator overlays (chart).

    Live-served from ``fmp_cached`` via the ``charting`` tier call (#1918):
    reuses the price-history fetch and computes SMA20/SMA50/RSI14 over the
    full series, sliced to ``window``. This stub body is the loud fallback
    when no tier serves.
    """
    _require_auth(request)
    _validate_symbol(symbol)
    if window not in _CHARTING_WINDOWS:
        raise HTTPException(
            status_code=400,
            detail=f"window must be one of {_CHARTING_WINDOWS}, got {window!r}",
        )
    # Stub fallback rows (served only when no live tier answers).
    return [
        {
            "date": "2026-04-01",
            "open": 170.10,
            "high": 172.50,
            "low": 169.20,
            "close": 171.35,
            "sma20": 168.40,
            "sma50": 165.20,
            "rsi14": 58.2,
        },
        {
            "date": "2026-04-15",
            "open": 172.00,
            "high": 174.30,
            "low": 171.20,
            "close": 173.10,
            "sma20": 170.10,
            "sma50": 166.85,
            "rsi14": 62.4,
        },
        {
            "date": "2026-05-01",
            "open": 173.50,
            "high": 175.80,
            "low": 172.90,
            "close": 173.45,
            "sma20": 171.85,
            "sma50": 168.30,
            "rsi14": 55.7,
        },
    ]


@app.get("/pi/equity/peer-multiples")
@widget("table", demo=_SYMBOL_DEMO)
@with_chain(
    endpoint="pi/equity/peer-multiples",
    family="equity/peer-multiples",
    record_tier_used=record_tier_used,
    require_auth=_require_auth_from_call,
    validate_kwargs=_validate_symbol_from_call,
    kwargs_from=_symbol_kwargs,
)
def equity_peer_multiples(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, str | float | None]]:
    """Return Peer Multiples rows (#1657) — self + peers valuation matrix (table).

    Live-served from ``fmp_cached`` via the ``equity/peer-multiples`` tier call
    (#1923): fetches the peer list and per-symbol valuation ratios/metrics.
    Trailing multiples use the fmp_cached TTM routes; ``pe_fwd`` is price / next-FY EPS.
    This stub body is the loud fallback when no tier serves.
    """
    _require_auth(request)
    sym = _validate_symbol(symbol)
    return [
        {
            "symbol": sym,
            "pe_ttm": 32.1,
            "pe_fwd": 29.4,
            "ev_ebitda": 24.8,
            "ps_ttm": 8.7,
        },
        {
            "symbol": "MSFT",
            "pe_ttm": 34.9,
            "pe_fwd": 31.2,
            "ev_ebitda": 26.1,
            "ps_ttm": 12.4,
        },
        {
            "symbol": "GOOGL",
            "pe_ttm": 26.3,
            "pe_fwd": 23.1,
            "ev_ebitda": 18.9,
            "ps_ttm": 6.2,
        },
        {
            "symbol": "META",
            "pe_ttm": 27.6,
            "pe_fwd": 24.7,
            "ev_ebitda": 17.2,
            "ps_ttm": 9.1,
        },
    ]


# ---------------------------------------------------------------------------
# Techtrade EOD snapshot consumers (#1692, #1696-#1699)
# ---------------------------------------------------------------------------
#
# Reads only canonical generic LIVE pointers. No compute router is imported or
# called from this request path.
#
# ``POST /tt/scan/trigger`` enqueues the registered TechTrade scan job
# via ``JobService.enqueue`` and returns 202; it never calls
# ``scan_segments()`` or any other computation directly.


_SNAPSHOT_STORE_CACHE: tuple[SnapshotStore, float] | None = None
_SNAPSHOT_STORE_LOCK = threading.Lock()
_SQLITE_FALLBACK_RETRY_SECONDS = 30.0


#: Snapshot reason in ``PI_DEMO_MODE=only`` (#1274).
_SNAPSHOT_DEMO_ONLY = (
    "PI_DEMO_MODE=only: the operator EOD snapshot store is not read and "
    "TechTrade has no sample snapshots"
)


class _NoSnapshotStore:
    """Read-only empty store served in ``PI_DEMO_MODE=only`` (#1274).

    Demo-only runs (onboarding, tests, browser acceptance) must never open the
    operator's MySQL or ``~/.portfolio_intel/snapshot.db`` store; every
    snapshot widget then answers its explicit ``unavailable`` state.
    """

    def get_live(self, _dataset: str, _key: str) -> None:
        """Return no live snapshot."""
        return None

    def get_live_many(self, _dataset: str, _keys: list[str]) -> dict:
        """Return no live snapshots."""
        return {}


def _get_snapshot_store() -> SnapshotStore:
    """Cache the canonical store, but retry a fallback backend periodically."""
    global _SNAPSHOT_STORE_CACHE  # noqa: PLW0603  # pylint: disable=global-statement
    if pv.demo_mode() == "only":
        return _NoSnapshotStore()  # type: ignore[return-value]
    now = time.monotonic()
    with _SNAPSHOT_STORE_LOCK:
        cached = _SNAPSHOT_STORE_CACHE
        if cached is not None and now < cached[1]:
            return cached[0]
        store = get_default_snapshot_store()
        expires = (
            now + _SQLITE_FALLBACK_RETRY_SECONDS
            if isinstance(store, SqliteSnapshotStore)
            else float("inf")
        )
        _SNAPSHOT_STORE_CACHE = (store, expires)
        return store


def _read_snapshot_rows(
    dataset: str,
    *,
    segment: str = "",
    symbol: str = "",
) -> tuple[list[dict], list[SnapshotRow]]:
    """Read a bounded set of generic LIVE rows and decode their payloads."""
    store = _get_snapshot_store()
    segments = (segment,) if segment else tuple(GICS_SECTOR_ETFS)
    rows: list[dict] = []
    snapshots: list[SnapshotRow] = []
    available_snapshots: list[SnapshotRow] = []
    definition = DEFAULT_DATASET_REGISTRY.require(dataset)
    normalized_symbol = symbol.strip().upper()
    keys = [techtrade_entity_key(candidate) for candidate in segments]
    if hasattr(store, "get_live_many"):
        live_rows = store.get_live_many(dataset, keys)
    else:  # compatibility for lightweight test doubles
        live_rows = {
            key: snapshot
            for key in keys
            if (snapshot := store.get_live(dataset, key)) is not None
        }
    for key in keys:
        snapshot = live_rows.get(key)
        if snapshot is None:
            continue
        payload = definition.read(snapshot.payload, snapshot.payload_schema_version)
        payload_rows = payload.get("rows")
        if not isinstance(payload_rows, list):
            continue
        matched = False
        excluded = {
            str(item).strip().upper() for item in payload.get("excluded_symbols", [])
        }
        if normalized_symbol and normalized_symbol in excluded:
            reasons = payload.get("exclusion_reasons") or {}
            reason = (
                str(reasons.get(normalized_symbol) or "inactive")
                if isinstance(reasons, dict)
                else "inactive"
            )
            rows.append(
                {
                    "symbol": normalized_symbol,
                    "segment": payload.get("segment"),
                    "excluded": True,
                    "note": f"Symbol excluded from EOD snapshot ({reason}).",
                }
            )
            matched = True
        for raw in payload_rows:
            if not isinstance(raw, dict):
                continue
            row_symbol = str(raw.get("symbol") or "").strip().upper()
            if normalized_symbol and row_symbol != normalized_symbol:
                continue
            materialized = dict(raw)
            materialized.setdefault("segment", payload.get("segment"))
            rows.append(materialized)
            matched = True
        if not normalized_symbol or matched:
            snapshots.append(snapshot)
        else:
            available_snapshots.append(snapshot)
    if normalized_symbol and not snapshots and available_snapshots:
        snapshots.append(
            max(
                available_snapshots,
                key=lambda snapshot: (
                    snapshot.as_of_session,
                    snapshot.created_at,
                ),
            )
        )
    return rows, snapshots


def _snapshot_meta(
    snapshots: list[SnapshotRow],
    *,
    symbol: str = "",
    expected_segments: tuple[str, ...] = (),
) -> dict:
    """Build exchange-aware, conservative metadata for a snapshot response."""
    if not snapshots:
        display = build_eod_display(None, datetime.now(timezone.utc))
        return {
            "computed_at": None,
            "as_of_session": None,
            "is_stale": True,
            "freshness": display.color.value,
            "badge": display.label,
            "disclaimer": display.disclaimer,
            "exchange_calendar": "XNYS",
            "earnings_annotation": None,
            "survivorship": None,
            "is_partial": False,
            "missing_segments": list(expected_segments),
        }
    now = datetime.now(timezone.utc)
    computed_at = min(snapshot.created_at for snapshot in snapshots)
    as_of_session = min(snapshot.as_of_session for snapshot in snapshots)
    calendars = {
        str(snapshot.payload.get("exchange_calendar") or "XNYS")
        for snapshot in snapshots
    }
    if len(calendars) != 1:
        raise HTTPException(
            status_code=503, detail="snapshot calendars are inconsistent"
        )
    calendar = calendars.pop()
    requested_symbol = symbol.strip().upper()
    earnings = any(
        (
            requested_symbol
            in {
                str(item).strip().upper()
                for item in snapshot.payload.get("earnings_symbols", [])
            }
            if requested_symbol
            else bool(snapshot.payload.get("earnings_symbols"))
        )
        for snapshot in snapshots
    )
    display = build_eod_display(
        as_of_session,
        now,
        reports_before_next_open=earnings,
        calendar_name=calendar,
    )
    survivorship_values = {
        str(snapshot.payload.get("survivorship"))
        for snapshot in snapshots
        if snapshot.payload.get("survivorship")
    }
    present_segments = {
        str(snapshot.payload.get("segment"))
        for snapshot in snapshots
        if snapshot.payload.get("segment")
    }
    missing_segments = [
        segment for segment in expected_segments if segment not in present_segments
    ]
    is_partial = bool(missing_segments)
    return {
        "computed_at": computed_at.isoformat(),
        "as_of_session": as_of_session.isoformat(),
        "is_stale": display.color.value != "green" or is_partial,
        "freshness": "red" if is_partial else display.color.value,
        "badge": (
            f"Incomplete EOD snapshot coverage "
            f"({len(present_segments)}/{len(expected_segments)}) · {display.label}"
            if is_partial
            else display.label
        ),
        "disclaimer": display.disclaimer,
        "exchange_calendar": calendar,
        "earnings_annotation": display.earnings_annotation,
        "survivorship": (
            SURVIVORSHIP_UNCORRECTED
            if SURVIVORSHIP_UNCORRECTED in survivorship_values
            else next(iter(survivorship_values), None)
        ),
        "is_partial": is_partial,
        "missing_segments": missing_segments,
    }


_SEGMENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 &_-]{0,63}$")


def _validate_segment(segment: str) -> str:
    """Reject XSS/malformed segment strings before echoing into rows."""
    if not _SEGMENT_RE.match(segment):
        raise HTTPException(
            status_code=400,
            detail=f"segment must match [A-Za-z][A-Za-z0-9 &_-]{{0,63}}; got {segment!r}",
        )
    normalized = " ".join(segment.split())
    if normalized not in GICS_SECTOR_ETFS:
        raise HTTPException(status_code=400, detail="unsupported TechTrade segment")
    return normalized


def _no_snapshot_message(context: str | None = None) -> str:
    """Return the no-snapshot message; demo-only mode says why (#1274)."""
    where = f" ({context})" if context else ""
    if pv.demo_mode() == "only":
        return f"No EOD snapshot available{where} — {_SNAPSHOT_DEMO_ONLY}."
    return f"No EOD snapshot available{where} — run the post-close snapshot job."


def _loud_empty_rows(context: str) -> list[dict]:
    """Return a single-row loud-empty marker when no snapshot is available."""
    return [{"note": _no_snapshot_message(context)}]


def _fresh_empty_rows(context: str) -> list[dict]:
    """Return a marker for a completed scan with no actionable rows."""
    return [{"note": f"Latest EOD snapshot completed with no result ({context})."}]


def _segments_for_symbol(symbol: str) -> tuple[list[str], list[SnapshotRow]]:
    """Resolve every materialized or as-of-membership segment for a symbol."""
    normalized = symbol.strip().upper()
    segments: set[str] = set()
    snapshots: list[SnapshotRow] = []
    for dataset in (
        "techtrade.scan",
        "techtrade.movers",
        "techtrade.signals",
        "techtrade.plan",
    ):
        rows, source_snapshots = _read_snapshot_rows(dataset, symbol=normalized)
        snapshots.extend(source_snapshots)
        segments.update(
            str(row["segment"])
            for row in rows
            if isinstance(row.get("segment"), str) and row["segment"]
        )
    store = _get_snapshot_store()
    keys = [techtrade_entity_key(candidate) for candidate in GICS_SECTOR_ETFS]
    if hasattr(store, "get_live_many"):
        tuning_snapshots = store.get_live_many("techtrade.tune", keys)
    else:
        tuning_snapshots = {
            key: snapshot
            for key in keys
            if (snapshot := store.get_live("techtrade.tune", key)) is not None
        }
    for candidate, key in zip(GICS_SECTOR_ETFS, keys):
        snapshot = tuning_snapshots.get(key)
        if snapshot is None:
            continue
        membership = {
            str(item).strip().upper()
            for item in snapshot.payload.get("universe_membership", [])
        }
        if normalized in membership:
            segments.add(candidate)
            snapshots.append(snapshot)
    return sorted(segments), snapshots


def _decorate_rows(rows: list[dict], meta: dict) -> list[dict]:
    """Attach provenance fields to table/chart rows without changing their type."""
    display = {
        "as_of_session": meta["as_of_session"],
        "freshness": meta["freshness"],
        "snapshot_badge": meta["badge"],
        "disclaimer": meta["disclaimer"],
        "exchange_calendar": meta["exchange_calendar"],
        "earnings_annotation": meta.get("earnings_annotation"),
        "survivorship": meta.get("survivorship"),
    }
    return [{**row, **display} for row in rows]


_SNAPSHOT_SOURCE = "eod-snapshot"


def _snapshot_provenance(meta: dict, has_snapshots: bool) -> Provenance:
    """Return the data state derived from EOD snapshot metadata (#1269).

    No snapshot is ``unavailable``; missing segments are ``partial``; a
    snapshot older than the latest completed session is ``stale``; otherwise
    it is ``cached`` (a persisted result) as of its session date.
    """
    as_of = meta.get("as_of_session")
    if not has_snapshots or as_of is None:
        return Provenance(
            DataState.UNAVAILABLE,
            _SNAPSHOT_SOURCE,
            (
                _SNAPSHOT_DEMO_ONLY
                if pv.demo_mode() == "only"
                else "no EOD snapshot available; run the post-close snapshot job"
            ),
        )
    badge = str(meta.get("badge") or "EOD snapshot")
    if meta.get("is_partial"):
        state = DataState.PARTIAL
    elif meta.get("is_stale"):
        state = DataState.STALE
    else:
        state = DataState.CACHED
    return Provenance(state, _SNAPSHOT_SOURCE, f"EOD planning snapshot: {badge}", as_of)


def _mark_snapshot(meta: dict, snapshots: list) -> None:
    """Record the snapshot-derived state on the current request."""
    record = _snapshot_provenance(meta, bool(snapshots))
    pv.mark(record.state, record.reason, source=record.source, as_of=record.as_of)


def _mark_no_rows(meta: dict, snapshots: list, what: str) -> None:
    """Mark a snapshot read that produced no rows as ``unavailable`` (#1271).

    Without a snapshot ``_mark_snapshot`` already says so. A completed run
    with no rows is not data either, but it is not "no snapshot": the
    reason says the run completed, and the snapshot session stays as-of.
    """
    if snapshots:
        pv.mark(
            DataState.UNAVAILABLE,
            f"latest EOD snapshot completed with no {what}",
            source=_SNAPSHOT_SOURCE,
            as_of=meta.get("as_of_session"),
        )


def _snapshot_markdown_header(meta: dict) -> str:
    annotation = (
        f" · **{meta['earnings_annotation']}**"
        if meta.get("earnings_annotation")
        else ""
    )
    survivorship = f"\n\n> {meta['survivorship']}" if meta.get("survivorship") else ""
    return (
        f"**{meta['badge']}** · `{meta['exchange_calendar']}`{annotation}\n\n"
        f"> {meta['disclaimer']}{survivorship}"
    )


@app.get("/tt/scan/segment-movers")
@plotly_chart(techtrade_charts.segment_movers_figure, demo=techtrade_charts.NO_DEMO)
def tt_scan_segment_movers(
    request: Request,
) -> list[dict[str, object]]:
    """Segment Movers — top gainers/losers by segment (#1692, #1941).

    Summarizes the strongest persisted movers row in each segment. Served as
    a Plotly bar figure; ``raw=true`` returns the rows (#1271). Read-only.
    """
    _require_auth(request)
    source_rows, snapshots = _read_snapshot_rows("techtrade.movers")
    meta = _snapshot_meta(snapshots, expected_segments=tuple(GICS_SECTOR_ETFS))
    _mark_snapshot(meta, snapshots)
    rows = []
    by_segment: dict[str, list[dict]] = {}
    for row in source_rows:
        by_segment.setdefault(str(row.get("segment") or ""), []).append(row)
    for segment_name, segment_rows in by_segment.items():
        strongest = max(
            segment_rows, key=lambda row: abs(float(row.get("pct_change") or 0))
        )
        change = float(strongest.get("pct_change") or 0)
        rows.append(
            {
                "segment": segment_name,
                "symbol": strongest.get("symbol"),
                "change_pct": round(change, 2),
                "bucket": "loser" if change < 0 else "gainer",
            }
        )
    if not rows:
        _mark_no_rows(meta, snapshots, "segment movers")
        return []
    return _decorate_rows(rows, meta)


@app.get("/tt/scan/table")
@widget("table")
def tt_scan_table(request: Request, segment: str = "") -> list[dict[str, object]]:
    """Scan Table — filtered ticker scan results (#1692, #1941).

    Reads the latest ``daily_scan`` snapshot from the store. When a
    ``segment`` filter is provided only matching rows are returned. Returns
    the rows directly (#1271: no ``{"rows": ...}`` envelope); a missing or
    empty snapshot is one ``unavailable`` note row. Read-only.
    """
    _require_auth(request)
    if segment:
        segment = _validate_segment(segment)
    rows, snapshots = _read_snapshot_rows("techtrade.scan", segment=segment)
    meta = _snapshot_meta(
        snapshots,
        expected_segments=(segment,) if segment else tuple(GICS_SECTOR_ETFS),
    )
    _mark_snapshot(meta, snapshots)
    if not rows:
        context = f"scan table{f' segment={segment}' if segment else ''}"
        _mark_no_rows(meta, snapshots, "scan rows")
        rows = _fresh_empty_rows(context) if snapshots else _loud_empty_rows(context)
    return _decorate_rows(rows, meta)


@app.get("/tt/scan/export")
@widget("markdown")
def tt_scan_export(request: Request) -> str:
    """Export button markdown (#1692) — CSV export link for the scan."""
    _require_auth(request)
    rows, snapshots = _read_snapshot_rows("techtrade.plan")
    meta = _snapshot_meta(snapshots, expected_segments=tuple(GICS_SECTOR_ETFS))
    _mark_snapshot(meta, snapshots)
    if rows:
        symbols = ", ".join(
            sorted({str(row["symbol"]) for row in rows if row.get("symbol")})
        )
        return (
            "### Export Scan\n\n"
            f"{_snapshot_markdown_header(meta)}\n\n"
            f"- **Computed:** {meta['computed_at']}\n"
            f"- **Rows:** {len(rows)}\n\n"
            f"- **Symbols:** {symbols or '—'}\n\n"
            "- [Download CSV](#) — snapshot of the current scan table\n"
            "- [Copy JSON](#) — machine-readable copy\n"
        )
    empty_message = (
        "Latest EOD snapshot completed with no materialized plans."
        if snapshots
        else _no_snapshot_message()
    )
    return (
        "### Export Plans\n\n"
        f"{_snapshot_markdown_header(meta)}\n\n"
        f"> {empty_message}\n"
    )


@app.post("/tt/scan/trigger", status_code=202)
def tt_scan_trigger(request: Request) -> dict:
    """Enqueue the TechTrade daily scan job (#1940, #1941).

    Returns ``202 Accepted`` immediately. The job runs in the worker
    process — this endpoint **never** calls ``scan_segments()`` or any
    scan computation directly.
    """
    _require_auth(request)
    try:
        service = get_job_service()
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Jobs service not initialized. Is the worker configured?",
        ) from None

    try:
        run = service.enqueue(
            "techtrade.eod_snapshots",
            {
                "datasets": [
                    "techtrade.movers",
                    "techtrade.scan",
                    "techtrade.plan",
                ]
            },
        )
    except KeyError:
        raise HTTPException(
            status_code=503,
            detail=(
                "techtrade.eod_snapshots job not registered. "
                "Ensure the techtrade job extension is installed."
            ),
        ) from None

    return {"status": "accepted", "run_id": run.run_id, "job_name": run.job_name}


# ---------------------------------------------------------------------------
# F12 Portfolio-management workflow (#1685-#1689) — spec at
# docs/superpowers/specs/2026-07-31-f12-portfolio-workflow-design.md
# ---------------------------------------------------------------------------


_BASKET_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _validate_basket_id(basket_id: str) -> str:
    """Reject XSS/malformed basket_id strings before echoing into responses."""
    if not _BASKET_ID_RE.match(basket_id):
        raise HTTPException(
            status_code=400,
            # Fixed text: the rejected value is never reflected (#1269).
            detail="basket_id must match [A-Za-z0-9_.-]{1,64}",
        )
    return basket_id


# Exception → fixed note allowlist (spec §3 T12.1 P0-3 fix). NEVER return
# str(exc) or repr(exc) — they can carry API keys in URL fragments.
_EXC_NOTE_MAP: dict[str, str] = {
    "TimeoutError": "timeout",
    "ConnectError": "network_unreachable",
    "HTTPStatusError": "http_error",
    "ReadTimeout": "read_timeout",
    "ConnectTimeout": "connect_timeout",
}


# In-memory cache for provider-health probe results. Keys: track name (A/B).
# Value: dict with 'tiers' (list[TierHealth]) and 'checked_at' timestamp.
# 60s TTL per spec §3 T12.1.
_PROVIDER_HEALTH_CACHE: dict[str, dict[str, object]] = {}
_PROVIDER_HEALTH_TTL_S: float = 60.0
#: Provider-health reason in ``PI_DEMO_MODE=only`` (#1274).
_HEALTH_NOT_PROBED = (
    "PI_DEMO_MODE=only: providers are not probed, so no reachability is shown"
)


def _cached_health(track: str) -> list | None:
    """Return cached tier list if still within TTL, else None."""
    entry = _PROVIDER_HEALTH_CACHE.get(track)
    if entry is None:
        return None
    checked_at = entry.get("checked_at", 0.0)
    if not isinstance(checked_at, float):
        return None
    if time.monotonic() - checked_at > _PROVIDER_HEALTH_TTL_S:
        return None
    tiers = entry.get("tiers")
    return tiers if isinstance(tiers, list) else None


def _store_health(track: str, tiers: list) -> None:
    _PROVIDER_HEALTH_CACHE[track] = {
        "tiers": tiers,
        "checked_at": time.monotonic(),
        "checked_at_utc": pv.now_iso(),
    }


async def _probe_tiers_map(
    tiers: tuple[str, ...], budget_s: float
) -> dict[str, TierHealth]:
    """Probe every DISTINCT tier once, concurrently, bounded by ``budget_s``.

    Returns ``{tier: TierHealth}``. Deduping is the #1960 fix: ``cboe`` and
    ``sec`` appear in BOTH fallback tracks, so probing per-track pinged them
    twice per render on the shared httpx client — one probe could time out
    while the other succeeded, rendering the same tier ● in one track and ✕ in
    the other. Probing the union once guarantees a single, consistent verdict
    per tier and halves the concurrent cold burst.

    Uses ``asyncio.gather(..., return_exceptions=True)`` per spec §3 T12.1
    P0-1: a single hanging tier CANNOT block the widget. Each probe already
    has its own 2s timeout (default in ``probe_tier``); the outer budget is
    defence-in-depth.
    """
    distinct = tuple(dict.fromkeys(tiers))
    coros = [probe_tier(t) for t in distinct]
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*coros, return_exceptions=True), timeout=budget_s
        )
    except asyncio.TimeoutError:
        # Overall budget exceeded — mark every tier unknown so the widget
        # shows the cold-cache state loudly.
        return {
            t: TierHealth(name=t, status="unknown", latency_ms=0, note="timeout")
            for t in distinct
        }

    healths: dict[str, TierHealth] = {}
    for tier, res in zip(distinct, results):
        if isinstance(res, TierHealth):
            healths[tier] = res
        else:
            # An exception escaped probe_tier (shouldn't — it catches
            # everything internally — but be defensive).
            healths[tier] = TierHealth(
                name=tier, status="down", latency_ms=0, note="unknown_error"
            )
    return healths


@app.get("/pi/health/providers")
@widget("table")
async def provider_health(request: Request) -> list[dict[str, object]]:
    """Return Provider Health as **table rows** (#1685 + #1715 + #1956 + #1961 + #1976).

    #1976: the widget changed from a truncated ``markdown`` strip to a proper
    ``table``. As an analyst-facing diagnostic, the fallback-chain order, per-tier
    status, and "which tier is serving what" are far more legible as sortable rows
    with status badges than as one crammed markdown line. This function keeps the
    probing behaviour (below) byte-for-byte identical — only the final *assembly*
    changed from a markdown string to a ``list[dict]``.

    Each row: ``{tier, role, status, latency_ms, note, serving}`` where ``serving``
    collapses the #1715 ``_TIER_IN_USE`` ledger into the row of the tier that owns
    each endpoint.

    Behaviour preserved from prior revisions:

    Spec §3 T12.1: non-blocking cold cache (returns 'unknown' immediately),
    60s TTL, exception notes from the allowlist only, never raw exception
    strings. #1715 adds the ``in-use: <tier>`` annotation per endpoint,
    driven by :func:`record_tier_used` calls from retrofitted endpoints.

    #1956: real reachability probers are registered at server startup (see
    :func:`._app._register_health_probers`); the inline cold-cache probe budget
    is 2.5s/3.0s so those HTTP HEADs can populate the 60s cache.

    #1961: Track A only. Every data widget already fetches via Track A, so a
    second ``Track B (free)`` row was pure confusion. The Track B chain stays a
    dormant no-credentials fallback; it is simply no longer surfaced.
    """
    _require_auth(request)

    if pv.demo_mode() == "only":
        # PI_DEMO_MODE=only (#1274): no tier is probed, so no reachability
        # is claimed; every row says so and the table is labelled demo.
        pv.mark(DataState.DEMO, _HEALTH_NOT_PROBED, source=pv.STUB)
        return [
            {
                "tier": tier,
                "role": _TIER_ROLE.get(tier, ""),
                "status": f"{_STATUS_BADGE['unknown']} not probed",
                "latency_ms": 0,
                "note": "demo_mode_only",
                "serving": "",
            }
            for tier in dict.fromkeys(TRACK_A_DEFAULT)
        ]

    # Cold cache: return a fully-``unknown`` strip immediately per spec
    # §T12.1 P0-1. The next request within the TTL window still hits
    # cold-cache until the background refresh completes — that's OK,
    # the widget will simply re-render as soon as data is present.
    def _unknown_strip(tiers: tuple[str, ...]) -> list:
        return [
            TierHealth(
                name=t, status="unknown", latency_ms=0, note="probe_failed_cold_cache"
            )
            for t in tiers
        ]

    track_a = _cached_health("A")
    from_cache = track_a is not None
    if track_a is None:
        # Probe the Track A tiers once (#1961: Track A only). This endpoint is
        # an async route, so we AWAIT the probes on the running event loop — do
        # NOT use asyncio.run() here (#1871): asyncio.run() raises RuntimeError
        # inside uvicorn's running loop *before* the gather runs, which leaks
        # the un-awaited coroutines and forces every call onto the cold-cache
        # 'unknown' fallback. ``_probe_tiers_map`` still dedupes (#1960) so a
        # tier repeated within the track is never pinged twice.
        try:
            health_map = await asyncio.wait_for(
                _probe_tiers_map(TRACK_A_DEFAULT, budget_s=2.5),
                timeout=3.0,
            )
            probed_a = [health_map[t] for t in TRACK_A_DEFAULT]
            _store_health("A", probed_a)
            track_a = probed_a
        except asyncio.TimeoutError:
            # Overall budget exceeded — render the cold-cache 'unknown'
            # rows loudly and try again on the next call (within TTL).
            track_a = track_a or _unknown_strip(TRACK_A_DEFAULT)

    # Per-tier "serving" column: which endpoints this tier currently owns,
    # from the #1715 ledger. Sorted for determinism (mirrors the old markdown).
    def _serving_for(tier: str) -> str:
        eps = sorted(ep for ep, t in _TIER_IN_USE.items() if t == tier)
        return ", ".join(eps)

    def _row(h: object) -> dict[str, object]:
        status = getattr(h, "status", "unknown")
        name = getattr(h, "name", "?")
        badge = _STATUS_BADGE.get(status, "⚪")
        return {
            "tier": name,
            "role": _TIER_ROLE.get(name, ""),
            "status": f"{badge} {status}",
            "latency_ms": getattr(h, "latency_ms", 0),
            # ``note`` is drawn only from the closed allowlist (P0-3): a raw
            # exception string can never reach this field.
            "note": getattr(h, "note", None) or "",
            "serving": _serving_for(name),
        }

    rows = [_row(t) for t in track_a]
    _mark_health(track_a, from_cache)
    return rows


def _mark_health(tiers: list, from_cache: bool) -> None:
    """Record the provider-health table's own data state (#1269)."""
    if all(getattr(h, "status", "unknown") == "unknown" for h in tiers):
        pv.mark(
            DataState.UNAVAILABLE,
            "no reachability probe answered (cold cache or no probers registered)",
            source="health-probes",
        )
    elif from_cache:
        entry = _PROVIDER_HEALTH_CACHE.get("A") or {}
        pv.mark(
            DataState.CACHED,
            f"probe results are cached for up to {_PROVIDER_HEALTH_TTL_S:.0f}s",
            source="health-probes",
            as_of=str(entry.get("checked_at_utc") or pv.UNKNOWN),
        )
    else:
        pv.mark(
            DataState.LIVE,
            "probed at request time",
            source="health-probes",
            as_of=pv.now_iso(),
        )


@app.get("/pi/context/provenance")
@widget(
    "markdown",
    source="provider-health",
    reason="backend serving summary read at request time",
)
async def data_provenance(request: Request) -> str:
    """Return the Data-Provenance strip markdown (#1976).

    A thin, always-on top-chrome bar that answers the analyst's *trust*
    question — is what I'm looking at live, where did it come from, and how
    healthy is the source chain — rather than the DevOps latency question the
    old provider-health strip answered. Three compact fields:

    - **Data mode** — LIVE (fmp_cached/fmp), DELAYED (a snapshot tier), PUBLIC
      (cboe/sec), or ``—`` when nothing has been served through the chain yet.
    - **Serving source** — the tier currently serving the most endpoints, from
      the #1715 ``_TIER_IN_USE`` ledger.
    - **Providers** — healthy/total Track A tiers, from the *cached* health
      probe only (never triggers a new probe → this route stays non-blocking).

    No fiscal "as-of" date is fabricated here: the as-of EOD snapshot layer is
    tracked separately in #1932. Rendering a made-up date would violate the
    loud-empties rule, so we surface real chain state instead.
    """
    _require_auth(request)

    # Serving source = the tier owning the most endpoints in the ledger.
    source = None
    if _TIER_IN_USE:
        source = Counter(_TIER_IN_USE.values()).most_common(1)[0][0]

    # Same classification the endpoint responses use (#1269).
    mode = pv.state_for_tier(source).label if source else "—"

    # Read cached health only — do NOT probe here (keep this route instant).
    cached = _cached_health("A")
    if cached:
        healthy = sum(1 for h in cached if getattr(h, "status", "") == "healthy")
        providers = f"{healthy}/{len(cached)} healthy"
    elif pv.demo_mode() == "only":
        providers = "not probed (demo only)"
    else:
        providers = "probing…"

    src_str = f"`{source}`" if source else "—"
    return (
        f"**Data mode:** {mode}  ·  **Serving source:** {src_str}  ·  "
        f"**Providers:** {providers}"
    )


# Demo basket rows used by the stub. Explicitly separate from any real
# basket definition (which is deferred to #1714).
_DEMO_BASKET_CONSENSUS: list[dict[str, str | float | int]] = [
    {
        "symbol": "AAPL",
        "avg_target": 200.0,
        "buy": 24,
        "hold": 8,
        "sell": 1,
        "consensus": "BUY",
    },
    {
        "symbol": "MSFT",
        "avg_target": 465.0,
        "buy": 28,
        "hold": 4,
        "sell": 0,
        "consensus": "STRONG_BUY",
    },
    {
        "symbol": "GOOGL",
        "avg_target": 210.0,
        "buy": 22,
        "hold": 10,
        "sell": 2,
        "consensus": "BUY",
    },
    {
        "symbol": "NVDA",
        "avg_target": 175.0,
        "buy": 32,
        "hold": 3,
        "sell": 0,
        "consensus": "STRONG_BUY",
    },
    {
        "symbol": "META",
        "avg_target": 530.0,
        "buy": 26,
        "hold": 5,
        "sell": 1,
        "consensus": "BUY",
    },
]


@app.get("/pi/equity/basket-analyst-consensus")
@widget("table", demo="synthetic demo basket")
def equity_basket_analyst_consensus(
    request: Request, basket_id: str = "demo"
) -> list[dict[str, str | float | int]]:
    """Return Basket Analyst Consensus rows (#1687) — aggregated across a basket.

    #1714: real basket resolution now lifted from the 422 gate. Behavior:

    - ``basket_id="demo"`` returns the baked-in demo rows (no auth-scoped
      resolution needed — public reference basket).
    - Any other basket_id is resolved via
      :func:`openbb_portfolio_intel.basket_resolver.resolve_basket` against
      the canonical positions store (MySQL per #1744) — BUT only when
      ``PI_ALLOW_CROSS_USER_BASKET=true`` is set. Otherwise HTTP 403
      (see #1748 security review + #1714's ownership follow-up).
    - Unknown basket_id (no snapshot) raises HTTP 404 loud, never
      silently returns [].

    Authorization posture (#1748 security review): today the bearer-token
    auth model does not carry a per-user identity. That means any caller
    with a valid token could otherwise view ANY user's positions by
    passing that user's id as basket_id (classic IDOR). Until per-user
    session auth lands, non-demo resolution is disabled by default; the
    single-user operator must opt in via the env flag. Cross-cutting
    identity work is tracked in the #1714 follow-up ownership ticket.
    """
    _require_auth(request)
    _validate_basket_id(basket_id)
    if basket_id == "demo":
        return label_rows(_DEMO_BASKET_CONSENSUS, "consensus", CONSENSUS_LABELS)

    if os.environ.get("PI_ALLOW_CROSS_USER_BASKET", "").strip().lower() != "true":
        raise HTTPException(
            status_code=403,
            detail={
                "detail": "basket_authorization_required",
                "message": (
                    "Non-demo basket resolution requires "
                    "PI_ALLOW_CROSS_USER_BASKET=true (single-user operator "
                    "mode) until per-user session auth ships. See #1714 "
                    "ownership follow-up + #1748 security review."
                ),
            },
        )

    try:
        positions = resolve_basket(basket_id)
    except BasketNotFoundError as exc:
        # Fixed message (#1269 security review): the resolver's text names the
        # basket/user id and can carry an internal snapshot id.
        raise HTTPException(
            status_code=404,
            detail={
                "detail": "basket_not_found",
                "message": "No usable positions snapshot exists for this basket.",
            },
        ) from exc
    except ValueError as exc:  # bad basket_id shape (defense-in-depth)
        raise HTTPException(
            status_code=400, detail="basket_id must match [A-Za-z0-9_.-]{1,64}"
        ) from exc

    mark_unavailable(
        "per-symbol consensus is not wired yet; the zero values are placeholders"
    )
    # For each resolved symbol emit a stub consensus row. Per-symbol
    # obb.equity.estimates.consensus() calls will replace this loop as
    # ChainedFetcher tier registrations land (#1715 Phase 2B).
    return [
        {
            "symbol": p.symbol,
            "avg_target": 0.0,
            "buy": 0,
            "hold": 0,
            "sell": 0,
            "consensus": CONSENSUS_LABELS["PENDING"],
            "note": (
                f"weight={p.weight:.4f} — per-symbol consensus wiring is "
                "#1715 Phase 2B"
            ),
        }
        for p in positions
    ]


# ---------------------------------------------------------------------------
# Techtrade Position Workbench (#1696 T13.2)
# ---------------------------------------------------------------------------


@app.get("/tt/position/signal-card")
@widget("markdown")
def tt_position_signal_card(request: Request, symbol: str = "AAPL") -> str:
    """Return Signal Card markdown (#1696) — active signal for a symbol."""
    _require_auth(request)
    sym = _validate_symbol(symbol)
    rows, snapshots = _read_snapshot_rows("techtrade.signals", symbol=sym)
    meta = _snapshot_meta(snapshots, symbol=sym)
    _mark_snapshot(meta, snapshots)
    if not rows:
        message = (
            _fresh_empty_rows(f"signal symbol={sym}")[0]["note"]
            if snapshots
            else _no_snapshot_message()
        )
        return (
            f"## {sym} — Active Signal\n\n{_snapshot_markdown_header(meta)}\n\n"
            f"> {message}"
        )
    signal = rows[0]
    if signal.get("excluded"):
        return (
            f"## {sym} — Active Signal\n\n{_snapshot_markdown_header(meta)}\n\n"
            f"> {signal['note']}"
        )
    return (
        f"## {sym} — Active Signal\n\n"
        f"{_snapshot_markdown_header(meta)}\n\n"
        f"- **Direction:** {str(signal.get('direction', 'unknown')).upper()}\n"
        f"- **Score:** {signal.get('score', '—')}\n"
        f"- **Rank:** {signal.get('rank_in_segment', '—')}"
    )


@app.get("/tt/position/plan-card")
@widget("markdown")
def tt_position_plan_card(request: Request, symbol: str = "AAPL") -> str:
    """Return Plan Card markdown (#1696) — entry/stop/target for a trade."""
    _require_auth(request)
    sym = _validate_symbol(symbol)
    rows, snapshots = _read_snapshot_rows("techtrade.plan", symbol=sym)
    meta = _snapshot_meta(snapshots, symbol=sym)
    _mark_snapshot(meta, snapshots)
    if not rows:
        message = (
            _fresh_empty_rows(f"plan symbol={sym}")[0]["note"]
            if snapshots
            else _no_snapshot_message()
        )
        return (
            f"## {sym} — Trading Plan\n\n{_snapshot_markdown_header(meta)}\n\n"
            f"> {message}"
        )
    plan = rows[0]
    if plan.get("excluded"):
        return (
            f"## {sym} — Trading Plan\n\n{_snapshot_markdown_header(meta)}\n\n"
            f"> {plan['note']}"
        )
    recommendation = plan.get("recommendation")
    values = recommendation if isinstance(recommendation, dict) else plan
    return (
        f"## {sym} — Trading Plan\n\n"
        f"{_snapshot_markdown_header(meta)}\n\n"
        f"- **Entry:** {values.get('entry_price', '—')}\n"
        f"- **Stop:** {values.get('stop_price', '—')}\n"
        f"- **Target:** {values.get('target_price', '—')}\n"
        f"- **R:R:** {values.get('risk_reward', '—')}"
    )


@app.get("/tt/position/order-legs")
@widget("table")
def tt_position_order_legs(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, object]]:
    """Return Order Legs rows (#1696) — proposed order legs for the plan."""
    _require_auth(request)
    sym = _validate_symbol(symbol)
    rows, snapshots = _read_snapshot_rows("techtrade.orders", symbol=sym)
    meta = _snapshot_meta(snapshots, symbol=sym)
    _mark_snapshot(meta, snapshots)
    if not rows:
        rows = (
            _fresh_empty_rows(f"order legs symbol={sym}")
            if snapshots
            else _loud_empty_rows(f"order legs symbol={sym}")
        )
    return _decorate_rows(rows, meta)


@app.get("/tt/position/simulate")
@plotly_chart(techtrade_charts.simulate_figure, demo=techtrade_charts.NO_DEMO)
def tt_position_simulate(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, object]]:
    """Return the simulated P&L trajectory for a symbol's plan (#1696).

    Served as a Plotly line of marked P&L by simulation day; ``raw=true``
    returns the snapshot rows (#1271). Read-only: simulation fills are
    persisted by the snapshot job, never placed from here.
    """
    _require_auth(request)
    sym = _validate_symbol(symbol)
    rows, snapshots = _read_snapshot_rows("techtrade.simulate", symbol=sym)
    meta = _snapshot_meta(snapshots, symbol=sym)
    _mark_snapshot(meta, snapshots)
    if not rows:
        _mark_no_rows(meta, snapshots, "simulation fills")
        return []
    excluded = [row for row in rows if row.get("excluded")]
    if excluded:
        # A halted/delisted symbol has no fills: say so (#1271 review). The
        # exclusion rows stay in ``raw=true``.
        pv.mark(
            DataState.UNAVAILABLE,
            str(excluded[0].get("note") or "symbol excluded from EOD snapshot"),
            source=_SNAPSHOT_SOURCE,
            as_of=meta.get("as_of_session"),
        )
    return _decorate_rows(rows, meta)


# ---------------------------------------------------------------------------
# Techtrade T13.3-T13.7: Validation + Tuning + Audit + Engine + Execute
# ---------------------------------------------------------------------------


@app.get("/tt/validation/verdict")
@widget("table")
def tt_validation_verdict(
    request: Request, symbol: str = "AAPL"
) -> list[dict[str, object]]:
    """Return Validation Verdict rows (#1697) — PBO/DSR/OOS-Sharpe + verdict."""
    _require_auth(request)
    sym = _validate_symbol(symbol)
    rows, snapshots = _read_snapshot_rows("techtrade.validate", symbol=sym)
    meta = _snapshot_meta(snapshots, symbol=sym)
    _mark_snapshot(meta, snapshots)
    if not rows:
        rows = (
            _fresh_empty_rows(f"validation symbol={sym}")
            if snapshots
            else _loud_empty_rows(f"validation symbol={sym}")
        )
    return _decorate_rows(rows, meta)


@app.get("/tt/tuning/report")
@widget("table")
def tt_tuning_report(
    request: Request, symbol: str = "AAPL", segment: str = ""
) -> list[dict[str, object]]:
    """Return the persisted tuning report rows (#1698)."""
    _require_auth(request)
    sym = _validate_symbol(symbol)
    requested_segments, source_snapshots = (
        ([_validate_segment(segment)], []) if segment else _segments_for_symbol(sym)
    )
    rows: list[dict] = []
    snapshots: list[SnapshotRow] = []
    for requested_segment in requested_segments:
        segment_rows, segment_snapshots = _read_snapshot_rows(
            "techtrade.tune", segment=requested_segment
        )
        rows.extend(segment_rows)
        snapshots.extend(segment_snapshots)
    meta = _snapshot_meta(snapshots, symbol=sym)
    _mark_snapshot(meta, snapshots)
    source_meta = _snapshot_meta(source_snapshots, symbol=sym)
    if source_meta.get("earnings_annotation"):
        meta["earnings_annotation"] = source_meta["earnings_annotation"]
    if not rows:
        rows = (
            _fresh_empty_rows(f"tuning symbol={sym}")
            if snapshots
            else _loud_empty_rows(f"tuning symbol={sym}")
        )
    return _decorate_rows(rows, meta)


@app.get("/tt/audit/journal")
@widget("table")
def tt_audit_journal(request: Request, symbol: str = "AAPL") -> list[dict[str, object]]:
    """Return persisted Audit Journal rows (#1699)."""
    _require_auth(request)
    sym = _validate_symbol(symbol)
    rows, snapshots = _read_snapshot_rows("techtrade.audit", symbol=sym)
    meta = _snapshot_meta(snapshots, symbol=sym)
    _mark_snapshot(meta, snapshots)
    if not rows:
        rows = (
            _fresh_empty_rows(f"audit symbol={sym}")
            if snapshots
            else _loud_empty_rows(f"audit symbol={sym}")
        )
    return _decorate_rows(rows, meta)


# Capability matrix for the engine-status widget: (display label, module path
# under ``openbb_techtrade``). Ordered so the operational surfaces the user
# cares about (signals, execution) are visible early. Kept at module scope so
# tests can assert the surfaces without redeclaring them.
_TT_CAPABILITY_MODULES: tuple[tuple[str, str], ...] = (
    ("scan", "engine.scan"),
    ("screener", "engine.screener_router"),
    ("signals", "engine.signals_router"),
    ("plan", "engine.plan_router"),
    ("execution", "engine.execution"),
    ("validation", "validation.validate_router"),
    ("tuning", "tuning.tune_router"),
    ("reporting", "reporting.export_router"),
    ("paper_engine", "execution.paper_engine"),
)


def _render_engine_status() -> str:
    """Render honest, observable techtrade engine status as markdown (#1931).

    Full-wiring of the #1700 stub, which fabricated live state (a running
    scheduler, a fake "NVDA BREAKOUT" signal, a 98.2% cache hit-rate) that
    does not exist — there is no ``openbb_techtrade.engine.status`` module.

    Everything reported here is fast to compute (no network, no heavy
    per-segment OHLCV scan) and reflects what is genuinely observable about
    the installed engine:

    * ``openbb_techtrade`` version + import health;
    * a capability matrix (which engine routers import cleanly);
    * the default confluence preset weights;
    * the configured paper-engine backend (``PI_PAPER_ENGINE``).

    Degrades gracefully when ``openbb_techtrade`` is not installed — same
    discipline as the wired ``/tt/execute/*`` endpoints.
    """
    # pylint: disable=import-outside-toplevel
    try:
        import openbb_techtrade  # noqa: PLC0415
    except ImportError:
        return (
            "## Techtrade Engine Status\n\n"
            "*Engine dependencies not installed. Install `openbb_techtrade` "
            "editable to see live engine status.*"
        )

    import importlib  # noqa: PLC0415

    from openbb_techtrade import config as techtrade_config  # noqa: PLC0415

    version = getattr(openbb_techtrade, "__version__", "unknown")

    # Capability matrix — which engine routers import cleanly.
    cap_lines: list[str] = []
    available = 0
    for label, mod in _TT_CAPABILITY_MODULES:
        try:
            importlib.import_module(f"openbb_techtrade.{mod}")
            cap_lines.append(f"- **{label}:** AVAILABLE")
            available += 1
        except ImportError as exc:
            cap_lines.append(f"- **{label}:** UNAVAILABLE ({type(exc).__name__})")
    total = len(_TT_CAPABILITY_MODULES)

    # Default confluence preset weights (fast, no network).
    try:
        from openbb_techtrade.engine.signals import resolve_preset  # noqa: PLC0415

        weights = resolve_preset("trend_follow")
        preset_line = (
            f"- **Default preset (trend_follow):** trend={weights.trend}, "
            f"momentum={weights.momentum}, volatility={weights.volatility}, "
            f"volume={weights.volume}"
        )
    except (ImportError, AttributeError, ValueError):
        preset_line = "- **Default preset (trend_follow):** unavailable"

    # Paper-engine state — report the CONFIGURED backend, mirroring
    # get_default_engine's ``PI_PAPER_ENGINE`` selector (#1790): only the
    # value ``mysql`` (the default) uses MysqlPaperEngine; every other value
    # uses the file-backed SqlitePaperEngine. We deliberately do NOT
    # instantiate the engine here — that would open the shared fmp_cache
    # MySQL pool (and can create accounts), violating this widget's fast,
    # no-network, side-effect-free contract. For the SQLite file backend a
    # cheap on-disk presence check is meaningful; for the MySQL default there
    # is no local file to stat, so we report the configured backend rather
    # than the misleading "NO SESSION" a bare paper.db check produced on
    # MySQL deployments.
    backend = techtrade_config.paper_engine()
    if backend == "mysql":
        paper_line = (
            "- **Paper engine:** MySQL backend configured "
            f"(`PI_PAPER_ENGINE={backend}`, shared fmp_cache pool) — submit and "
            "read via the Execute Bridge widgets"
        )
    else:
        db_path = techtrade_config.paper_db_path()
        if db_path.exists():
            paper_line = (
                f"- **Paper engine:** SQLite ACTIVE (`{db_path.name}` present — "
                "submit and read via the Execute Bridge widgets)"
            )
        else:
            paper_line = (
                "- **Paper engine:** SQLite NO SESSION (no paper.db yet — submit "
                "a batch via the Execute Bridge to start one)"
            )

    caps_block = "\n".join(cap_lines)
    return (
        "## Techtrade Engine Status\n\n"
        f"**openbb_techtrade** v{version} — "
        f"{available}/{total} engine capabilities available.\n\n"
        "### Capabilities\n\n"
        f"{caps_block}\n\n"
        "### Configuration\n\n"
        f"{preset_line}\n"
        f"{paper_line}\n\n"
        "> Observable engine state (no network). Data-bearing scan / signal / "
        "execution widgets require the async scan-snapshot layer (tracked "
        "separately) before they can render live."
    )


@app.get("/tt/engine/status")
@widget(
    "markdown",
    source="techtrade-engine",
    reason="engine capabilities observed at request time",
)
def tt_engine_status(request: Request) -> str:
    """Return Engine Status markdown (#1931, full-wiring of #1700).

    Honest, observable engine state — version, capability matrix, default
    preset, paper-engine presence — computed without any network call. See
    ``_render_engine_status`` for the rationale behind replacing the
    fabricated stub.
    """
    _require_auth(request)
    return _render_engine_status()


@app.get("/tt/execute/bridge")
@widget(
    "markdown",
    source="backend-config",
    reason="bridge readiness read from backend configuration",
)
def tt_execute_bridge(request: Request, verdict: str = "PASS") -> str:
    """Return Execute Bridge markdown (#1700 T5, wired to real endpoints per #1719).

    Now points readers at the actual write-batch + paper-status endpoints
    that landed in P4 (#1768). The gate semantics remain — verdict=FAIL
    still blocks. The verdict=PASS branch documents the real double-gate
    (env var + explicit confirm) so operators know what's needed to
    trigger a real write.
    """
    _require_auth(request)
    if verdict not in {"PASS", "FAIL"}:
        raise HTTPException(
            status_code=400,
            detail=f"verdict must be PASS or FAIL; got {verdict!r}",
        )
    execute_allowed = (
        os.environ.get("PI_ALLOW_T5_EXECUTE", "").strip().lower() == "true"
    )
    if verdict == "FAIL":
        return (
            "## Execute Bridge: BLOCKED\n\n"
            "Verdict gate: **FAIL** — execution blocked.\n\n"
            "> Re-run T4 validation; only a PASS verdict opens the "
            "write-batch path."
        )
    ready_signal = (
        "🟢 Real writes ENABLED (`PI_ALLOW_T5_EXECUTE=true`)."
        if execute_allowed
        else "🟡 Real writes DISABLED — set `PI_ALLOW_T5_EXECUTE=true` " "to enable."
    )
    return (
        "## Execute Bridge: READY\n\n"
        f"Verdict gate: **PASS** — bridge ready to submit. {ready_signal}\n\n"
        "### Next steps\n\n"
        "1. **Approve a live plan** — `POST /tt/execute/approve-plan` runs "
        "server-side T4 validation and returns a bound approval ID.\n"
        "2. **Write batch** — `POST /tt/execute/write-batch"
        "?verdict=PASS&confirm=yes` for paper mode (triple-gate: env + "
        "verdict + confirm).\n"
        "3. **Choose mode explicitly** — `PI_T5_BROKER_MODE=paper` is the "
        "safe default. Live additionally requires `PI_ALLOW_T5_LIVE=true`, "
        "`PI_T5_LIVE_ACCOUNT_ID`, an injected client, and the exact "
        "batch-bound confirmation phrase.\n"
        "4. **Cancel safely** — `POST /tt/execute/cancel` requires a separate "
        "order-UUID-bound confirmation phrase.\n\n"
        "> See `docs/superpowers/specs/2026-08-03-t5-e2e-test-guide.md` "
        "for the E2E test guide."
    )


@app.get("/tt/execute/paper-status/markdown")
@widget(
    "markdown",
    source="paper-engine",
    reason="paper engine state read at request time",
)
def tt_execute_paper_status_markdown(request: Request) -> str:
    """Render the paper engine snapshot as a markdown widget (#1777).

    Companion to /tt/execute/paper-status (JSON). This endpoint returns a
    markdown-formatted view suitable for the ``tt_execute_paper_status``
    markdown widget — no JS required.

    Fresh install (no paper.db) returns a friendly "nothing yet" message
    rather than an error — same discipline as the JSON version.
    """
    _require_auth(request)
    if pv.demo_mode() == "only":
        # PI_DEMO_MODE=only (#1274): never open the operator's paper engine
        # (MySQL by default), so no real cash, positions or P&L can show.
        pv.mark_unavailable(_PAPER_DEMO_ONLY)
        return f"## Paper Trading Engine\n\n**Unavailable:** {_PAPER_DEMO_ONLY}."

    # pylint: disable=import-outside-toplevel
    try:
        from pathlib import Path  # noqa: PLC0415

        from openbb_techtrade.execution.paper_engine import (  # noqa: PLC0415
            OrderStatus,
            get_default_engine,
        )
    except ImportError:
        return (
            "## Paper Trading Engine\n\n"
            "*T5 dependencies not installed. Install `openbb_techtrade` "
            "editable to see paper engine state.*"
        )

    db_path = Path(
        os.environ.get(
            "PI_PAPER_DB",
            str(Path.home() / ".portfolio_intel" / "paper.db"),
        )
    )
    if os.environ.get("PI_PAPER_ENGINE", "mysql").strip().lower() == "sqlite" and (
        not db_path.exists()
    ):
        return (
            "## Paper Trading Engine\n\n"
            "**No batches submitted yet.**\n\n"
            "Submit a batch via the Execute Bridge widget "
            "(`POST /tt/execute/write-batch`) to see cash, positions, "
            "and P&L here."
        )

    try:
        engine = get_default_engine(
            db_path=db_path,
            allow_fallback=False,
            initialize=False,
        )
    except Exception as exc:  # noqa: BLE001 - any driver/connect failure
        return _paper_engine_unreachable(exc)
    try:
        return _render_paper_status(engine, OrderStatus)
    except Exception as exc:  # noqa: BLE001 - a read on a dropped connection
        return _paper_engine_unreachable(exc)
    finally:
        try:
            # PaperEngine is a typed facade; close() lives on the concrete engine
            # (same as the existing close() calls below).
            engine.close()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - closing a broken engine  # nosec B110
            logger.debug("paper-status: engine close failed")


_PAPER_UNREACHABLE = (
    "the paper engine is unreachable (check PI_PAPER_ENGINE and its database)"
)
#: Paper-status reason in ``PI_DEMO_MODE=only`` (#1274).
_PAPER_DEMO_ONLY = (
    "PI_DEMO_MODE=only: the operator paper engine is not read, and there is "
    "no sample paper account"
)


def _paper_engine_unreachable(exc: BaseException) -> str:
    """Mark the response ``unavailable`` (#1269); never echo the driver text."""
    logger.warning("paper-status: paper engine unreachable (%s)", type(exc).__name__)
    pv.mark_unavailable(_PAPER_UNREACHABLE)
    return f"## Paper Trading Engine\n\n**Unavailable:** {_PAPER_UNREACHABLE}."


def _render_paper_status(engine: Any, order_status: Any) -> str:
    """Return the paper-status markdown for a reachable engine."""
    if not engine.is_initialized():
        return (
            "## Paper Trading Engine\n\n"
            "**No batches submitted yet.**\n\n"
            "Submit a batch via the Execute Bridge widget "
            "(`POST /tt/execute/write-batch`) to see cash, positions, "
            "and P&L here."
        )
    acct = engine.get_account()
    positions = engine.get_positions()
    pending = engine.get_orders(status=order_status.PENDING)
    filled = engine.get_orders(status=order_status.FILLED)

    # Build the markdown body.
    lines: list[str] = [
        "## Paper Trading Engine",
        "",
        f"**Account** {account_display(str(acct.account_id))}",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Starting cash | ${acct.starting_cash} |",
        f"| Cash | ${acct.cash} |",
        f"| Realized P&L | ${acct.realized_pl} |",
        "",
        f"**Positions** ({len(positions)})",
        "",
    ]
    if positions:
        lines.append("| Symbol | Qty | Avg cost | Realized P&L |")
        lines.append("| --- | ---: | ---: | ---: |")
        for p in positions:
            lines.append(
                f"| {p.symbol} | {p.quantity} | ${p.avg_cost} | ${p.realized_pl} |"
            )
    else:
        lines.append("*No open positions.*")
    lines.extend(
        [
            "",
            f"**Orders**: {len(pending)} PENDING, {len(filled)} FILLED",
            "",
            "> Read-only view. Use the Execute Bridge widget to write "
            "new batches; record fills via the widget action or a "
            "Fidelity Activity CSV bulk import (P5).",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# T5 P4 real-execute endpoints (#1768). Wires the widget to the paper
# trading engine + PaperOrderSink shipped in P1/P2/P3.a.
# ---------------------------------------------------------------------------


# Env gate for the whole P4 surface. Off by default in dev, must be
# explicitly opted-in — matches the #1748 auth pattern for basket
# resolution.
_ENV_ALLOW_EXECUTE = "PI_ALLOW_T5_EXECUTE"


def _t5_execute_allowed() -> bool:
    """Return True iff PI_ALLOW_T5_EXECUTE=true is set in the environment."""
    return os.environ.get(_ENV_ALLOW_EXECUTE, "").strip().lower() == "true"


def _build_t5_demo_batch(plan_id: str):
    """Build the deterministic demo batch used by the T5 bridge."""
    from decimal import Decimal  # noqa: PLC0415

    from openbb_techtrade.execution.order_sink import (  # noqa: PLC0415
        OrderBatch,
        OrderTicket,
    )

    return OrderBatch(
        tickets=(
            OrderTicket(
                symbol="MSFT",
                action="Buy",
                quantity=Decimal("10"),
                order_type="Limit",
                limit_price=Decimal("400.00"),
            ),
            OrderTicket(
                symbol="AAPL",
                action="Buy",
                quantity=Decimal("25"),
                order_type="Limit",
                limit_price=Decimal("180.00"),
            ),
            OrderTicket(
                symbol="NVDA",
                action="Buy",
                quantity=Decimal("5"),
                order_type="Limit",
                limit_price=Decimal("130.00"),
            ),
        ),
        plan_id=plan_id or "widget-demo",
        verdict_gate_pass=True,
    )


def register_t5_approved_batch(
    batch: object,
    *,
    mode: str = "paper",
    principal_id: str = "paper",
    broker_id: str | None = None,
    account_id: str = "paper",
    request_sha256: str = "",
) -> None:
    """Persist an immutable, server-approved T4 batch for live execution."""
    from pathlib import Path  # noqa: PLC0415

    from openbb_techtrade.execution.broker_adapter import (  # noqa: PLC0415
        ExecutionMode,
        SqliteExecutionAuditStore,
        get_default_paper_broker_id,
    )

    execution_mode = ExecutionMode(mode)
    if broker_id is None:
        if execution_mode is ExecutionMode.LIVE:
            raise ValueError("live approval registration requires broker_id")
        broker_id = get_default_paper_broker_id()
    plan_id = getattr(batch, "plan_id", "")
    if not plan_id:
        raise ValueError("approved T5 batch requires a non-empty plan_id")
    if getattr(batch, "verdict_gate_pass", False) is not True:
        raise ValueError("approved T5 batch requires verdict_gate_pass=True")
    batch_sha = getattr(batch, "sha256", lambda: "")()
    if not batch_sha:
        raise ValueError("approved T5 batch requires a content SHA")
    store = SqliteExecutionAuditStore(
        Path(
            os.environ.get(
                "PI_T5_EXECUTION_AUDIT_DB",
                str(Path.home() / ".portfolio_intel" / "execution-audit" / "audit.db"),
            )
        )
    )
    try:
        store.register_approved_batch(
            batch,
            mode=execution_mode,
            principal_id=principal_id,
            broker_id=broker_id,
            account_id=account_id,
            request_sha256=request_sha256,
        )
    finally:
        store.close()


def _resolve_t5_approved_batch(
    plan_id: str,
    *,
    mode: str = "paper",
    principal_id: str = "paper",
    broker_id: str | None = None,
    account_id: str = "paper",
    request_sha256: str | None = None,
):
    """Load a server-approved batch from the cross-worker audit database."""
    from pathlib import Path  # noqa: PLC0415

    from openbb_techtrade.execution.broker_adapter import (  # noqa: PLC0415
        ExecutionMode,
        SqliteExecutionAuditStore,
        get_default_paper_broker_id,
    )

    execution_mode = ExecutionMode(mode)
    if broker_id is None:
        if execution_mode is ExecutionMode.LIVE:
            raise ValueError("live approval lookup requires broker_id")
        broker_id = get_default_paper_broker_id()
    store = SqliteExecutionAuditStore(
        Path(
            os.environ.get(
                "PI_T5_EXECUTION_AUDIT_DB",
                str(Path.home() / ".portfolio_intel" / "execution-audit" / "audit.db"),
            )
        )
    )
    try:
        return store.get_approved_batch(
            plan_id,
            mode=execution_mode,
            principal_id=principal_id,
            broker_id=broker_id,
            account_id=account_id,
            request_sha256=request_sha256,
        )
    finally:
        store.close()


async def _build_server_approved_t5_batch(
    plan_request: dict,
    approval_id: str,
):
    """Build a plan from server data, validate it, and return its entry batch."""
    from openbb_techtrade.engine.plan import build_plans  # noqa: PLC0415
    from openbb_techtrade.execution.order_sink import (  # noqa: PLC0415
        OrderBatch,
        tickets_from_orders,
    )
    from openbb_techtrade.validation.backtest_bridge import (  # noqa: PLC0415
        validate_plan,
    )

    allowed = {
        "symbol",
        "segment",
        "preset",
        "as_of",
    }
    unknown = set(plan_request) - allowed
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported approval fields: {sorted(unknown)}",
        )
    symbol = _validate_symbol(str(plan_request.get("symbol", "")))
    plans = await asyncio.to_thread(
        build_plans,
        symbols=[symbol],
        segment=plan_request.get("segment"),
        preset=plan_request.get("preset", "trend_follow"),
        risk=0.01,
        as_of=plan_request.get("as_of"),
    )
    if len(plans) != 1:
        raise HTTPException(
            status_code=400,
            detail="server-side planning did not produce exactly one trade plan",
        )
    validated_plan, report = await validate_plan(plans[0])
    if getattr(report, "verdict", "") != "robust":
        raise HTTPException(
            status_code=400,
            detail="T4 validation did not produce a robust verdict",
        )
    entry_orders = tuple(
        order
        for order in validated_plan.orders
        if getattr(order, "intent", "entry") == "entry"
    )
    tickets = tuple(tickets_from_orders(entry_orders))
    if not tickets:
        raise HTTPException(
            status_code=400,
            detail="validated T4 plan contains no executable entry orders",
        )
    if len(tickets) != len(entry_orders):
        raise HTTPException(
            status_code=400,
            detail="validated T4 plan entry orders are not fully convertible",
        )
    return OrderBatch(
        tickets=tickets,
        plan_id=approval_id,
        verdict_gate_pass=True,
    )


#: Execute-endpoint refusal in ``PI_DEMO_MODE=only`` (#1410).
_EXECUTE_DEMO_ONLY = (
    "demo_only_forbidden: PI_DEMO_MODE=only never opens the operator paper "
    "engine or broker audit store, so this paper action is not available"
)


def _refuse_execute_in_demo_only() -> None:
    """Raise 403 (``X-PI-Data-State: forbidden``) for execute actions in demo-only.

    Must run before any engine, broker adapter or audit store is created.
    """
    if pv.demo_mode() == "only":
        raise HTTPException(status_code=403, detail=_EXECUTE_DEMO_ONLY)


@app.post("/tt/execute/approve-plan")
async def tt_execute_approve_plan(
    request: Request,
    plan: dict,
    approval_request_id: str,
) -> dict:
    """Run the server-owned T4 validation handoff and register its exact batch."""
    _require_auth(request)
    _refuse_execute_in_demo_only()
    from uuid import UUID  # noqa: PLC0415

    from openbb_techtrade.execution.broker_adapter import (  # noqa: PLC0415
        ExecutionGateError,
        ExecutionMode,
        get_default_paper_broker_id,
    )

    try:
        approval_id = f"t4-{UUID(approval_request_id)}"
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail="approval_request_id must be a canonical UUID",
        ) from exc
    try:
        configured_mode = ExecutionMode(
            os.environ.get("PI_T5_BROKER_MODE", "paper").strip()
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"PI_T5_BROKER_MODE is invalid: {exc}",
        ) from exc
    request_sha256 = hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if configured_mode is ExecutionMode.LIVE:
        client = getattr(request.app.state, "t5_live_broker_client", None)
        account_id = os.environ.get("PI_T5_LIVE_ACCOUNT_ID", "")
        if (
            client is None
            or str(getattr(client, "account_id", "")) != account_id
            or not getattr(client, "broker_id", "")
        ):
            raise HTTPException(
                status_code=503,
                detail="live broker identity is not configured for this approval",
            )
        broker_id = str(client.broker_id)
        principal_id = require_live_trading_principal(
            request,
            account_id=account_id,
        ).principal_id
    else:
        broker_id = get_default_paper_broker_id()
        account_id = "paper"
        principal_id = "paper"
    try:
        batch = _resolve_t5_approved_batch(
            approval_id,
            mode=configured_mode.value,
            principal_id=principal_id,
            broker_id=broker_id,
            account_id=account_id,
            request_sha256=request_sha256,
        )
    except ExecutionGateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if batch is None:
        builder = getattr(
            request.app.state,
            "t5_plan_approval_builder",
            _build_server_approved_t5_batch,
        )
        built = await builder(plan, approval_id)
        if getattr(built, "verdict_gate_pass", False) is not True:
            raise HTTPException(
                status_code=403,
                detail="server approval builder returned a non-passing verdict",
            )
        from openbb_techtrade.execution.order_sink import OrderBatch  # noqa: PLC0415

        batch = OrderBatch(
            tickets=built.tickets,
            plan_id=approval_id,
            verdict_gate_pass=True,
            generated_at=built.generated_at,
            pricing=built.pricing,
            pre_execution_positions=built.pre_execution_positions,
            plan_context=built.plan_context,
        )
        try:
            register_t5_approved_batch(
                batch,
                mode=configured_mode.value,
                principal_id=principal_id,
                broker_id=broker_id,
                account_id=account_id,
                request_sha256=request_sha256,
            )
        except ExecutionGateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "plan_id": batch.plan_id,
        "batch_sha": batch.sha256(),
        "verdict": "PASS",
        "broker_id": broker_id,
        # #1271 review: the id field is redacted; the confirmation phrase
        # below must still name the account the gateway binds it to.
        "account_id": account_display(account_id),
        "principal_id": principal_id,
        "confirmation": (
            f"SUBMIT {configured_mode.value.upper()} {broker_id} {account_id} "
            f"{principal_id} {batch.plan_id} {batch.sha256()}"
        ),
    }


@app.post("/tt/execute/write-batch")
def tt_execute_write_batch(  # pylint: disable=too-many-return-statements
    request: Request,
    verdict: str = "",
    confirm: str = "",
    plan_id: str = "",
) -> dict:
    """T5 P4 — write a demo batch to disk + submit to paper engine.

    Double-gate: verdict must be PASS AND the caller must send
    ``confirm=yes`` (an explicit-confirm string, not a boolean flag).
    The confirm string is deliberately unusual so a stray reload of a
    misconfigured page can't accidentally trigger a write.

    Third gate: ``PI_ALLOW_T5_EXECUTE=true`` env var. Off by default so
    dev deployments don't accidentally spawn paper.db files. Matches
    the auth-gate pattern from #1748.

    Returns a dict with:
      - ``batch_sha`` — 8-char short SHA
      - ``csv_path`` / ``xlsx_path`` — the written files, ``~``-relative or by
        file name (never the absolute operator path, #1271)
      - ``order_ids`` — list of PENDING orders now in the paper engine
      - ``next_step`` — a human-legible next-action hint

    The batch content is a fixed demo (3-symbol basket) for this phase;
    real integration with T4's plan output is a follow-up.
    """
    _require_auth(request)
    _refuse_execute_in_demo_only()

    if not _t5_execute_allowed():
        raise HTTPException(
            status_code=403,
            detail=(
                "t5_execute_not_allowed: set PI_ALLOW_T5_EXECUTE=true "
                "to enable the real T5 write path. Default OFF to prevent "
                "accidental disk writes from dev deployments."
            ),
        )
    if verdict != "PASS":
        raise HTTPException(
            status_code=400,
            detail=(
                f"verdict_gate_blocked: verdict={verdict!r}; write-batch "
                "requires verdict=PASS. Rerun the plan validation first."
            ),
        )
    if os.environ.get("PI_T5_BROKER_MODE", "paper").strip() == "paper" and not confirm:
        raise HTTPException(
            status_code=400,
            detail=(
                "explicit_confirm_required: pass confirm=yes or the approval's "
                "exact confirmation phrase to acknowledge "
                "this paper submission. A stray reload without confirm=yes "
                "is intentionally rejected."
            ),
        )

    # Deferred imports so the widget backend loads cleanly even when
    # techtrade isn't installed (matches basket_resolver pattern from
    # #1714).
    # pylint: disable=import-outside-toplevel
    try:
        from pathlib import Path  # noqa: PLC0415

        from openbb_techtrade.execution.broker_adapter import (  # noqa: PLC0415
            ExecutionConfigurationError,
            ExecutionGateError,
            ExecutionGateway,
            ExecutionMode,
            ExecutionSubmissionError,
            SqliteExecutionAuditStore,
            UnknownSubmissionStateError,
            get_default_broker_adapter,
            get_default_paper_broker_id,
        )
        from openbb_techtrade.execution.order_sink import (  # noqa: PLC0415
            PaperOrderSink,
        )
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail=(
                f"t5_dependencies_missing: {exc}. Install openbb_techtrade "
                "editable to enable the T5 execute endpoints."
            ),
        ) from exc

    try:
        mode = ExecutionMode(os.environ.get("PI_T5_BROKER_MODE", "paper").strip())
        if mode is ExecutionMode.LIVE:
            account_id = os.environ.get("PI_T5_LIVE_ACCOUNT_ID", "")
            live_client = getattr(request.app.state, "t5_live_broker_client", None)
            if live_client is None:
                raise ExecutionConfigurationError(
                    "live mode requires an injected broker client"
                )
            principal_id = require_live_trading_principal(
                request,
                account_id=account_id,
            ).principal_id
            adapter = get_default_broker_adapter(
                mode=mode,
                account_id=account_id,
                live_client=live_client,
            )
            broker_id = adapter.broker_id
            batch = _resolve_t5_approved_batch(
                plan_id,
                mode=mode.value,
                principal_id=principal_id,
                broker_id=adapter.broker_id,
                account_id=adapter.account_id,
            )
            if batch is None or not batch.verdict_gate_pass:
                raise ExecutionGateError(
                    "live execution requires a server-side T4 approval "
                    "bound to plan_id"
                )
        else:
            principal_id = "paper"
            broker_id = get_default_paper_broker_id()
            account_id = "paper"
            batch = (
                _resolve_t5_approved_batch(
                    plan_id,
                    mode=mode.value,
                    broker_id=broker_id,
                    account_id=account_id,
                )
                if plan_id
                else _build_t5_demo_batch("")
            )
            if batch is None:
                raise ExecutionGateError(
                    "paper execution plan_id has no server-side T4 approval"
                )
    except ExecutionGateError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, ExecutionConfigurationError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"t5_execution_configuration_error: {exc}",
        ) from exc

    expected_confirmation = (
        f"SUBMIT {mode.value.upper()} {broker_id} {account_id} "
        f"{principal_id} {batch.plan_id} {batch.sha256()}"
    )
    if mode is ExecutionMode.PAPER and confirm not in {"yes", expected_confirmation}:
        raise HTTPException(
            status_code=400,
            detail="explicit_confirm_required: confirmation does not match approval",
        )
    resolved_confirmation = (
        expected_confirmation
        if mode is ExecutionMode.PAPER and confirm == "yes"
        else confirm
    )
    if resolved_confirmation != expected_confirmation:
        raise HTTPException(
            status_code=403,
            detail="explicit confirmation did not match the approved batch",
        )
    if mode is ExecutionMode.PAPER:
        adapter = get_default_broker_adapter(
            mode=mode,
            account_id=account_id,
        )

    audit_path = Path(
        os.environ.get(
            "PI_T5_EXECUTION_AUDIT_DB",
            str(Path.home() / ".portfolio_intel" / "execution-audit" / "audit.db"),
        )
    )
    audit_store = SqliteExecutionAuditStore(audit_path)
    gateway = ExecutionGateway(
        adapter=adapter,
        audit_store=audit_store,
        configured_mode=mode,
        execute_enabled=_t5_execute_allowed(),
        live_enabled=os.environ.get("PI_ALLOW_T5_LIVE", "").strip().lower() == "true",
        principal_id=principal_id,
    )
    try:
        gateway.validate_submission(
            batch,
            verdict=verdict,
            confirmation=resolved_confirmation,
        )
        out_dir = Path(
            os.environ.get(
                "PI_T5_EXECUTE_OUTPUT_DIR",
                str(Path.home() / ".portfolio_intel" / "order_batches"),
            )
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        artifact_dir = (
            out_dir
            / f"approval-{hashlib.sha256(batch.plan_id.encode()).hexdigest()[:16]}"
            if plan_id
            else out_dir
        )
        artifact_dir.mkdir(parents=True, exist_ok=True)
        sink = PaperOrderSink(artifact_dir)
        art = sink.write_batch(batch)
        receipt = gateway.submit(
            batch,
            verdict=verdict,
            confirmation=resolved_confirmation,
        )
    except ExecutionGateError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except UnknownSubmissionStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ExecutionSubmissionError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": str(exc),
                "submission_id": str(exc.receipt.submission_id),
                "status": exc.receipt.status.value,
            },
        ) from exc
    finally:
        audit_store.close()
        engine = getattr(adapter, "engine", None)
        if engine is not None:
            engine.close()

    return {
        "batch_sha": batch.sha_short(),
        # #1271 review: name the written files home-relative or by file name;
        # the files stay where the sink wrote them.
        "csv_path": display_db_path(Path(art.csv_path).resolve()),
        "xlsx_path": display_db_path(Path(art.xlsx_path).resolve()),
        "submission_id": str(receipt.submission_id),
        "mode": receipt.mode.value,
        "broker_id": receipt.broker_id,
        "account_id": account_display(str(receipt.account_id)),
        "principal_id": receipt.principal_id,
        "status": receipt.status.value,
        "order_uuids": [str(order.order_uuid) for order in receipt.orders],
        "order_ids": [order.broker_order_id for order in receipt.orders],
        "next_step": (
            "Review the durable audit receipt and broker acknowledgements. "
            "Paper fills remain operator-recorded; live status comes from the "
            "injected broker client."
        ),
    }


@app.post("/tt/execute/cancel")
def tt_execute_cancel(
    request: Request,
    order_uuid: str,
    confirm: str = "",
) -> dict:
    """Cancel one audited paper/live order through the configured adapter."""
    _require_auth(request)
    _refuse_execute_in_demo_only()
    try:
        from pathlib import Path  # noqa: PLC0415
        from uuid import UUID  # noqa: PLC0415

        from openbb_techtrade.execution.broker_adapter import (  # noqa: PLC0415
            CancellationError,
            ExecutionConfigurationError,
            ExecutionError,
            ExecutionGateError,
            ExecutionGateway,
            ExecutionMode,
            SqliteExecutionAuditStore,
            UnknownSubmissionStateError,
            get_default_broker_adapter,
        )
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail=(
                f"t5_dependencies_missing: {exc}. Install openbb_techtrade "
                "editable to enable the T5 execute endpoints."
            ),
        ) from exc

    try:
        parsed_uuid = UUID(order_uuid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid order UUID") from exc

    try:
        mode = ExecutionMode(os.environ.get("PI_T5_BROKER_MODE", "paper").strip())
        account_id = (
            os.environ.get("PI_T5_LIVE_ACCOUNT_ID", "")
            if mode is ExecutionMode.LIVE
            else "paper"
        )
        principal_id = (
            require_live_trading_principal(request, account_id=account_id).principal_id
            if mode is ExecutionMode.LIVE
            else "paper"
        )
        adapter = get_default_broker_adapter(
            mode=mode,
            account_id=account_id,
            live_client=getattr(request.app.state, "t5_live_broker_client", None),
            initialize=False,
        )
    except (ValueError, ExecutionConfigurationError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"t5_execution_configuration_error: {exc}",
        ) from exc

    audit_store = SqliteExecutionAuditStore(
        Path(
            os.environ.get(
                "PI_T5_EXECUTION_AUDIT_DB",
                str(Path.home() / ".portfolio_intel" / "execution-audit" / "audit.db"),
            )
        )
    )
    gateway = ExecutionGateway(
        adapter=adapter,
        audit_store=audit_store,
        configured_mode=mode,
        execute_enabled=_t5_execute_allowed(),
        live_enabled=os.environ.get("PI_ALLOW_T5_LIVE", "").strip().lower() == "true",
        principal_id=principal_id,
    )
    try:
        receipt = gateway.cancel(parsed_uuid, confirmation=confirm)
    except ExecutionGateError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except UnknownSubmissionStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CancellationError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ExecutionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        audit_store.close()
        engine = getattr(adapter, "engine", None)
        if engine is not None:
            engine.close()
    return {
        "order_uuid": str(receipt.order_uuid),
        "broker_order_id": receipt.broker_order_id,
        "status": receipt.status,
        "updated_at": receipt.updated_at.isoformat(),
    }


@app.get("/tt/execute/paper-status")
def tt_execute_paper_status(request: Request) -> dict:
    """T5 P4 — read the paper trading engine's current state.

    No writes. No env-gate needed (read-only endpoints are safe even
    when execute is disabled). Returns:

    - ``account`` — cash, realized_pl, starting_cash
    - ``positions`` — current positions (symbol, qty, avg_cost)
    - ``pending_order_count`` — how many PENDING orders await fills
    - ``filled_order_count`` — how many orders have been FILLED so far

    Returns an empty state (no positions, no orders) if the paper DB
    doesn't exist yet — that's the natural "no batches submitted yet"
    state, not an error.
    """
    _require_auth(request)
    if pv.demo_mode() == "only":
        # PI_DEMO_MODE=only (#1274): the operator paper engine is not opened.
        return {
            "account": None,
            "positions": [],
            "pending_order_count": 0,
            "filled_order_count": 0,
            "data_state": DataState.UNAVAILABLE.value,
            "note": _PAPER_DEMO_ONLY,
        }

    # pylint: disable=import-outside-toplevel
    try:
        from pathlib import Path  # noqa: PLC0415

        from openbb_techtrade.execution.paper_engine import (  # noqa: PLC0415
            OrderStatus,
            get_default_engine,
        )
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"t5_dependencies_missing: {exc}.",
        ) from exc

    db_path = Path(
        os.environ.get(
            "PI_PAPER_DB",
            str(Path.home() / ".portfolio_intel" / "paper.db"),
        )
    )
    # If the DB doesn't exist, return an empty snapshot (fresh install).
    if os.environ.get("PI_PAPER_ENGINE", "mysql").strip().lower() == "sqlite" and (
        not db_path.exists()
    ):
        return {
            "account": None,
            "positions": [],
            "pending_order_count": 0,
            "filled_order_count": 0,
            "note": "No paper.db yet — submit a batch via /tt/execute/write-batch",
        }

    engine = get_default_engine(
        db_path=db_path,
        allow_fallback=False,
        initialize=False,
    )
    try:
        if not engine.is_initialized():
            return {
                "account": None,
                "positions": [],
                "pending_order_count": 0,
                "filled_order_count": 0,
                "note": "No initialized paper ledger yet",
            }
        acct = engine.get_account()
        positions = engine.get_positions()
        pending = len(engine.get_orders(status=OrderStatus.PENDING))
        filled = len(engine.get_orders(status=OrderStatus.FILLED))
        return {
            "account": {
                # #1271: the same redaction as the Markdown variant (#1269).
                "account_id": account_display(str(acct.account_id)),
                "cash": str(acct.cash),
                "realized_pl": str(acct.realized_pl),
                "starting_cash": str(acct.starting_cash),
            },
            "positions": [
                {
                    "symbol": p.symbol,
                    "quantity": str(p.quantity),
                    "avg_cost": str(p.avg_cost),
                    "realized_pl": str(p.realized_pl),
                }
                for p in positions
            ],
            "pending_order_count": pending,
            "filled_order_count": filled,
        }
    finally:
        engine.close()
