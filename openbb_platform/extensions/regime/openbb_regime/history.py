"""Day-by-day regime history with the classifier's inputs (#1508).

One row per SPY session, newest first. Each row carries the confirmed
regime (with the detector's hysteresis, as of that day), the raw daily
signal and its inputs: SPY close, its 200-day average, the gap between
them and the VIX close. A missing input stays ``None`` and its signal
``UNKNOWN``; nothing is filled with 0.

Row ``status``:

* ``ok``: classified from current data;
* ``unknown``: not enough history (or inputs) to classify;
* ``stale``: the newest SPY bar is more than ``STALE_AFTER_DAYS`` calendar
  days older than the requested ``as_of`` (a long weekend is not stale);
* ``unavailable``: the bars could not be fetched (route level).
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

import pandas as pd

from openbb_regime.detector import (
    _SPY_TREND_LOOKBACK,
    MarketRegime,
    _classify_raw,
    detect_market_regime,
)

STALE_AFTER_DAYS = 4
MAX_SESSIONS = 520


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) else out


def _normalise(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "date" in out.columns:
        out = out.set_index("date")
    out.index = pd.to_datetime(out.index).tz_localize(None).normalize()
    return out.sort_index()


def unavailable_row(as_of: date, reason: str) -> dict[str, Any]:
    """Return the single row served when the bars cannot be fetched."""
    return {
        "date": as_of.isoformat(),
        "regime": MarketRegime.UNKNOWN.value,
        "daily_signal": MarketRegime.UNKNOWN.value,
        "spy_close": None,
        "spy_sma200": None,
        "spy_vs_sma200_pct": None,
        "vix_close": None,
        "status": "unavailable",
        "note": reason,
    }


def regime_history(  # pylint: disable=too-many-locals
    spy_df: pd.DataFrame,
    vix_df: pd.DataFrame,
    *,
    sessions: int,
    as_of: date,
) -> list[dict[str, Any]]:
    """Return the regime for the last ``sessions`` SPY sessions up to ``as_of``."""
    sessions = max(1, min(int(sessions), MAX_SESSIONS))
    spy = _normalise(spy_df)
    vix = _normalise(vix_df)
    cutoff = pd.Timestamp(as_of)
    spy = spy.loc[spy.index <= cutoff]
    vix = vix.loc[vix.index <= cutoff]
    if spy.empty or "close" not in spy.columns:
        return [unavailable_row(as_of, "no SPY bars on or before as_of")]
    sma = spy["close"].rolling(_SPY_TREND_LOOKBACK).mean()
    vix_close = (
        vix["close"].reindex(spy.index)
        if "close" in vix.columns
        else pd.Series(float("nan"), index=spy.index)
    )
    newest = spy.index[-1].date()
    stale = (as_of - newest).days > STALE_AFTER_DAYS
    rows: list[dict[str, Any]] = []
    for day in reversed(spy.index[-sessions:]):
        close = _num(spy.at[day, "close"])
        avg = _num(sma.at[day])
        vix_val = _num(vix_close.at[day])
        signal = _classify_raw(
            close if close is not None else float("nan"),
            avg if avg is not None else float("nan"),
            vix_val if vix_val is not None else float("nan"),
        )
        regime = detect_market_regime(spy, vix, as_of=day)
        status = "ok"
        if regime is MarketRegime.UNKNOWN:
            status = "unknown"
        elif stale:
            status = "stale"
        gap = (
            round(100.0 * (close - avg) / avg, 2) if close is not None and avg else None
        )
        rows.append(
            {
                "date": day.date().isoformat(),
                "regime": regime.value,
                "daily_signal": signal.value,
                "spy_close": close,
                "spy_sma200": round(avg, 4) if avg is not None else None,
                "spy_vs_sma200_pct": gap,
                "vix_close": vix_val,
                "status": status,
                "note": "",
            }
        )
    return rows
