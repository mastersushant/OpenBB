"""Market breadth route: S&P 500 breadth from cached EOD bars (#1508)."""

# from __future__ import annotations  # breaks FastAPI OBBject resolution (#824)

import logging
from datetime import date
from typing import Literal

from openbb_core.app.model.example import APIEx
from openbb_core.app.model.obbject import OBBject
from openbb_core.app.router import Router

from openbb_fmp_cached import market_breadth as breadth
from openbb_fmp_cached.utils import trading_days

logger = logging.getLogger(__name__)

router = Router(prefix="", description="Market breadth from cached EOD bars.")


@router.command(
    methods=["GET"],
    examples=[
        APIEx(description="S&P 500 breadth as of the latest session", parameters={}),
        APIEx(parameters={"as_of": "2026-07-17"}),
    ],
    widget_config={
        "name": "Market Breadth (S&P 500, cached EOD)",
        "description": (
            "Advancers, decliners, share above the 50-day average, new 52-week "
            "highs and lows and up-volume share for the S&P 500, computed from "
            "cached daily bars only. Each row carries its session date and a "
            "status: ok, partial, stale or unavailable (never a made-up 0)."
        ),
        "category": "FMP Cached",
        "subCategory": "Market Performance",
        "refetchInterval": False,
        "gridData": {"w": 20, "h": 9},
    },
)
def market_breadth(
    as_of: date | None = None,
    universe: Literal["sp500"] = "sp500",
) -> OBBject:
    """Market breadth for an index universe from cached EOD bars (no live fetch)."""
    day = as_of or trading_days.market_today()
    try:
        expected = trading_days.latest_trading_day(day)
        symbols = breadth.read_universe(universe)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning(
            "market breadth: constituent cache unreadable (%s)", type(exc).__name__
        )
        return OBBject(results=breadth.unavailable_rows("constituent cache unreadable"))
    if not symbols:
        logger.warning("market breadth: the %s constituent cache is empty", universe)
        return OBBject(results=breadth.unavailable_rows("constituent cache empty"))
    start, end = breadth.breadth_window(day)
    try:
        bars = breadth.read_cached_bars(symbols, start, end)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning(
            "market breadth: price cache unreadable (%s)", type(exc).__name__
        )
        return OBBject(results=breadth.unavailable_rows("price cache unreadable"))
    rows = breadth.compute_breadth(symbols, bars, as_of=day, expected_session=expected)
    logger.info(
        "market breadth: %d names, %d with cached bars, status=%s",
        len(symbols),
        len(bars),
        rows[0]["status"] if rows else "none",
    )
    return OBBject(results=rows)
