"""Latest US equity trading day, for routes that default their date (#1508).

Weekends and NYSE holidays are skipped. Holidays come from the cache's
``market_holidays`` table when it covers the years, else from the computed
fallback in :mod:`openbb_fmp_cached.models.equity_historical`.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo("America/New_York")


def market_today() -> date:
    """Return today's date on the US equity market's clock."""
    return datetime.now(tz=MARKET_TZ).date()


def _holidays(start_year: int, end_year: int) -> set[date]:
    # pylint: disable=import-outside-toplevel
    from openbb_fmp_cached.models.equity_historical import (
        _get_basic_market_holidays,
    )

    return _get_basic_market_holidays(start_year, end_year)


def latest_trading_day(on_or_before: date | None = None) -> date:
    """Return the latest weekday that is not a market holiday, on or before a day.

    ``on_or_before`` defaults to :func:`market_today`. The day itself counts
    even when its session has not closed yet; callers that need a finished
    session step back with :func:`previous_trading_day`.
    """
    day = on_or_before or market_today()
    holidays = _holidays(day.year - 1, day.year)
    while day.weekday() >= 5 or day in holidays:
        day -= timedelta(days=1)
    return day


def previous_trading_day(day: date) -> date:
    """Return the trading day before ``day``."""
    return latest_trading_day(day - timedelta(days=1))
