"""Per-asset-class trading calendars for cache gap detection (#1304).

FMP serves crypto, forex, index and commodity bars through the same chart
endpoints, so the cached equity fetchers can be asked for symbols that do
not follow the NYSE session calendar:

* ``crypto`` trades 24x7, including weekends and US holidays.
* ``forex`` trades 24x5: it closes Friday 17:00 New York time and reopens
  Sunday 17:00 (the first bar is labelled 17:05). Daily bars do not exist
  for Dec 25 and Jan 1, and intraday bars are absent from Dec 31 17:00 to
  Jan 1 16:00.
* ``equity`` (the default, and anything not recognised) keeps the NYSE
  behaviour that the gap detectors have always used.

Behaviour settled from recorded FMP snapshots
(``tests/fixtures/fmp_24h``, 2026-11-28): bar timestamps are naive New York
wall time; crypto majors and forex majors are dense; exotic forex pairs omit
no-trade bars; holiday periods are thin.

Classification uses symbol lists bundled from FMP's ``cryptocurrency-list``
and ``forex-list`` (``assets/fmp_24h_symbols.json``, no runtime call).
Anything unknown stays on the equity calendar so existing behaviour cannot
change.
"""

from __future__ import annotations

import json
import logging
import time as _time
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal, NamedTuple

logger = logging.getLogger(__name__)

AssetClass = Literal["equity", "crypto", "forex"]

_FOREX_CLOSE_WEEKDAY = 4  # Friday
_FOREX_OPEN_WEEKDAY = 6  # Sunday
_FOREX_SESSION_TIME = time(17)  # 17:00 America/New_York
_FOREX_NEW_YEAR_REOPEN = time(16)  # Jan 1 16:00 America/New_York
# (month, day) with no forex daily bar.
_FOREX_HOLIDAYS = frozenset({(12, 25), (1, 1)})
# (month, day) whose intraday bars are thin: holes there are not gaps.
_FOREX_THIN_DAYS = frozenset({(12, 24), (12, 25), (12, 31), (1, 1)})

_ASSET_FILE = Path(__file__).resolve().parent.parent / "assets" / "fmp_24h_symbols.json"

# Pairs whose bars are dense in the recordings; every other pair is treated
# as sparse because FMP omits no-trade bars for it (USDTRY: 17h hole midweek).
_DENSE_FIAT = frozenset(
    {"USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "SEK", "NOK", "DKK"}
)
_FIAT_CODES = _DENSE_FIAT | frozenset(
    {
        "PLN", "CZK", "HUF", "TRY", "ZAR", "MXN", "SGD", "HKD", "CNH", "CNY",
        "ILS", "THB", "KRW", "INR", "BRL", "RUB",
    }
)  # fmt: skip

# Crypto pairs whose 5min bars were recorded with zero missing bars over a
# full week (2025-01-06..10, 1440 bars each): BTC, ETH, SOL, XRP, AVAX. Every
# other token omits no-trade bars (ADAUSD 19h hole, DOGEUSD 20h, LINKUSD 14h,
# ATMUSD 116 holes), so it is treated as sparse.
_DENSE_CRYPTO = frozenset({"BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "AVAXUSD"})

_CRYPTO_TOLERANCE = timedelta(minutes=15)
_FOREX_TOLERANCE = timedelta(minutes=30)
_SPARSE_EDGE_TOLERANCE = timedelta(hours=24)  # start edge / historical windows
# Sparse symbols: whole missing days must still be refetched, thin-trading
# holes tolerated. Recorded holes: ADAUSD 19h25, DOGEUSD 20h05, USDTRY 17h.
_SPARSE_INTERIOR_TOLERANCE = timedelta(hours=23)
# Recent end of a sparse forex window: USDTRY recorded holes of 10 min to
# 5h25 inside active sessions; 3h covers the common ones, longer quiet spells
# converge through the no-new-bars memo in the intraday model.
_SPARSE_FOREX_END_TOLERANCE = timedelta(hours=3)
_MIN_TOLERANCE_INTERVALS = 3


_SYMBOL_RETRY_SECONDS = 60.0
_SYMBOL_STATE: dict[str, Any] = {"sets": None, "warned": False, "retry_at": 0.0}


def _reset_symbol_cache() -> None:
    """Forget the loaded symbol sets and the warned flag (for tests)."""
    _SYMBOL_STATE.update(sets=None, warned=False, retry_at=0.0)


def _symbol_sets() -> tuple[frozenset[str], frozenset[str]]:
    """Return the bundled (crypto, forex) symbol sets.

    A successful load is cached for good. A failed load is remembered for a
    short cooldown so a missing asset is not re-read for every row, then
    retried; the warning is logged once.
    """
    loaded = _SYMBOL_STATE["sets"]
    if loaded is not None:
        return loaded
    if _time.monotonic() < _SYMBOL_STATE["retry_at"]:
        return frozenset(), frozenset()
    try:
        data = json.loads(_ASSET_FILE.read_text(encoding="utf-8"))
        loaded = (frozenset(data["crypto"]), frozenset(data["forex"]))
        _SYMBOL_STATE["sets"] = loaded
        return loaded
    except (OSError, ValueError, KeyError) as exc:
        _SYMBOL_STATE["retry_at"] = _time.monotonic() + _SYMBOL_RETRY_SECONDS
        if not _SYMBOL_STATE["warned"]:
            _SYMBOL_STATE["warned"] = True
            logger.warning(
                "fmp_24h_symbols.json could not be loaded (%s); crypto symbols "
                "fall back to the equity calendar and only fiat-pair forex is "
                "recognised",
                exc,
            )
        return frozenset(), frozenset()


def _normalise(symbol: str) -> str:
    return "".join(ch for ch in str(symbol).upper() if ch.isalnum())


def classify_symbol(symbol: str | None) -> AssetClass:
    """Return the calendar family for a symbol (``equity`` when unsure)."""
    if not symbol:
        return "equity"
    text = _normalise(symbol)
    crypto, forex = _symbol_sets()
    if text in forex or (
        len(text) == 6 and text[:3] in _FIAT_CODES and text[3:] in _FIAT_CODES
    ):
        return "forex"
    if text in crypto:
        return "crypto"
    return "equity"


def is_24h_symbol(symbol: str | None) -> bool:
    """Return True when the symbol does not follow the NYSE session calendar."""
    return classify_symbol(symbol) != "equity"


def is_sparse_symbol(symbol: str | None) -> bool:
    """Return True for 24h symbols where FMP omits no-trade bars."""
    kind = classify_symbol(symbol)
    if kind == "equity":
        return False
    text = _normalise(str(symbol))
    if kind == "crypto":
        return text not in _DENSE_CRYPTO
    return not (text[:3] in _DENSE_FIAT and text[3:] in _DENSE_FIAT)


class GapTolerances(NamedTuple):
    """Tolerated shortfalls for a 24h symbol."""

    interior: timedelta  # missing open time between two cached bars
    start: timedelta  # first bar after the window start
    end: timedelta  # newest bar before the window end / now


def gap_tolerances(
    symbol: str | None, interval: timedelta, *, historical: bool = False
) -> GapTolerances:
    """Return the interior, start-edge and end-edge tolerances for a symbol.

    A shortfall up to the tolerance is vendor sparseness or publishing lag,
    not a gap, so a refetch that returns the same bars stops reporting one.
    Sparse symbols tolerate long interior holes (but not a whole missing day)
    and a large start-edge shortfall (the token may have listed mid-window).
    Their end edge stays tight for windows that reach recent time, so stale
    data is refetched, and uses the wide allowance when the window ended long
    ago (``historical``): old bars cannot change, so refetching never helps.
    """
    kind = classify_symbol(symbol)
    base = _FOREX_TOLERANCE if kind == "forex" else _CRYPTO_TOLERANCE
    tight = max(_MIN_TOLERANCE_INTERVALS * interval, base)
    if not is_sparse_symbol(symbol):
        return GapTolerances(tight, tight, tight)
    end = _SPARSE_FOREX_END_TOLERANCE if kind == "forex" else tight
    if historical:
        end = _SPARSE_EDGE_TOLERANCE
    interior = max(_SPARSE_INTERIOR_TOLERANCE, 12 * interval)
    return GapTolerances(interior, _SPARSE_EDGE_TOLERANCE, end)


def is_calendar_day_open(
    check_date: date, asset_class: str, *, intraday: bool = False
) -> bool:
    """Day-level openness for non-equity assets (no US equity holidays).

    Forex never trades on Saturday and has no daily bars on Dec 25 or Jan 1
    (intraday bars exist on both). Sunday
    only has evening bars, so it is an expected day for intraday series but
    not for daily bars, which are stamped on the weekday session they belong
    to.
    """
    if asset_class == "crypto":
        return True
    if intraday:
        # open only if some open time falls inside this calendar day; Dec 25
        # (thin) and Jan 1 (open from 16:00) both have intraday bars
        midnight = datetime.combine(check_date, time())
        return forex_next_open(midnight) < midnight + timedelta(days=1)
    if (check_date.month, check_date.day) in _FOREX_HOLIDAYS:
        return False
    return check_date.weekday() < 5


def forex_is_thin_day(value: datetime) -> bool:
    """Return True on forex days whose intraday bars are legitimately sparse."""
    return (value.month, value.day) in _FOREX_THIN_DAYS


def _new_year_window(value: datetime) -> tuple[datetime, datetime] | None:
    if value.month == 12 and value.day == 31:
        year = value.year
    elif value.month == 1 and value.day == 1:
        year = value.year - 1
    else:
        return None
    start = datetime.combine(date(year, 12, 31), _FOREX_SESSION_TIME)
    end = datetime.combine(date(year + 1, 1, 1), _FOREX_NEW_YEAR_REOPEN)
    return (start, end) if start <= value < end else None


def forex_is_closed(value: datetime) -> bool:
    """Return True inside a forex closure (New York wall time, naive)."""
    if _new_year_window(value):
        return True
    weekday = value.weekday()
    if weekday == 5:
        return True
    if weekday == _FOREX_CLOSE_WEEKDAY:
        return value.time() >= _FOREX_SESSION_TIME
    if weekday == _FOREX_OPEN_WEEKDAY:
        return value.time() < _FOREX_SESSION_TIME
    return False


def forex_next_open(value: datetime) -> datetime:
    """First instant at or after ``value`` that is not in a forex closure."""
    while forex_is_closed(value):
        window = _new_year_window(value)
        if window:
            value = window[1]
            continue
        days_ahead = (_FOREX_OPEN_WEEKDAY - value.weekday()) % 7
        value = datetime.combine(
            value.date() + timedelta(days=days_ahead), _FOREX_SESSION_TIME
        )
    return value


def forex_last_open_bar_start(value: datetime, interval: timedelta) -> datetime:
    """Latest bar start at or before ``value`` that lies in an open window."""
    while forex_is_closed(value):
        window = _new_year_window(value)
        if window:
            value = window[0] - interval
            continue
        days_back = (value.weekday() - _FOREX_CLOSE_WEEKDAY) % 7
        close = datetime.combine(
            value.date() - timedelta(days=days_back), _FOREX_SESSION_TIME
        )
        value = close - interval
    return value
