"""A failed cache WRITE must keep the fetched FMP rows (#1414).

All offline: the FMP fetch and the database layer are faked.
"""

import logging
from datetime import date

import pymysql
import pytest
from openbb_fmp_cached.models import equity_historical as mod
from openbb_fmp_cached.models.equity_historical import (
    FMPCachedEquityHistoricalFetcher,
    FMPCachedEquityHistoricalQueryParams,
)
from openbb_fmp_cached.testing import RealDatabaseBlockedError

SECRET = "s3cr3t-pw"

WRITE_ERRORS = [
    pytest.param(pymysql.err.OperationalError(2003, "Can't connect"), id="conn-2003"),
    pytest.param(pymysql.err.InterfaceError(0, "gone"), id="interface"),
    pytest.param(RealDatabaseBlockedError(), id="guard-blocked"),
    pytest.param(pymysql.err.IntegrityError(1062, "Duplicate entry"), id="integrity"),
    pytest.param(pymysql.err.DataError(1264, "Out of range"), id="data"),
    pytest.param(pymysql.err.ProgrammingError(1146, "no such table"), id="1146"),
]


def _rows(symbol="AAPL", light=False):
    if light:
        return [
            {"symbol": symbol, "date": "2024-01-02", "close": 100.25, "volume": 10},
            {"symbol": symbol, "date": "2024-01-03", "close": 101.5, "volume": 12},
        ]
    return [
        {
            "symbol": symbol,
            "date": d,
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": c,
            "volume": 10,
        }
        for d, c in (("2024-01-02", 1.5), ("2024-01-03", 1.7))
    ]


def _query(adjustment="splits_only", symbol="AAPL"):
    return FMPCachedEquityHistoricalQueryParams(
        symbol=symbol,
        start_date=date(2024, 1, 2),
        end_date=date(2024, 1, 3),
        adjustment=adjustment,
        interval="1d",
        include_dividends=False,
    )


def _raiser(exc):
    def _boom(*_a, **_k):
        raise exc

    return _boom


@pytest.fixture
def failing_write(monkeypatch):
    """Cache read says 'everything missing'; any write raises."""

    def install(exc):
        monkeypatch.setattr(mod, "init_database", lambda: None)
        monkeypatch.setattr(
            mod, "_analyze_cache_gaps", lambda q: ([], [(q.start_date, q.end_date)])
        )
        monkeypatch.setattr(mod, "execute_many", _raiser(exc))

    return install


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", WRITE_ERRORS)
@pytest.mark.parametrize("adjustment", ["splits_only", "light"])
async def test_aextract_keeps_fetched_rows_when_write_fails(
    monkeypatch, caplog, failing_write, exc, adjustment
):
    failing_write(exc)
    light = adjustment == "light"
    fetches = []

    async def fake_direct(query, creds, **kw):
        fetches.append((query.start_date, query.end_date))
        return _rows(light=light)

    monkeypatch.setattr(mod, "_fetch_from_fmp_direct", fake_direct)
    q = _query(adjustment)
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        raw = await FMPCachedEquityHistoricalFetcher.aextract_data(
            q, {"fmp_api_key": SECRET}
        )

    assert len(raw) == 2
    assert {r["close"] for r in raw} == {r["close"] for r in _rows(light=light)}
    assert len(fetches) == 1, "no second full-range fetch after a failed write"
    store_warnings = [
        r for r in caplog.records if "Failed to store data" in r.getMessage()
    ]
    assert len(store_warnings) == 1
    assert SECRET not in caplog.text
    out = FMPCachedEquityHistoricalFetcher.transform_data(q, raw)
    assert len(out) == 2


@pytest.mark.asyncio
async def test_aextract_merges_cached_and_fresh_on_write_failure(
    monkeypatch, failing_write
):
    failing_write(pymysql.err.OperationalError(2003, "down"))
    cached = [dict(_rows()[0])]
    monkeypatch.setattr(
        mod,
        "_analyze_cache_gaps",
        lambda q: (list(cached), [(date(2024, 1, 3), date(2024, 1, 3))]),
    )

    async def fake_direct(query, creds, **kw):
        return [_rows()[1]]

    monkeypatch.setattr(mod, "_fetch_from_fmp_direct", fake_direct)
    raw = await FMPCachedEquityHistoricalFetcher.aextract_data(
        _query(), {"fmp_api_key": "k"}
    )
    assert sorted(r["date"] for r in raw) == ["2024-01-02", "2024-01-03"]


def test_store_returns_false_and_strict_raises(monkeypatch):
    monkeypatch.setattr(mod, "execute_many", _raiser(RealDatabaseBlockedError()))
    assert mod._store_in_database_cache(_query(), _rows()) is False
    with pytest.raises(RealDatabaseBlockedError):
        mod._store_in_database_cache(_query(), _rows(), strict=True)
    monkeypatch.setattr(mod, "execute_many", lambda sql, batch: len(batch))
    assert mod._store_in_database_cache(_query(), _rows()) is True


@pytest.mark.parametrize("adjustment", ["splits_only", "light"])
def test_sync_helper_keeps_cached_and_fresh_rows_on_write_failure(
    monkeypatch, adjustment
):
    light = adjustment == "light"
    monkeypatch.setattr(mod, "init_database", lambda: None)
    cached = [{"symbol": "AAPL", "date": "2023-12-29", "close": 9.0}]
    reads = []

    def fake_analyze(q):
        reads.append(1)
        if len(reads) == 1:
            return list(cached), [(date(2024, 1, 2), date(2024, 1, 3))]
        return list(cached), []  # a re-read that lost the fresh rows

    monkeypatch.setattr(mod, "_analyze_cache_gaps", fake_analyze)
    monkeypatch.setattr(
        mod, "_fetch_from_fmp_sync", lambda q, c: _rows(light=light)
    )
    monkeypatch.setattr(mod, "execute_many", _raiser(RealDatabaseBlockedError()))

    out = mod.get_equity_historical_sync(
        "AAPL",
        start_date=date(2023, 12, 29),
        end_date=date(2024, 1, 3),
        adjustment=adjustment,
        credentials={"fmp_api_key": "k"},
    )
    assert sorted(r["date"] for r in out) == [
        "2023-12-29",
        "2024-01-02",
        "2024-01-03",
    ]
