"""Market breadth from cached EOD bars only (#1508).

Breadth for an index universe (the S&P 500 constituents cache) is computed
from the daily bars already in ``equity_historical``. Nothing here fetches
from FMP: a symbol without cached bars counts as *missing*, one whose last
bar is older than the breadth date counts as *lagging*, and neither is ever
read as a zero move.

Every row carries ``status``:

* ``ok``: the counts are current and cover at least ``MIN_COVERAGE`` of the
  universe;
* ``partial``: current, but fewer names covered than ``MIN_COVERAGE``;
* ``stale``: the newest cached session is more than one trading session
  behind the expected one (the values are the real counts as of ``as_of``);
* ``unavailable``: no data for this metric; ``value`` and ``pct`` are null.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from typing import Any, NamedTuple

from openbb_fmp_cached.utils.database import execute_query
from openbb_fmp_cached.utils.trading_days import previous_trading_day

logger = logging.getLogger(__name__)

SMA_WINDOW = 50
HIGH_LOW_SESSIONS = 252  # today plus the prior 251 sessions (52 weeks)
LOOKBACK_CALENDAR_DAYS = 380  # covers 252 sessions plus holidays
MIN_COVERAGE = 0.9
READ_CHUNK = 100
UNIVERSES = ("sp500",)

METRICS = (
    "Advancers",
    "Decliners",
    "Unchanged",
    "Above 50-day average",
    "New 52-week highs",
    "New 52-week lows",
    "Up volume share",
    "Coverage",
)


class Bar(NamedTuple):
    """One cached daily bar."""

    date: date
    close: float
    volume: float | None


def _row(  # pylint: disable=too-many-arguments
    metric: str,
    value: float | None,
    of: int | None,
    *,
    as_of: date | None,
    status: str,
    note: str = "",
    pct: float | None = None,
) -> dict[str, Any]:
    if pct is None and value is not None and of:
        pct = round(100.0 * value / of, 2)
    return {
        "metric": metric,
        "value": value,
        "of": of,
        "pct": pct,
        "as_of": as_of.isoformat() if as_of else None,
        "status": status,
        "note": note,
    }


def unavailable_rows(note: str) -> list[dict[str, Any]]:
    """Return one ``unavailable`` row per metric (no values, never zeros)."""
    return [
        _row(m, None, None, as_of=None, status="unavailable", note=note)
        for m in METRICS
    ]


def compute_breadth(  # pylint: disable=too-many-locals,too-many-branches
    universe: Sequence[str],
    bars: Mapping[str, Sequence[Bar]],
    *,
    as_of: date,
    expected_session: date,
) -> list[dict[str, Any]]:
    """Count breadth over ``universe`` from cached ``bars``, as of a date.

    ``expected_session`` is the latest trading day on or before ``as_of``;
    breadth whose newest session is older than the session before it is
    stale. Pure: no I/O.
    """
    series: dict[str, list[Bar]] = {}
    for symbol in universe:
        kept = sorted(
            (
                b
                for b in bars.get(symbol, ())
                if b.date <= as_of and b.close is not None
            ),
            key=lambda b: b.date,
        )
        if kept:
            series[symbol] = kept
    if not series:
        logger.warning(
            "market breadth: no cached bars for %d universe names on or before %s",
            len(universe),
            as_of,
        )
        return unavailable_rows("no cached daily bars for the universe")

    breadth_date = max(s[-1].date for s in series.values())
    at_date = {sym: s for sym, s in series.items() if s[-1].date == breadth_date}
    # The prior session is the previous cached date most names share (newest
    # on a tie). A name whose previous bar is older (a gap in its cache) is
    # not compared: a multi-day move is never read as a one-day one.
    prior_dates = Counter(s[-2].date for s in at_date.values() if len(s) > 1)
    prior_session = (
        max(prior_dates, key=lambda d: (prior_dates[d], d)) if prior_dates else None
    )
    current = {
        sym: s
        for sym, s in at_date.items()
        if len(s) > 1 and s[-2].date == prior_session
    }
    gapped = len(at_date) - len(current)
    lagging = sum(1 for s in series.values() if s[-1].date < breadth_date)
    missing = len(universe) - len(series)

    adv = dec = unch = 0
    up_vol = down_vol = 0.0
    vol_known = False
    above = above_of = 0
    highs = lows = hl_of = 0
    for s in current.values():
        last, prev = s[-1], s[-2]
        if last.close > prev.close:
            adv += 1
        elif last.close < prev.close:
            dec += 1
        else:
            unch += 1
        if last.volume is not None and last.close != prev.close:
            vol_known = True
            if last.close > prev.close:
                up_vol += last.volume
            else:
                down_vol += last.volume
        if len(s) >= SMA_WINDOW:
            above_of += 1
            window = [b.close for b in s[-SMA_WINDOW:]]
            if last.close > sum(window) / SMA_WINDOW:
                above += 1
        if len(s) >= HIGH_LOW_SESSIONS:
            hl_of += 1
            prior = [b.close for b in s[-HIGH_LOW_SESSIONS:-1]]
            if last.close > max(prior):
                highs += 1
            elif last.close < min(prior):
                lows += 1

    compared = len(current)
    covered = compared / len(universe) if universe else 0.0
    if breadth_date < previous_trading_day(expected_session):
        status = "stale"
    elif covered < MIN_COVERAGE:
        status = "partial"
    else:
        status = "ok"
    if compared == 0:
        logger.warning(
            "market breadth: %d names cached but none comparable on %s",
            len(series),
            breadth_date,
        )

    def count(metric: str, value: int, of: int, note: str = "") -> dict[str, Any]:
        if of == 0:
            return _row(
                metric,
                None,
                None,
                as_of=breadth_date,
                status="unavailable",
                note=note or "no name has enough cached history",
            )
        return _row(metric, value, of, as_of=breadth_date, status=status, note=note)

    total_vol = up_vol + down_vol
    if vol_known and total_vol > 0:
        up_volume = _row(
            "Up volume share",
            round(up_vol),
            None,
            pct=round(100.0 * up_vol / total_vol, 2),
            as_of=breadth_date,
            status=status,
            note="share of advancing plus declining volume",
        )
    else:
        up_volume = _row(
            "Up volume share",
            None,
            None,
            as_of=breadth_date,
            status="unavailable",
            note="no cached volume for the movers",
        )
    return [
        count("Advancers", adv, compared),
        count("Decliners", dec, compared),
        count("Unchanged", unch, compared),
        count(
            "Above 50-day average",
            above,
            above_of,
            f"of names with {SMA_WINDOW}+ sessions",
        ),
        count("New 52-week highs", highs, hl_of),
        count("New 52-week lows", lows, hl_of),
        up_volume,
        _row(
            "Coverage",
            compared,
            len(universe),
            as_of=breadth_date,
            status=status,
            note=(
                f"{lagging} lagging, {missing} missing, "
                f"{gapped} without the prior session"
            ),
        ),
    ]


# --- cache readers (cache only, never FMP) ------------------------------------


def read_universe(universe: str) -> list[str]:
    """Return the active constituents of ``universe`` from the cache table."""
    if universe not in UNIVERSES:
        raise ValueError(f"unsupported breadth universe: {universe}")
    # pylint: disable=import-outside-toplevel
    from openbb_fmp_cached.models.index_constituents import _read_from_cache

    return [row["symbol"] for row in _read_from_cache(universe) if row.get("symbol")]


_BARS_SQL = """
SELECT symbol, date, close, volume
FROM equity_historical
WHERE symbol IN ({placeholders})
AND date BETWEEN %s AND %s
AND interval_type = '1d'
AND adjustment_type = 'splits_only'
AND is_valid = TRUE
AND (is_filled IS NULL OR is_filled = FALSE)
ORDER BY symbol, date
"""


def _chunks(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def read_cached_bars(
    symbols: Sequence[str], start: date, end: date
) -> dict[str, list[Bar]]:
    """Read cached daily bars for ``symbols`` (holiday fills and null closes dropped)."""
    out: dict[str, list[Bar]] = {}
    for chunk in _chunks(list(symbols), READ_CHUNK):
        sql = _BARS_SQL.format(placeholders=", ".join(["%s"] * len(chunk)))
        for row in execute_query(sql, (*chunk, start, end)) or []:
            if row.get("close") is None or row.get("date") is None:
                continue
            volume = row.get("volume")
            out.setdefault(row["symbol"], []).append(
                Bar(
                    row["date"],
                    float(row["close"]),
                    float(volume) if volume is not None else None,
                )
            )
    return out


def breadth_window(as_of: date) -> tuple[date, date]:
    """Return the cached-bar window read for breadth as of ``as_of``."""
    return as_of - timedelta(days=LOOKBACK_CALENDAR_DAYS), as_of
