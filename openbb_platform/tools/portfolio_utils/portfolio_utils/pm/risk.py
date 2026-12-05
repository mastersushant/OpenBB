"""Portfolio Manager risk analytics on real holdings (#1503, AC-12).

Correlation and drawdown of the AC-09 rollup's holdings, grouped by the
header's ``group_by`` pivot, over one year of daily closes from fmp_cached
(``equity_historical``, read-only). Served by the import-wizard backend behind
its bearer-token gate, under ``/pm/<view>``:

=====================  ==============  =========================================
view                   widget          output
=====================  ==============  =========================================
``risk_correlation``   ``pm_rk_corr``  heatmap: pairwise return correlation of
                                       the pivot's buckets (``level=bucket``) or
                                       of the largest holdings (``holding``)
``risk_drawdown``      ``pm_rk_dd``    lines: drawdown from the running peak of
                                       managed assets (Total) and each bucket
``risk_summary``       (AI context)    JSON: top correlations, max drawdown and
                                       its peak / trough / recovery dates
=====================  ==============  =========================================

Method: a constant-weight historical simulation. Each basket (a bucket, or the
Total) holds its CURRENT holdings at their current market-value weights,
rebalanced daily, over the trading days that every priced member shares. Cash
(``CASH`` / bank balances) is flat. This is the risk of today's mix, not the
realized history of the account (that needs ``fetch_position_history``).

Every series carries a ``status``:

* ``ok``: every holding with a known value is priced (or is cash);
* ``partial``: computed, but some holdings are excluded (no prices, too short
  a history, unknown value); ``reason`` counts them and ``covered_weight`` is
  the share of the basket's known value that is included;
* ``unknown``: nothing to compute on (no priced holding, or fewer than
  :data:`MIN_RETURNS` overlapping daily returns); values are null, never 0;
* ``unavailable``: the price store is not configured or could not be read.

Bucket labels are masked (:func:`rollup.mask_label`); logs carry counts only.
Factor exposures (``pm_rk_factor``) and stress scenarios (``pm_rk_stress``)
are not built yet.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

from .rollup import CASH_SYMBOL, Holding, Rollup, compute, mask_label

LOG = logging.getLogger("portfolio_utils.pm")

LOOKBACK_DAYS = 365
MIN_RETURNS = 60  # fewer overlapping daily returns: unknown
TOP_HOLDINGS = 12  # holdings on the holding-level correlation matrix
TOTAL = "Total"
LEVELS = ("bucket", "holding")
VIEWS = ("risk_correlation", "risk_drawdown", "risk_summary")
STATUS_ORDER = ("ok", "partial", "unknown", "unavailable")
PREFERRED_ADJUSTMENT = "splits_only"

Closes = dict[str, list[tuple[str, float]]]


class PriceData(Protocol):  # pylint: disable=too-few-public-methods
    """Daily closes per symbol, oldest first, within ``[start, end]`` (ISO)."""

    def closes(self, symbols: list[str], start: str, end: str) -> Closes:
        """Return ``{symbol: [(date, close), ...]}``; absent symbols omitted."""


class SqlPriceData:  # pylint: disable=too-few-public-methods
    """Read-only fmp_cached reader for ``equity_historical`` daily closes.

    Valid, non-filled ``1d`` rows only. One adjustment type per symbol:
    ``splits_only`` when present, else the one with the most rows (never a
    mix, which would put jumps in the series).
    """

    def __init__(self, target: Any) -> None:
        self.target = target

    def closes(self, symbols: list[str], start: str, end: str) -> Closes:
        """Return the daily closes of ``symbols`` between ``start`` and ``end``."""
        by: dict[str, dict[str, dict[str, float]]] = {}
        for at in range(0, len(symbols), 500):
            chunk = symbols[at : at + 500]
            marks = ", ".join(["%s"] * len(chunk))
            conn = self.target.connect()
            try:
                cur = self.target.cursor(conn)
                cur.execute(
                    "SELECT symbol, date, close, adjustment_type "  # noqa: S608
                    f"FROM equity_historical WHERE symbol IN ({marks}) "  # nosec B608
                    "AND date >= %s AND date <= %s AND interval_type = '1d' "
                    "AND is_valid = 1 AND close IS NOT NULL "
                    "AND COALESCE(is_filled, 0) = 0",
                    (*chunk, start, end),
                )
                for sym, day, close, adj in cur.fetchall():
                    key = day.isoformat() if isinstance(day, date) else str(day)[:10]
                    by.setdefault(str(sym), {}).setdefault(str(adj), {})[key] = float(
                        close
                    )
            finally:
                conn.close()
        out: Closes = {}
        for sym, kinds in by.items():
            pick = (
                PREFERRED_ADJUSTMENT
                if PREFERRED_ADJUSTMENT in kinds
                else max(sorted(kinds), key=_counter(kinds))
            )
            out[sym] = sorted(kinds[pick].items())
        return out


def _counter(kinds: dict[str, dict[str, float]]) -> Callable[[str], int]:
    return lambda k: len(kinds[k])


def price_data_from_env() -> PriceData | None:
    """Return the fmp_cached reader for ``PM_FMP_CACHE_DATABASE`` (None if unset)."""
    database = os.environ.get("PM_FMP_CACHE_DATABASE", "").strip()
    if not database:
        return None
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard.publish import mysql_target

    return SqlPriceData(mysql_target(database))


# -- primitives ------------------------------------------------------------------------
def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Sample correlation of two equal-length series (None: undefined)."""
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return max(-1.0, min(1.0, sxy / math.sqrt(sxx * syy)))


@dataclass
class Drawdown:
    """Drawdown of a level series from its running peak (fractions, <= 0)."""

    curve: list[float]
    max_drawdown: float
    peak: str | None
    trough: str | None
    recovered: str | None


def drawdown(dates: Sequence[str], levels: Sequence[float]) -> Drawdown:
    """Drawdown curve, the deepest drawdown and its peak, trough and recovery."""
    curve: list[float] = []
    peak_at, peak = 0, levels[0]
    worst_dd, worst_at, worst_peak = 0.0, 0, 0
    for i, level in enumerate(levels):
        if level > peak:
            peak, peak_at = level, i
        dd = level / peak - 1.0
        curve.append(dd)
        if dd < worst_dd:
            worst_dd, worst_at, worst_peak = dd, i, peak_at
    if worst_dd == 0.0:
        return Drawdown(curve, 0.0, None, None, None)
    recovered = next(
        (
            dates[i]
            for i in range(worst_at + 1, len(levels))
            if levels[i] >= levels[worst_peak]
        ),
        None,
    )
    return Drawdown(curve, worst_dd, dates[worst_peak], dates[worst_at], recovered)


def daily_returns(closes: list[tuple[str, float]]) -> tuple[dict[str, float], dict]:
    """Return ``{date: return}`` and ``{date: previous close date}``."""
    rets: dict[str, float] = {}
    prev_of: dict[str, str] = {}
    last: tuple[str, float] | None = None
    for day, close in closes:
        if close is None or close <= 0:
            continue
        if last is not None:
            rets[day] = close / last[1] - 1.0
            prev_of[day] = last[0]
        last = (day, close)
    return rets, prev_of


# -- baskets ---------------------------------------------------------------------------
def _is_cash(h: Holding) -> bool:
    return h.symbol == CASH_SYMBOL or h.source == "bank"


def _plural(n: int, text: str) -> str:
    head, _, tail = text.partition(" ")
    return f"{n} {head}{'' if n == 1 else 's'} {tail}"


@dataclass
class Series:  # pylint: disable=too-many-instance-attributes
    """One basket's simulated daily returns and their drawdown."""

    name: str  # raw label (masked on output)
    status: str
    reason: str = ""
    covered_weight: float | None = None
    returns: dict[str, float] = field(default_factory=dict)
    dates: list[str] = field(default_factory=list)
    levels: list[float] = field(default_factory=list)

    @property
    def known(self) -> bool:
        """Whether the series was computed (ok or partial)."""
        return self.status in ("ok", "partial")

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready row: max drawdown and its dates (null when unknown)."""
        dd = drawdown(self.dates, self.levels) if self.known else None
        return {
            "status": self.status,
            "reason": self.reason,
            "covered_weight": (
                round(self.covered_weight, 6)
                if self.covered_weight is not None
                else None
            ),
            "max_drawdown": round(dd.max_drawdown, 6) if dd else None,
            "peak": dd.peak if dd else None,
            "trough": dd.trough if dd else None,
            "recovered": dd.recovered if dd else None,
            "observations": len(self.returns) if self.known else 0,
            "start": self.dates[0] if self.known else None,
            "end": self.dates[-1] if self.known else None,
        }


@dataclass
class Market:
    """Per-symbol daily returns over the window, as read from the price store."""

    returns: dict[str, dict[str, float]]
    prev_of: dict[str, dict[str, str]]
    status: str = "ok"
    reason: str = ""


def basket(  # pylint: disable=too-many-locals
    name: str,
    members: Iterable[Holding],
    market: Market,
    calendar: list[str] | None = None,
) -> Series:
    """Simulate one basket at its current weights (see the module docstring)."""
    if market.status != "ok":
        return Series(name, market.status, market.reason)
    members = list(members)
    unknown = [h for h in members if h.value is None]
    cash = sum(h.value for h in members if h.value is not None and _is_cash(h))
    priced = [
        h for h in members if h.value is not None and h.value > 0 and not _is_cash(h)
    ]
    missing = [h for h in priced if not market.returns.get(h.symbol)]
    short = [
        h
        for h in priced
        if h not in missing and len(market.returns[h.symbol]) < MIN_RETURNS
    ]
    covered = [h for h in priced if h not in missing and h not in short]
    notes = [
        _plural(len(missing), "holding without prices") if missing else "",
        (
            _plural(
                len(short),
                f"holding with too short a history (<{MIN_RETURNS} " "daily returns)",
            )
            if short
            else ""
        ),
        _plural(len(unknown), "holding with unknown value") if unknown else "",
    ]
    reason = "; ".join(n for n in notes if n)
    known_value = sum(h.value for h in members if h.value is not None and h.value > 0)
    if covered:
        common = set.intersection(*(set(market.returns[h.symbol]) for h in covered))
        days = sorted(common)
    elif cash > 0 and calendar:
        days = list(calendar)  # an all-cash basket is flat on the Total's days
    else:
        return Series(name, "unknown", reason or "no holdings with a known value")
    if len(days) < MIN_RETURNS:
        why = f"overlapping history {len(days)} < {MIN_RETURNS} daily returns"
        return Series(name, "unknown", "; ".join(x for x in (why, reason) if x))
    total = sum(h.value or 0.0 for h in covered) + cash
    weights = [((h.value or 0.0) / total, market.returns[h.symbol]) for h in covered]
    rets = {d: sum(w * r[d] for w, r in weights) for d in days}
    base = (
        market.prev_of[covered[0].symbol][days[0]] if covered else days[0]
    )  # the close before the first return
    levels, level = [1.0], 1.0
    for d in days:
        level *= 1.0 + rets[d]
        levels.append(level)
    return Series(
        name,
        "partial" if reason else "ok",
        reason,
        covered_weight=total / known_value if known_value else None,
        returns=rets,
        dates=[base] + days if covered else [days[0]] + days,
        levels=levels,
    )


def _market(prices: PriceData | None, symbols: list[str], start: str, end: str):
    if prices is None:
        return Market(
            {}, {}, "unavailable", "price data not configured (PM_FMP_CACHE_DATABASE)"
        )
    try:
        closes = prices.closes(symbols, start, end)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("pm risk: price read failed: %s", type(exc).__name__)
        return Market(
            {}, {}, "unavailable", f"price read failed ({type(exc).__name__})"
        )
    rets, prev = {}, {}
    for sym in symbols:
        rets[sym], prev[sym] = daily_returns(closes.get(sym) or [])
    return Market(rets, prev)


def _corr(a: dict[str, float], b: dict[str, float]) -> tuple[float | None, int]:
    days = sorted(set(a) & set(b))
    if len(days) < MIN_RETURNS:
        return None, len(days)
    got = pearson([a[d] for d in days], [b[d] for d in days])
    return (round(got, 6) if got is not None else None), len(days)


def _worst(statuses: Iterable[str]) -> str:
    return max(statuses, key=STATUS_ORDER.index, default="unknown")


def window(as_of: str) -> tuple[str, str]:
    """Return the ISO ``(start, end)`` of the lookback window ending at ``as_of``."""
    end = date.fromisoformat(as_of[:10])
    return (end - timedelta(days=LOOKBACK_DAYS)).isoformat(), end.isoformat()


def _holdings(result: Rollup, market: Market) -> list[tuple[str, Series]]:
    """Return the largest holdings by value (symbols aggregated across accounts)."""
    values: dict[str, float] = {}
    for h in result.holdings:
        if h.value is not None and h.value > 0 and not _is_cash(h):
            values[h.symbol] = values.get(h.symbol, 0.0) + h.value
    top = sorted(values, key=lambda s: (-values[s], s))[:TOP_HOLDINGS]
    out = []
    for sym in top:
        rets = market.returns.get(sym) or {}
        if market.status != "ok":
            series = Series(sym, market.status, market.reason)
        elif len(rets) < MIN_RETURNS:
            series = Series(sym, "unknown", f"{len(rets)} daily returns")
        else:
            series = Series(sym, "ok", returns=rets)
        out.append((sym, series))
    return out


def analyse(
    result: Rollup,
    prices: PriceData | None,
    as_of: str,
    level: str = "bucket",
) -> dict[str, Any]:
    """Risk document of a rollup: correlations and drawdowns (see module doc)."""
    if level not in LEVELS:
        raise ValueError(f"level must be one of {', '.join(LEVELS)}")
    start, end = window(as_of)
    symbols = sorted(
        {
            h.symbol
            for h in result.holdings
            if h.value is not None and h.value > 0 and not _is_cash(h)
        }
    )
    market = _market(prices, symbols, start, end)
    total = basket(TOTAL, result.holdings, market)
    calendar = total.dates[1:] if total.known else None
    buckets: dict[str, list[Holding]] = {}
    for h in result.holdings:
        buckets.setdefault(h.bucket(result.group_by), []).append(h)
    series = [(TOTAL, total)] + [
        (
            mask_label(g.name) or "",
            basket(g.name, buckets.get(g.name, []), market, calendar),
        )
        for g in result.all_groups()
    ]
    labelled = series[1:] if level == "bucket" else _holdings(result, market)
    pairs: list[dict[str, Any]] = []
    for i, (la, sa) in enumerate(labelled):
        for lb, sb in labelled[i + 1 :]:
            corr, n = (
                _corr(sa.returns, sb.returns) if sa.known and sb.known else (None, 0)
            )
            pairs.append({"a": la, "b": lb, "correlation": corr, "observations": n})
    pairs.sort(key=lambda p: (p["correlation"] is None, -abs(p["correlation"] or 0.0)))
    status = _worst(s.status for _, s in series)
    LOG.info(
        "pm risk %s/%s: %d series (%d unknown, %d partial), %d of %d symbols priced",
        result.group_by,
        level,
        len(series),
        sum(1 for _, s in series if s.status in ("unknown", "unavailable")),
        sum(1 for _, s in series if s.status == "partial"),
        sum(1 for s in symbols if len(market.returns.get(s) or {}) >= MIN_RETURNS),
        len(symbols),
    )
    return {
        "as_of": end,
        "window_start": start,
        "group_by": result.group_by,
        "level": level,
        "method": "current weights, daily rebalanced, 1y daily closes",
        "status": status,
        "reason": total.reason,
        "positions_as_of": result.positions_as_of,
        "positions_status": result.status,
        "config_version": result.config_version,
        "correlations": pairs,
        "drawdowns": {lbl: s.as_dict() for lbl, s in series},
        "_series": labelled,  # dropped before output (curves for the figures)
        "_all": series,
    }


# -- figures -----------------------------------------------------------------------------
def _title(text: str, doc: dict[str, Any]) -> dict[str, Any]:
    status = doc["status"]
    why = f": {doc['reason']}" if status != "ok" and doc["reason"] else ""
    return {"text": f"{text} · {doc['window_start']} to {doc['as_of']} · {status}{why}"}


def _correlation_figure(doc: dict[str, Any]) -> dict[str, Any]:
    labelled: list[tuple[str, Series]] = doc["_series"]
    names = [lbl for lbl, _ in labelled]
    lookup = {
        frozenset((p["a"], p["b"])): p["correlation"] for p in doc["correlations"]
    }
    z = [
        [
            (1.0 if s.known else None) if a == b else lookup.get(frozenset((a, b)))
            for b in names
        ]
        for a, s in labelled
    ]
    trace = {
        "type": "heatmap",
        "x": names,
        "y": names,
        "z": z,
        "zmin": -1,
        "zmax": 1,
        "colorscale": "RdBu",
    }
    what = "buckets" if doc["level"] == "bucket" else "largest holdings"
    return {
        "data": [trace],
        "layout": {"title": _title(f"Return correlation of {what} (1y daily)", doc)},
    }


def _drawdown_figure(doc: dict[str, Any]) -> dict[str, Any]:
    traces = []
    for lbl, s in doc["_all"]:
        if not s.known:
            continue
        dd = drawdown(s.dates, s.levels)
        traces.append(
            {
                "type": "scatter",
                "mode": "lines",
                "name": f"{lbl} (max {dd.max_drawdown:.1%})",
                "x": s.dates,
                "y": [round(v * 100, 2) for v in dd.curve],
            }
        )
    unknown = sum(1 for _, s in doc["_all"] if not s.known)
    title = _title("Drawdown from peak (%)", doc)
    if unknown and traces:
        title["text"] += f" · {unknown} series unknown"
    return {"data": traces, "layout": {"title": title, "yaxis": {"ticksuffix": "%"}}}


def render_result(
    result: Rollup, view: str, params: dict[str, str], prices: PriceData | None
) -> Any:
    """One risk view of an already computed rollup."""
    if view not in VIEWS:
        raise KeyError(view)
    level = (params.get("level") or "bucket").strip()
    doc = analyse(result, prices, result.as_of, level)
    if view == "risk_correlation":
        return _correlation_figure(doc)
    if view == "risk_drawdown":
        return _drawdown_figure(doc)
    return {k: v for k, v in doc.items() if not k.startswith("_")}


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
