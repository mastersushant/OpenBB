"""#1305 review fixes: light variant on crypto/currency/index routes, scoped OHLC optionality.

Offline: the equity light path and the upstream fetchers are faked.
"""

import asyncio
from datetime import date

import pytest
from openbb_fmp_cached import fmp_cached_provider
from openbb_fmp_cached.models import equity_historical as eq

ROUTES = [
    ("CryptoHistorical", "BTCUSD"),
    ("CurrencyHistorical", "EURUSD"),
    ("IndexHistorical", "^GSPC"),
]
ROWS = [
    {"symbol": "X", "date": date(2024, 1, 3), "close": 101.5, "volume": 1200},
    {"symbol": "X", "date": date(2024, 1, 2), "close": 100.25, "volume": 1000},
]


def _fetcher(route):
    return fmp_cached_provider.fetcher_dict[route]


def _params(symbol, **kw):
    return {
        "symbol": symbol,
        "start_date": date(2024, 1, 2),
        "end_date": date(2024, 1, 3),
        **kw,
    }


@pytest.mark.parametrize("route,symbol", ROUTES)
def test_light_adjustment_accepted_and_daily_only(route, symbol):
    f = _fetcher(route)
    assert f.transform_query(_params(symbol, adjustment="light")).adjustment == "light"
    with pytest.raises(ValueError, match="daily"):
        f.transform_query(_params(symbol, adjustment="light", interval="1h"))


@pytest.mark.parametrize("route,symbol", ROUTES)
def test_light_delegates_to_equity_light_path(monkeypatch, route, symbol):
    seen = {}

    async def fake(query, credentials, **kw):
        seen["q"] = query
        seen["c"] = credentials
        return [dict(r, symbol=symbol) for r in ROWS]

    monkeypatch.setattr(
        eq.FMPCachedEquityHistoricalFetcher, "aextract_data", staticmethod(fake)
    )
    f = _fetcher(route)
    q = f.transform_query(_params(symbol, adjustment="light"))
    raw = asyncio.run(f.aextract_data(q, {"fmp_cached_api_key": "k"}))
    assert seen["q"].adjustment == "light" and seen["q"].interval == "1d"
    assert seen["q"].include_dividends is False
    assert seen["c"] == {"fmp_api_key": "k"}
    out = f.transform_data(q, raw)
    assert [r.close for r in out] == [100.25, 101.5]
    assert all(r.open is None and r.high is None and r.low is None for r in out)


@pytest.mark.parametrize("route,symbol", ROUTES)
def test_non_light_rows_missing_ohlc_still_fail(route, symbol):
    f = _fetcher(route)
    q = f.transform_query(_params(symbol))
    with pytest.raises(ValueError):
        f.transform_data(q, [dict(r, symbol=symbol) for r in ROWS])


UPSTREAM = {
    "CryptoHistorical": "openbb_fmp.models.crypto_historical:FMPCryptoHistoricalFetcher",
    "CurrencyHistorical": "openbb_fmp.models.currency_historical:FMPCurrencyHistoricalFetcher",
    "IndexHistorical": "openbb_fmp.models.index_historical:FMPIndexHistoricalFetcher",
}


@pytest.mark.parametrize("route,symbol", ROUTES)
def test_non_light_path_identical_to_previous_wrapper(monkeypatch, route, symbol):
    """Non-light query/extract/transform equal the previous fallback wrapper."""
    import importlib

    from openbb_fmp_cached.models.base_cached import create_fallback_fetcher_class

    mod_name, cls_name = UPSTREAM[route].split(":")
    upstream = getattr(importlib.import_module(mod_name), cls_name)
    old = create_fallback_fetcher_class(upstream, route)
    new = _fetcher(route)

    calls = []

    async def fake_ohlc(query, credentials, **kw):
        calls.append((query.model_dump(), credentials))
        return [
            {
                "symbol": symbol,
                "date": r["date"],
                "open": 1.0,
                "high": 2.0,
                "low": 0.5,
                "close": r["close"],
                "volume": r["volume"],
            }
            for r in ROWS
        ]

    monkeypatch.setattr("openbb_fmp.utils.helpers.get_historical_ohlc", fake_ohlc)
    params = _params(symbol, interval="1d")
    q_old, q_new = old.transform_query(dict(params)), new.transform_query(dict(params))
    assert q_new.model_dump(exclude={"adjustment"}) == q_old.model_dump()
    creds = {"fmp_cached_api_key": "k"}
    raw_old = asyncio.run(old.aextract_data(q_old, creds))
    raw_new = asyncio.run(new.aextract_data(q_new, creds))
    assert raw_old == raw_new
    assert calls[0] == calls[1]
    assert [r.model_dump() for r in new.transform_data(q_new, raw_new)] == [
        r.model_dump() for r in old.transform_data(q_old, raw_old)
    ]


def test_equity_ohlc_required_unless_light():
    row = {"symbol": "AAPL", "date": "2024-01-02", "close": 100.25, "volume": 1000}
    with pytest.raises(ValueError):
        eq.FMPCachedEquityHistoricalData.model_validate(row)
    ok = eq.FMPCachedEquityHistoricalData.model_validate(
        row, context={"eod_light": True}
    )
    assert ok.open is None
    full = dict(row, open=1.0, high=2.0, low=0.5)
    assert eq.FMPCachedEquityHistoricalData.model_validate(full).high == 2.0


@pytest.mark.parametrize("light", [False, True])
@pytest.mark.parametrize("route,symbol", ROUTES)
def test_transform_query_keeps_dates(route, symbol, light):
    """Regression (#1461): the upstream alias map must not drop the dates.

    ``QueryParams.model_dump`` renames ``start_date``/``end_date`` to the FMP
    ``from``/``to`` aliases; re-validating that dump silently left both None.
    """
    extra = {"adjustment": "light"} if light else {}
    q = _fetcher(route).transform_query(_params(symbol, **extra))
    assert q.start_date == date(2024, 1, 2)
    assert q.end_date == date(2024, 1, 3)


@pytest.mark.parametrize("route,symbol", ROUTES)
def test_non_light_upstream_query_keeps_dates(monkeypatch, route, symbol):
    """The query handed to the upstream OHLC fetch carries the requested range."""
    seen = {}

    async def fake_ohlc(query, credentials, **kw):
        seen["q"] = query
        return []

    monkeypatch.setattr("openbb_fmp.utils.helpers.get_historical_ohlc", fake_ohlc)
    f = _fetcher(route)
    q = f.transform_query(_params(symbol))
    asyncio.run(f.aextract_data(q, {"fmp_cached_api_key": "k"}))
    assert seen["q"].start_date == date(2024, 1, 2)
    assert seen["q"].end_date == date(2024, 1, 3)
