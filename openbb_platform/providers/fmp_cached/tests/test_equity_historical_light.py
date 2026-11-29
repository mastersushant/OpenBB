"""EOD ``light`` price variant for fmp_cached historical prices (#1305).

FMP serves ``/stable/historical-price-eod/light`` (rows ``{symbol, date,
price, volume}``) for equities, commodities, crypto, forex and indexes
alike. The cached equity historical fetcher exposes it as
``adjustment="light"`` (daily only) and persists it under its own
``adjustment_type`` so it never mixes with OHLC rows.

All tests are offline: HTTP and the database layer are faked.
"""

from datetime import date

import pytest
from openbb_fmp_cached.models import equity_historical as mod
from openbb_fmp_cached.models.equity_historical import (
    FMPCachedEquityHistoricalData,
    FMPCachedEquityHistoricalFetcher,
    FMPCachedEquityHistoricalQueryParams,
    _build_fmp_endpoint,
)

LIGHT_URL = "https://financialmodelingprep.com/stable/historical-price-eod/light"

# One symbol per asset class named in the issue (+ equity).
SYMBOLS = ["AAPL", "GCUSD", "BTCUSD", "EURUSD", "^GSPC"]


def _light_rows(symbol: str) -> list[dict]:
    return [
        {"symbol": symbol, "date": "2024-01-03", "price": 101.5, "volume": 1200},
        {"symbol": symbol, "date": "2024-01-02", "price": 100.25, "volume": 1000},
    ]


def _query(symbol="AAPL", **kw):
    return FMPCachedEquityHistoricalQueryParams(
        symbol=symbol,
        start_date=date(2024, 1, 2),
        end_date=date(2024, 1, 3),
        adjustment=kw.pop("adjustment", "light"),
        interval=kw.pop("interval", "1d"),
        include_dividends=kw.pop("include_dividends", True),
    )


def test_endpoint_for_light_is_eod_light():
    assert _build_fmp_endpoint("light", "1d") == LIGHT_URL


def test_light_requires_daily_interval():
    with pytest.raises(ValueError, match="daily"):
        _query(interval="1h")


def test_data_model_accepts_light_row_without_ohlc():
    row = FMPCachedEquityHistoricalData.model_validate(
        {"symbol": "AAPL", "date": "2024-01-02", "close": 100.25, "volume": 1000},
        context={"eod_light": True},
    )
    assert row.close == 100.25
    assert row.open is None and row.high is None and row.low is None


@pytest.mark.parametrize("symbol", SYMBOLS)
def test_sync_fetch_hits_light_endpoint_and_maps_price_to_close(monkeypatch, symbol):
    import requests as top_requests

    captured = {}

    def fake_get(url, timeout=None, params=None, **kw):
        captured["url"] = url
        captured["params"] = params

        class R:
            status_code = 200
            content = b"[]"

            def raise_for_status(self):
                pass

            def json(self):
                return _light_rows(symbol)

        return R()

    monkeypatch.setattr(top_requests, "get", fake_get)
    rows = mod._fetch_from_fmp_sync(_query(symbol), {"fmp_api_key": "k"})

    assert captured["url"] == LIGHT_URL
    assert captured["params"]["symbol"] == symbol
    assert {r["close"] for r in rows} == {100.25, 101.5}
    assert all("price" not in r for r in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", SYMBOLS)
async def test_async_fetch_hits_light_endpoint_and_maps_price_to_close(
    monkeypatch, symbol
):
    seen = {}

    async def fake_amake_request(url, response_callback=None, **kwargs):
        seen["url"] = url
        return _light_rows(symbol)

    monkeypatch.setattr(
        "openbb_core.provider.utils.helpers.amake_request",
        fake_amake_request,
        raising=False,
    )
    rows = await mod._fetch_from_fmp_direct(_query(symbol), {"fmp_api_key": "k"})

    assert seen["url"] == LIGHT_URL
    assert {r["close"] for r in rows} == {100.25, 101.5}
    assert all("price" not in r for r in rows)


def test_store_persists_light_under_its_own_adjustment_type(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        mod,
        "execute_many",
        lambda sql, batch: captured.update(sql=sql, batch=batch) or len(batch),
    )
    rows = [{"symbol": "BTCUSD", "date": "2024-01-02", "close": 100.25, "volume": 1000}]
    mod._store_in_database_cache(_query("BTCUSD"), rows)

    (row,) = captured["batch"]
    # (symbol, date, open, high, low, close, volume, ..., interval, adjustment, ...)
    assert row[0] == "BTCUSD"
    assert row[2:5] == (None, None, None)
    assert row[5] == 100.25
    assert row[11] == "1d" and row[12] == "light"
    assert "ON DUPLICATE KEY UPDATE" in captured["sql"]
    assert "DELETE" not in captured["sql"].upper()


@pytest.mark.asyncio
async def test_aextract_light_skips_dividend_merge_and_serves_cache(monkeypatch):
    cached = [
        {
            "symbol": "GCUSD",
            "date": "2024-01-02",
            "close": 100.25,
            "volume": 1000,
            "open": None,
            "high": None,
            "low": None,
        },
        {
            "symbol": "GCUSD",
            "date": "2024-01-03",
            "close": 101.5,
            "volume": 1200,
            "open": None,
            "high": None,
            "low": None,
        },
    ]
    monkeypatch.setattr(mod, "init_database", lambda: None)
    monkeypatch.setattr(mod, "_analyze_cache_gaps", lambda q: (list(cached), []))

    calls = []

    async def spy(*a, **k):
        calls.append(1)
        return {}

    monkeypatch.setattr(mod, "_fetch_dividends_from_fmp", spy)

    q = _query("GCUSD", include_dividends=True)
    raw = await FMPCachedEquityHistoricalFetcher.aextract_data(q, {"fmp_api_key": "k"})
    assert not calls, "dividends must not be fetched for the light variant"
    out = FMPCachedEquityHistoricalFetcher.transform_data(q, raw)
    assert [r.close for r in out] == [100.25, 101.5]
    assert all(r.open is None and r.dividend is None for r in out)
