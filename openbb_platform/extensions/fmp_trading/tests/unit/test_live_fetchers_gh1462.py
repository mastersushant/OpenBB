"""Default tick-loop fetchers run against a patched ``obb`` (#1462).

``obb`` is a strict fake that only exposes routes that really exist, so a call
to a missing route (``obb.fmp_trading.bars_intraday`` etc.) raises.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from openbb_fmp_cached.models.equity_intraday_historical import (
    FMPCachedEquityIntradayHistoricalData as Row,
)
from openbb_fmp_trading.core import live_data, tick_loop
from openbb_fmp_trading.models.market_data import IntradayBar, SessionStatus

NY = ZoneInfo("America/New_York")
UTC = timezone.utc


def _row(date, close=10.5, symbol="AAPL", **extra):
    return Row(
        symbol=symbol,
        interval="5min",
        date=date,
        open=10.0,
        high=11.0,
        low=9.5,
        close=close,
        volume=1000,
        **extra,
    )


class _FakeObb:
    """Exposes only the real route; anything else is an AttributeError."""

    def __init__(self, rows_by_symbol):
        self.calls = []
        self.fmp_cached = SimpleNamespace(equity_intraday_historical=self._bars)
        self._rows = rows_by_symbol

    def _bars(self, symbol, interval, start_date, end_date, provider):
        self.calls.append(
            {
                "symbol": symbol,
                "interval": interval,
                "start": start_date,
                "end": end_date,
                "provider": provider,
            }
        )
        return SimpleNamespace(results=self._rows[symbol])


@pytest.fixture
def patch_obb(monkeypatch):
    def _install(rows, now):
        fake = _FakeObb(rows)
        monkeypatch.setattr("openbb.obb", fake, raising=False)
        monkeypatch.setattr(
            live_data, "datetime", SimpleNamespace(now=lambda tz=None: now)
        )
        return fake

    return _install


def test_default_bars_fetcher_maps_rows_to_exchange_time(patch_obb):
    now = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    fake = patch_obb(
        {
            "AAPL": [
                _row(datetime(2026, 12, 1, 9, 30)),
                _row(datetime(2026, 12, 1, 9, 35)),
            ]
        },
        now,
    )
    bars = tick_loop._fetch_recent_bars(["AAPL"])["AAPL"]
    assert all(isinstance(b, IntradayBar) for b in bars)
    assert bars[0].ts == datetime(2026, 12, 1, 9, 30, tzinfo=NY)
    assert bars[0].ts.utcoffset() == timedelta(hours=-5)
    assert fake.calls[0]["provider"] == "fmp_cached"
    assert fake.calls[0]["interval"] == "5min"


def test_window_uses_exchange_date_across_utc_midnight(patch_obb):
    # 00:10 UTC on Dec 2 is 19:10 ET on Dec 1: the window must end on Dec 1.
    now = datetime(2026, 12, 2, 0, 10, tzinfo=UTC)
    fake = patch_obb({"AAPL": [_row(datetime(2026, 12, 1, 19, 5))]}, now)
    out = tick_loop._fetch_recent_bars(["AAPL"])
    assert fake.calls[0]["end"] == datetime(2026, 12, 1, 19, 10)
    bar = out["AAPL"][0]
    assert bar.ts.astimezone(UTC) == datetime(2026, 12, 2, 0, 5, tzinfo=UTC)


def test_fall_back_hour_bars_stay_distinct_and_ordered():
    rows = [
        _row(datetime(2026, 11, 1, 0, 55)),
        _row(datetime(2026, 11, 1, 1, 55)),  # first pass (EDT)
        _row(datetime(2026, 11, 1, 1, 55)),  # repeated hour (EST)
        _row(datetime(2026, 11, 1, 2, 0)),
    ]
    bars = live_data.rows_to_intraday_bars(rows, "5min")
    instants = [b.ts.astimezone(UTC) for b in bars]
    assert len(set(instants)) == 4
    assert instants == sorted(instants)
    assert instants[2] - instants[1] == timedelta(hours=1)


def test_limit_keeps_newest_bars():
    rows = [_row(datetime(2026, 12, 1, 9, 30 + i)) for i in range(5)]
    bars = live_data.rows_to_intraday_bars(rows, "5min", limit=2)
    assert [b.ts.minute for b in bars] == [33, 34]


def test_is_extended_flag_preserved():
    bars = live_data.rows_to_intraday_bars(
        [_row(datetime(2026, 12, 1, 8, 0), is_extended=True)], "5min"
    )
    assert bars[0].is_extended is True


@pytest.mark.parametrize(
    "now,open_,pre,after,next_close_et",
    [
        (
            datetime(2026, 12, 1, 15, 0, tzinfo=UTC),
            True,
            False,
            False,
            "2026-12-01 16:00",
        ),
        (
            datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
            False,
            True,
            False,
            "2026-12-01 16:00",
        ),
        # UTC midnight: 19:10 ET Dec 1, after the close, still the same ET day.
        (
            datetime(2026, 12, 2, 0, 10, tzinfo=UTC),
            False,
            False,
            True,
            "2026-12-02 16:00",
        ),
        # Saturday: neither pre nor after; next session is Monday.
        (
            datetime(2026, 12, 5, 15, 0, tzinfo=UTC),
            False,
            False,
            False,
            "2026-12-07 16:00",
        ),
    ],
)
def test_default_session_status(now, open_, pre, after, next_close_et):
    status = live_data.session_status("NASDAQ", now)
    assert isinstance(status, SessionStatus)
    flags = (status.is_market_open, status.is_pre_market, status.is_after_market)
    assert flags == (open_, pre, after)
    assert status.next_close.astimezone(NY).strftime("%Y-%m-%d %H:%M") == next_close_et


def test_early_close_day_flagged():
    status = live_data.session_status(
        "NASDAQ", datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
    )
    assert status.is_early_close_day is True


def test_tick_loop_default_session_status_needs_no_obb_route():
    assert isinstance(tick_loop._fetch_session_status("NASDAQ"), SessionStatus)


def test_unknown_exchange_raises():
    with pytest.raises(ValueError):
        live_data.session_status("NOPE", datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
