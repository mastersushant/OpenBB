"""Live data helpers for the tick loop's default fetchers (#1462).

Maps existing OpenBB routes onto the shapes the tick loop consumes:

* bars: ``obb.fmp_cached.equity_intraday_historical`` -> ``IntradayBar`` rows in
  exchange (America/New_York) session time. The cached fetcher returns each
  bar start as a tz-naive New York wall-clock ``date`` (the UTC key from #1386
  is internal to the cache), so this module localizes it, resolving the
  repeated fall-back hour by row order exactly as the cache does.
* session status: the same ``exchange_calendars`` source as the agent
  ``session_status`` MCP tool, returned as a ``SessionStatus`` model.

Reusable bar mapping: :func:`rows_to_intraday_bars`.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from openbb_fmp_trading.models.market_data import IntradayBar, SessionStatus

EXCHANGE_TZ = ZoneInfo("America/New_York")

# Bars of history handed to signals per symbol (window sized by indicator
# lookback: the longest default indicator needs ~200 closes, one 5-min session
# is 78 regular bars, so three sessions' worth of regular hours).
LOOKBACK_BARS = 240
# Calendar days requested so the window spans weekends and holidays.
LOOKBACK_CALENDAR_DAYS = 7

_CALENDARS = {"NASDAQ": "XNAS", "NYSE": "XNYS", "XNAS": "XNAS", "XNYS": "XNYS"}
_PRE_MARKET_START = time(4, 0)
_AFTER_MARKET_END = time(20, 0)


def to_exchange_time(now: datetime) -> datetime:
    """Convert a tz-aware instant to exchange time (naive input is a bug)."""
    if now.tzinfo is None:
        raise ValueError("now must be tz-aware")
    return now.astimezone(EXCHANGE_TZ)


def _localize(stamps: list[datetime]) -> list[datetime]:
    """Attach New York tzinfo to naive bar starts, resolving the fall-back hour.

    Rows arrive ordered by UTC instant, so within one ambiguous hour a wall
    clock that repeats or runs backwards marks the second (standard-time) pass.
    """
    out: list[datetime] = []
    prev: datetime | None = None
    second_pass_dates: set = set()
    for ts in stamps:
        if ts.tzinfo is not None:
            out.append(ts.astimezone(EXCHANGE_TZ))
            prev = None
            continue
        fold = 0
        if ts.date() in second_pass_dates:
            fold = 1
        elif prev is not None and prev.date() == ts.date() and ts <= prev:
            second_pass_dates.add(ts.date())
            fold = 1
        out.append(ts.replace(tzinfo=EXCHANGE_TZ, fold=fold))
        prev = ts
    return out


def rows_to_intraday_bars(
    rows: list[Any], interval: str = "5min", limit: int | None = None
) -> list[IntradayBar]:
    """Map ``equity_intraday_historical`` rows to ``IntradayBar`` (exchange time).

    Output is ascending by UTC instant; ``limit`` keeps only the newest bars.
    """
    dicts = [r if isinstance(r, dict) else r.model_dump() for r in rows]
    stamps = _localize([d["date"] for d in dicts])
    bars = [
        IntradayBar(
            symbol=d["symbol"],
            interval=d.get("interval") or interval,
            ts=ts,
            open=Decimal(str(d["open"])),
            high=Decimal(str(d["high"])),
            low=Decimal(str(d["low"])),
            close=Decimal(str(d["close"])),
            volume=int(d.get("volume") or 0),
            is_extended=bool(d.get("is_extended", False)),
        )
        for d, ts in zip(dicts, stamps)
    ]
    bars.sort(key=lambda b: b.ts.astimezone(timezone.utc))
    return bars[-limit:] if limit else bars


def fetch_recent_bars(
    symbols: list[str], now: datetime | None = None
) -> dict[str, list[IntradayBar]]:
    """Fetch the last ``LOOKBACK_BARS`` 5-min bars per symbol via fmp_cached."""
    from openbb import obb  # pylint: disable=import-outside-toplevel

    now_et = to_exchange_time(now or datetime.now(timezone.utc))
    # Window edges are exchange wall-clock (naive), matching the cached
    # fetcher's contract; deriving them from UTC would mis-date evening ET.
    end = now_et.replace(tzinfo=None)
    start = end - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    out: dict[str, list[IntradayBar]] = {}
    for symbol in symbols:
        result = obb.fmp_cached.equity_intraday_historical(
            symbol=symbol,
            interval="5min",
            start_date=start,
            end_date=end,
            provider="fmp_cached",
        )
        out[symbol] = rows_to_intraday_bars(list(result.results), "5min", LOOKBACK_BARS)
    return out


def session_status(exchange: str, now: datetime | None = None) -> SessionStatus:
    """Return the exchange session snapshot from ``exchange_calendars``."""
    import exchange_calendars as xcals  # pylint: disable=import-outside-toplevel
    import pandas as pd  # pylint: disable=import-outside-toplevel

    code = _CALENDARS.get(exchange.upper())
    if code is None:
        raise ValueError(f"unsupported exchange for session status: {exchange!r}")
    calendar = xcals.get_calendar(code)
    now_et = to_exchange_time(now or datetime.now(timezone.utc))
    now_utc = pd.Timestamp(now_et).tz_convert("UTC")
    is_open = bool(calendar.is_open_on_minute(now_utc, ignore_breaks=True))
    today = pd.Timestamp(now_et.date())
    today_is_session = bool(calendar.is_session(today))
    # Target session: the one in progress or, when closed, the next whose
    # close is still ahead (today before the close, else the next session).
    if is_open:
        session = calendar.minute_to_session(now_utc, direction="next")
    elif today_is_session and now_utc <= calendar.session_close(today):
        session = today
    elif today_is_session:
        session = calendar.next_session(today)
    else:
        session = calendar.date_to_session(today, direction="next")
    open_ = calendar.session_open(session)
    close = calendar.session_close(session)
    clock = now_et.time()
    pre = (
        not is_open
        and today_is_session
        and clock >= _PRE_MARKET_START
        and now_utc < calendar.session_open(today)
    )
    after = (
        not is_open
        and today_is_session
        and now_utc > calendar.session_close(today)
        and clock < _AFTER_MARKET_END
    )
    return SessionStatus(
        exchange=exchange,
        is_market_open=is_open,
        is_pre_market=pre,
        is_after_market=after,
        is_early_close_day=close.tz_convert(EXCHANGE_TZ).time() < time(16, 0),
        next_open=open_.to_pydatetime(),
        next_close=close.to_pydatetime(),
    )
