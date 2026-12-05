"""Analytics for a real account scope's weights (#1494).

Pure functions over :class:`~openbb_portfolio_intel.basket_resolver.ScopeWeights`
plus two data seams (company profile, daily price history) that default to the
``fmp_cached`` provider. Unknown stays unknown: a symbol without a sector is
reported as ``Unclassified`` (its weight is kept, never dropped or zeroed), and
a risk figure the history cannot support is ``None``, never ``0``.
"""

from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from openbb_portfolio_intel.basket_resolver import ScopeWeights

logger = logging.getLogger(__name__)

UNCLASSIFIED = "Unclassified"
TOP_N = 25
# Risk is computed on the largest holdings; the rest of the book is left out.
RISK_SYMBOLS = 25
MIN_RETURNS = 30
TRADING_DAYS = 252
BENCHMARK = "SPY"

ProfileLookup = Callable[[str], dict[str, Any]]
PriceHistory = Callable[[str], list[dict[str, Any]]]


def default_profile(symbol: str) -> dict[str, Any]:
    """Return the cached company profile row (``{}`` on a provider failure)."""
    # pylint: disable=import-outside-toplevel
    from openbb_portfolio_intel.widget_backend import tier_calls

    try:
        return tier_calls._fetch_profile(symbol)  # pylint: disable=protected-access
    except Exception:  # noqa: BLE001 - one bad symbol must not blank the book
        logger.info("profile lookup failed for one symbol")
        return {}


def default_history(symbol: str) -> list[dict[str, Any]]:
    """Return cached daily price rows (``[]`` on a provider failure)."""
    # pylint: disable=import-outside-toplevel
    from openbb_portfolio_intel.widget_backend import tier_calls

    try:
        return tier_calls._fetch_price_history_rows(  # pylint: disable=protected-access
            symbol
        )
    except Exception:  # noqa: BLE001
        logger.info("price history lookup failed for one symbol")
        return []


@dataclass(frozen=True)
class Grouped:
    """Weights grouped by a profile field."""

    rows: list[dict[str, float | str]]
    unclassified: float  # weight with no value for the field


def group_weights(
    scope: ScopeWeights, field: str, key: str, profile: ProfileLookup
) -> Grouped:
    """Sum scope weights by the profile ``field``; ``key`` names the row key."""
    totals: dict[str, float] = {}
    for symbol, _name, weight in scope.weights:
        value = profile(symbol).get(field)
        label = str(value).strip() if value else UNCLASSIFIED
        totals[label] = totals.get(label, 0.0) + weight
    ordered = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))
    return Grouped(
        rows=[{key: label, "weight": weight} for label, weight in ordered],
        unclassified=totals.get(UNCLASSIFIED, 0.0),
    )


def top_holdings(scope: ScopeWeights, n: int = TOP_N) -> list[dict[str, Any]]:
    """Return the ``n`` largest holdings as top-25 rows."""
    return [
        {"symbol": symbol, "name": name, "effective_weight": weight, "rank": rank}
        for rank, (symbol, name, weight) in enumerate(scope.weights[:n], start=1)
    ]


def hhi(scope: ScopeWeights) -> float:
    """Herfindahl-Hirschman index of the scope's weights."""
    return sum(w * w for _s, _n, w in scope.weights)


def _closes(rows: Sequence[dict[str, Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in rows:
        day, close = row.get("date"), row.get("close")
        try:
            value = float(close)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if day is not None and value > 0 and not math.isnan(value):
            out[str(day)[:10]] = value
    return out


def _returns(closes: dict[str, float]) -> dict[str, float]:
    days = sorted(closes)
    return {
        days[i]: closes[days[i]] / closes[days[i - 1]] - 1.0
        for i in range(1, len(days))
    }


@dataclass(frozen=True)
class RiskResult:
    """Portfolio risk figures; ``None`` is unknown, never zero."""

    vol_annualized_pct: float | None
    var_95_1d_pct: float | None
    beta_spy: float | None
    coverage: float  # share of the book the figures cover
    vol_series: list[dict[str, float | str]]


def _vol(values: Sequence[float]) -> float:
    return statistics.stdev(values) * math.sqrt(TRADING_DAYS) * 100.0


def risk(scope: ScopeWeights, history: PriceHistory) -> RiskResult | None:
    """Compute book risk from the largest holdings' price history.

    Returns ``None`` when fewer than :data:`MIN_RETURNS` aligned daily returns
    exist. The covered symbols are renormalized; ``coverage`` says how much of
    the book that is.
    """
    series: list[tuple[float, dict[str, float]]] = []
    for symbol, _name, weight in scope.weights[:RISK_SYMBOLS]:
        rets = _returns(_closes(history(symbol)))
        if rets:
            series.append((weight, rets))
    if not series:
        return None
    days = set.intersection(*(set(r) for _w, r in series))
    ordered = sorted(days)
    if len(ordered) < MIN_RETURNS:
        return None
    covered = sum(w for w, _r in series)
    port = [sum(w / covered * r[d] for w, r in series) for d in ordered]
    recent = port[-TRADING_DAYS:]
    var = sorted(recent)[int(0.05 * len(recent))] * 100.0
    bench = _returns(_closes(history(BENCHMARK)))
    beta: float | None = None
    pairs = [(p, bench[d]) for p, d in zip(port, ordered) if d in bench]
    if len(pairs) >= MIN_RETURNS:
        xs = [b for _p, b in pairs]
        ys = [p for p, _b in pairs]
        var_b = statistics.variance(xs)
        if var_b > 0:
            mx, my = statistics.fmean(xs), statistics.fmean(ys)
            cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (len(xs) - 1)
            beta = cov / var_b
    vol_series: list[dict[str, float | str]] = []
    for i in range(max(59, len(ordered) - 120), len(ordered)):
        vol_series.append(
            {
                "date": ordered[i],
                "vol_20d": round(_vol(port[i - 19 : i + 1]), 2),
                "vol_60d": round(_vol(port[i - 59 : i + 1]), 2),
            }
        )
    return RiskResult(
        vol_annualized_pct=_vol(recent),
        var_95_1d_pct=var,
        beta_spy=beta,
        coverage=covered,
        vol_series=vol_series,
    )
