"""Tests for #186 - IWM (Russell 2000) and ACWI constituents.

FMP's ``stable`` API only exposes ``{sp500,nasdaq,dowjones}-constituent``
(and the ``historical-`` variants); the URL builder in
``index_constituents._fetch_from_fmp_api`` has no Russell 2000 / MSCI ACWI
endpoint. ``iwm`` and ``acwi`` are therefore sourced from the ETF holdings of
IWM / ACWI through the existing ``etf_holdings`` tiers (FMP, issuer file,
N-PORT index, SEC), which persist per ETF symbol in the durable
``etf_holdings`` store and cannot collide with ``sp500_constituents``.

Fixture rows mirror the ``_nport_index_rows`` row contract recorded for the
N-PORT tier; no network or database access happens here.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest
from openbb_fmp_cached.models import index_constituents as ic
from openbb_fmp_cached.models.index_constituents import (
    FMPCachedIndexConstituentsFetcher,
    FMPCachedIndexConstituentsQueryParams,
)

HOLDINGS_FETCH = (
    "openbb_fmp_cached.models.etf_holdings.FMPCachedEtfHoldingsFetcher.aextract_data"
)


def _holding(symbol, name, weight, source="sec_nport"):
    return {
        "symbol": symbol,
        "name": name,
        "weight": weight,
        "cusip": "000000000",
        "isin": None,
        "balance": 1000.0,
        "value": 25000.0,
        "country": None,
        "data_source": source,
    }


IWM_ROWS = [
    _holding("SMCI", "Super Micro Computer Inc", 0.62),
    _holding("FTAI", "FTAI Aviation Ltd", 0.55),
    _holding("ONTO", "Onto Innovation Inc", 0.31),
]
ACWI_ROWS = [
    _holding("NVDA", "NVIDIA Corp", 4.4),
    _holding("MSFT", "Microsoft Corp", 3.9),
]


def _run(coro):
    return asyncio.run(coro)


def _extract(symbol, *, historical=False):
    query = FMPCachedIndexConstituentsQueryParams(symbol=symbol, historical=historical)
    return _run(
        FMPCachedIndexConstituentsFetcher.aextract_data(
            query, {"fmp_cached_api_key": "dummy"}
        )
    )


@pytest.mark.parametrize("symbol", ["iwm", "acwi", "sp500", "dowjones", "nasdaq"])
def test_query_accepts_symbol(symbol):
    assert FMPCachedIndexConstituentsQueryParams(symbol=symbol).symbol == symbol


@pytest.mark.parametrize(
    "symbol,etf,rows",
    [("iwm", "IWM", IWM_ROWS), ("acwi", "ACWI", ACWI_ROWS)],
)
def test_proxy_uses_etf_holdings_not_sp500_table(symbol, etf, rows):
    """iwm/acwi read ETF holdings and never touch sp500_constituents."""
    with (
        patch(HOLDINGS_FETCH, new=AsyncMock(return_value=rows)) as fetch,
        patch.object(ic, "init_database", side_effect=AssertionError("db")),
        patch.object(ic, "_fetch_from_fmp_api", side_effect=AssertionError("api")),
    ):
        out = _extract(symbol)
    assert fetch.await_args.args[0].symbol == etf
    assert [r["symbol"] for r in out] == [r["symbol"] for r in rows]
    assert out[0]["name"] == rows[0]["name"]
    assert out[0]["weight"] == rows[0]["weight"]


def test_transform_data_validates_proxy_rows():
    query = FMPCachedIndexConstituentsQueryParams(symbol="iwm")
    with patch(HOLDINGS_FETCH, new=AsyncMock(return_value=IWM_ROWS)):
        raw = _extract("iwm")
    data = FMPCachedIndexConstituentsFetcher.transform_data(query, raw)
    assert [d.symbol for d in data] == ["SMCI", "FTAI", "ONTO"]
    assert data[0].weight == pytest.approx(0.62)


def test_proxy_historical_is_rejected_loudly():
    with pytest.raises(ValueError, match="historical"):
        _extract("iwm", historical=True)


def test_proxy_empty_holdings_warns(caplog):
    with patch(HOLDINGS_FETCH, new=AsyncMock(return_value=[])):
        with caplog.at_level(logging.WARNING, logger=ic.logger.name):
            out = _extract("acwi")
    assert out == []
    assert any(
        "ACWI" in r.message and r.levelno == logging.WARNING for r in caplog.records
    )


def test_proxy_all_rows_unmappable_warns(caplog):
    """Non-empty holdings that map to nothing must not look like 'no members'."""
    bad = [{"symbol": "", "name": "No ticker", "weight": 1.0}]
    with patch(HOLDINGS_FETCH, new=AsyncMock(return_value=bad)):
        with caplog.at_level(logging.WARNING, logger=ic.logger.name):
            out = _extract("iwm")
    assert out == []
    assert any("IWM" in r.message and "dropped" in r.message for r in caplog.records)


@pytest.mark.integration
def test_live_iwm_holdings_smoke():  # pragma: no cover - opt-in live check
    pytest.skip("live smoke; run manually with a real key, never in CI")
