"""Portfolio Manager factor exposures on real holdings (#1503, AC-12).

Each Group-by bucket and the Total (the same constant-weight baskets as
:mod:`.risk`) is regressed on a small ETF factor set over one year of daily,
split-adjusted price returns from fmp_cached (read-only):

==========  ============  ====================================================
factor      proxy         used when
==========  ============  ====================================================
market      SPY           always required (without it every row is unknown)
size        IWM - SPY     IWM and SPY both have split-adjusted prices
value       IWD - IWF     IWD and IWF both have split-adjusted prices
==========  ============  ====================================================

OLS with an intercept. Each row shows the betas, R² and the observation count
(aligned daily returns). Fewer than :data:`risk.MIN_RETURNS` aligned returns:
``unknown`` with a reason, never a 0 beta. A factor whose proxy is missing is
not fitted (its beta is null) and the reason says which proxy is missing.

Served by the import-wizard backend behind its bearer-token gate:
``/pm/risk_factors`` (``pm_rk_factor`` table) and ``/pm/risk_factor_summary``
(AI context). Bucket labels are masked; logs carry counts only.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date
from typing import Any

from . import risk
from .rollup import Holding, Rollup, compute, mask_label

LOG = logging.getLogger("portfolio_utils.pm")

VIEWS = ("risk_factors", "risk_factor_summary")
MARKET = "SPY"
# (factor, long proxy, short proxy or None)
FACTORS: tuple[tuple[str, str, str | None], ...] = (
    ("market", MARKET, None),
    ("size", "IWM", MARKET),
    ("value", "IWD", "IWF"),
)
PROXIES = ("SPY", "IWM", "IWD", "IWF")
BASIS = f"{risk.PRICE_BASIS}, daily, OLS with intercept"


def price_data_from_env() -> risk.PriceData | None:
    """Return the fmp_cached reader (see :func:`risk.price_data_from_env`)."""
    return risk.price_data_from_env()


def ols(
    y: Sequence[float], xs: Sequence[Sequence[float]]
) -> tuple[float, list[float], float | None] | None:
    """OLS of ``y`` on the factor columns ``xs`` with an intercept.

    Returns ``(alpha, betas, r2)``, or None when the factors are flat or
    collinear or there are too few observations. ``r2`` is None when ``y``
    is flat.
    """
    n, k = len(y), len(xs)
    if k == 0 or n <= k + 1 or any(len(x) != n for x in xs):
        return None
    ybar = sum(y) / n
    means = [sum(x) / n for x in xs]
    cx = [[v - m for v in x] for x, m in zip(xs, means)]
    cy = [v - ybar for v in y]
    # Centered normal equations, augmented: [X'X | X'y].
    a = [
        [sum(p * q for p, q in zip(cx[i], cx[j])) for j in range(k)]
        + [sum(p * q for p, q in zip(cx[i], cy))]
        for i in range(k)
    ]
    scale = max((a[i][i] for i in range(k)), default=0.0)
    if scale <= 0:
        return None
    for col in range(k):
        piv = col
        for r in range(col + 1, k):
            if abs(a[r][col]) > abs(a[piv][col]):
                piv = r
        if abs(a[piv][col]) <= 1e-12 * scale:
            return None
        a[col], a[piv] = a[piv], a[col]
        for r in range(k):
            if r != col:
                f = a[r][col] / a[col][col]
                a[r] = [u - f * v for u, v in zip(a[r], a[col])]
    betas = [a[i][k] / a[i][i] for i in range(k)]
    alpha = ybar - sum(b * m for b, m in zip(betas, means))
    sst = sum(v * v for v in cy)
    sse = sum(
        (cy[t] - sum(b * cx[i][t] for i, b in enumerate(betas))) ** 2 for t in range(n)
    )
    return alpha, betas, (1.0 - sse / sst) if sst > 0 else None


def _factor_returns(
    market: risk.Market,
) -> tuple[dict[str, dict[str, float]], list[str]]:
    """Return ``{factor: {date: return}}`` for the usable factors, and notes."""
    usable = {
        s
        for s in PROXIES
        if len(market.returns.get(s) or {}) >= risk.MIN_RETURNS
        and s not in market.unadjusted
    }
    out: dict[str, dict[str, float]] = {}
    notes: list[str] = []
    for name, long, short in FACTORS:
        legs = [s for s in (long, short) if s]
        missing = [s for s in legs if s not in usable]
        if missing:
            notes.append(
                f"{name} factor not fitted: no split-adjusted prices for "
                f"{', '.join(missing)}"
            )
            continue
        a = market.returns[long]
        b: dict[str, float] = market.returns[short] if short else {}
        out[name] = {d: a[d] - b.get(d, 0.0) for d in a if not short or d in b}
    return out, notes


def _empty_row(label: str, status: str, reason: str) -> dict[str, Any]:
    row: dict[str, Any] = {"series": label, "status": status, "reason": reason}
    row.update({f"beta_{name}": None for name, _, _ in FACTORS})
    row.update({"r2": None, "observations": 0, "factors": "", "basis": BASIS})
    return row


def _row(
    label: str, series: risk.Series, factors: dict[str, dict[str, float]]
) -> dict[str, Any]:
    if not series.known:
        return _empty_row(label, series.status, series.reason)
    if "market" not in factors:
        return _empty_row(
            label, "unknown", f"market proxy {MARKET} has no split-adjusted prices"
        )
    names = list(factors)
    days = sorted(set(series.returns).intersection(*(set(factors[f]) for f in names)))
    if len(days) < risk.MIN_RETURNS:
        why = f"{len(days)} aligned daily returns < {risk.MIN_RETURNS}"
        return _empty_row(
            label, "unknown", "; ".join(x for x in (why, series.reason) if x)
        )
    fit = ols(
        [series.returns[d] for d in days],
        [[factors[f][d] for d in days] for f in names],
    )
    if fit is None:
        return _empty_row(label, "unknown", "factor returns are flat or collinear")
    _, betas, r2 = fit
    row = _empty_row(label, series.status, series.reason)
    row.update({f"beta_{f}": round(b, 6) for f, b in zip(names, betas)})
    row.update(
        {
            "r2": round(r2, 6) if r2 is not None else None,
            "observations": len(days),
            "factors": ", ".join(names),
        }
    )
    return row


def analyse(result: Rollup, prices: risk.PriceData | None, as_of: str) -> dict:
    """Factor document of a rollup: one row per basket (Total first)."""
    start, end = risk.window(as_of)
    held = {
        h.symbol
        for h in result.holdings
        if h.value is not None and h.value > 0 and not risk.is_cash(h)
    }
    market = risk.read_market(prices, sorted(held | set(PROXIES)), start, end)
    total = risk.basket(risk.TOTAL, result.holdings, market)
    calendar = total.dates[1:] if total.known else None
    buckets: dict[str, list[Holding]] = {}
    for h in result.holdings:
        buckets.setdefault(h.bucket(result.group_by), []).append(h)
    series = [(risk.TOTAL, total)] + [
        (
            mask_label(g.name) or "",
            risk.basket(g.name, buckets.get(g.name, []), market, calendar),
        )
        for g in result.all_groups()
    ]
    factors, notes = _factor_returns(market)
    if market.status != "ok":
        notes = [market.reason]
    rows = [_row(label, s, factors) for label, s in series]
    statuses = [r["status"] for r in rows]
    prices_end = total.dates[-1] if total.known else None
    if prices_end:
        lag = (date.fromisoformat(end) - date.fromisoformat(prices_end)).days
        if lag > risk.STALE_DAYS:
            statuses.append("stale")
            notes.insert(0, f"prices end {prices_end}, {lag} days before {end}")
    if market.status == "ok" and "market" not in factors:
        statuses.append("unknown")
    LOG.info(
        "pm factors %s: %d rows (%d unknown), %d factors",
        result.group_by,
        len(rows),
        sum(1 for r in rows if r["status"] in ("unknown", "unavailable")),
        len(factors),
    )
    return {
        "as_of": end,
        "window_start": start,
        "prices_end": prices_end,
        "group_by": result.group_by,
        "basis": BASIS,
        "status": max(statuses, key=risk.STATUS_ORDER.index, default="unknown"),
        "reason": "; ".join(notes),
        "factors": list(factors),
        "proxies": {name: [s for s in (a, b) if s] for name, a, b in FACTORS},
        "positions_as_of": result.positions_as_of,
        "rows": rows,
    }


def render_result(
    result: Rollup, view: str, _params: dict[str, str], prices: risk.PriceData | None
) -> Any:
    """One factor view of an already computed rollup."""
    if view not in VIEWS:
        raise KeyError(view)
    doc = analyse(result, prices, result.as_of)
    if view == "risk_factors":
        return doc["rows"]
    return doc


def render(target: Any, view: str, params: dict[str, str]) -> Any:
    """Output of one view. KeyError: unknown view; ValueError: bad params."""
    if view not in VIEWS:
        raise KeyError(view)
    text = (params.get("as_of") or "").strip()
    as_of = (date.fromisoformat(text[:10]) if text else date.today()).isoformat()
    result = compute(
        target,
        group_by=params.get("group_by", ""),
        as_of=as_of,
        household_id=params.get("household_id", ""),
        account_scope=params.get("account_scope", ""),
    )
    return render_result(result, view, params, price_data_from_env())
