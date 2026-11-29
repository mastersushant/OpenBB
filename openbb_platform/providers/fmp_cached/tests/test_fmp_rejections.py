"""FMP key / plan rejections are surfaced, never hidden as empty data (#1416).

``etf_holdings`` and ``institutional_ownership`` walk several tiers. A 401 /
402 / 403 or plan-upgrade answer from FMP raises only when no other source
answered any requested symbol; partial results are always kept, and a
rejection the other tiers rescue stays quiet. The raised error never carries
the upstream body, URL or API key.

Hermetic: the cache, the store and every non-FMP tier are patched.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from openbb_core.provider.utils.errors import UnauthorizedError
from openbb_fmp.models.etf_holdings import (
    FMPEtfHoldingsFetcher,
    FMPEtfHoldingsQueryParams,
)
from openbb_fmp.models.institutional_ownership import (
    FMPInstitutionalOwnershipFetcher,
    FMPInstitutionalOwnershipQueryParams,
)
from openbb_fmp_cached.models import etf_holdings, institutional_ownership

SECRET = "SECRET-KEY-1416"
REJECTION_BODY = (
    f"Unauthorized FMP request -> 402 -> Restricted Endpoint "
    f"https://financialmodelingprep.com/stable/x?symbol=SPY&apikey={SECRET}"
)


def _run(coro):
    return asyncio.run(coro)


def _reject(body: str = REJECTION_BODY):
    async def _raise(*args: Any, **kwargs: Any):
        raise UnauthorizedError(body)

    return _raise


async def _nothing(*args: Any, **kwargs: Any):
    return []


def _returning(rows):
    async def _rows(*args: Any, **kwargs: Any):
        return [dict(r) for r in rows]

    return _rows


# ---------------------------------------------------------------------------
# etf_holdings
# ---------------------------------------------------------------------------


@pytest.fixture
def etf_env(monkeypatch):
    monkeypatch.setattr(etf_holdings, "init_database", lambda: None)
    monkeypatch.setattr(etf_holdings, "_get_cached_etf_holdings", lambda *a, **k: [])
    monkeypatch.setattr(etf_holdings, "_store_etf_holdings", lambda *a, **k: None)
    monkeypatch.setattr(etf_holdings, "_is_known_single_equity", lambda s: False)
    monkeypatch.setattr(etf_holdings, "_try_issuer", _nothing)
    monkeypatch.setattr(etf_holdings, "_try_nport", _nothing)
    monkeypatch.setattr(FMPEtfHoldingsFetcher, "aextract_data", _reject())


def _etf():
    return _run(
        etf_holdings.FMPCachedEtfHoldingsFetcher.aextract_data(
            FMPEtfHoldingsQueryParams(symbol="SPY"), {"fmp_api_key": SECRET}
        )
    )


def test_etf_rejection_with_no_other_answer_raises(etf_env):
    with pytest.raises(UnauthorizedError) as err:
        _etf()
    text = str(err.value)
    assert "402" in text
    assert "SPY" in text
    assert SECRET not in text
    assert "apikey" not in text.lower()
    assert "http" not in text.lower()


def test_etf_rejection_is_not_masked_by_stored_rows(etf_env, monkeypatch):
    """A stale copy is not an answering source; the broken key must surface."""
    monkeypatch.setattr(
        etf_holdings,
        "_get_cached_etf_holdings",
        lambda s, allow_stale=False: (
            [{"symbol": "AAPL", "weight": 100.0}] if allow_stale else []
        ),
    )
    with pytest.raises(UnauthorizedError):
        _etf()


@pytest.mark.parametrize("tier", ["_try_issuer", "_try_nport"])
def test_etf_rejection_rescued_by_later_tier_returns_rows(
    etf_env, monkeypatch, caplog, tier
):
    monkeypatch.setattr(
        etf_holdings, tier, _returning([{"symbol": "AAPL", "weight": 100.0}])
    )
    with caplog.at_level(logging.WARNING):
        rows = _etf()
    assert [r["symbol"] for r in rows] == ["AAPL"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_etf_non_auth_failure_still_returns_empty(etf_env, monkeypatch):
    async def _boom(*args: Any, **kwargs: Any):
        raise UnauthorizedError("Unauthorized FMP request -> 500 -> upstream down")

    monkeypatch.setattr(FMPEtfHoldingsFetcher, "aextract_data", _boom)
    assert _etf() == []


# ---------------------------------------------------------------------------
# institutional_ownership
# ---------------------------------------------------------------------------


@pytest.fixture
def inst_env(monkeypatch):
    monkeypatch.setattr(institutional_ownership, "init_database", lambda: None)
    monkeypatch.setattr(
        institutional_ownership, "_get_cached_institutional", lambda *a, **k: []
    )
    monkeypatch.setattr(
        institutional_ownership, "_store_institutional", lambda *a, **k: None
    )
    monkeypatch.setattr(institutional_ownership, "_try_yfinance", _nothing)
    monkeypatch.setattr(institutional_ownership, "_try_sec_13f", _nothing)
    monkeypatch.setattr(FMPInstitutionalOwnershipFetcher, "aextract_data", _reject())


def _inst(symbols: str):
    return _run(
        institutional_ownership.FMPCachedInstitutionalOwnershipFetcher.aextract_data(
            FMPInstitutionalOwnershipQueryParams(symbol=symbols, year=2025, quarter=2),
            {"fmp_api_key": SECRET},
        )
    )


def test_inst_rejection_with_no_other_answer_raises(inst_env):
    with pytest.raises(UnauthorizedError) as err:
        _inst("AAPL,MSFT")
    text = str(err.value)
    assert "402" in text
    assert SECRET not in text
    assert "apikey" not in text.lower()
    assert "http" not in text.lower()


def test_inst_rejection_keeps_partial_results_from_other_tiers(inst_env, monkeypatch):
    monkeypatch.setattr(
        institutional_ownership,
        "_try_yfinance",
        _returning([{"symbol": "AAPL", "investors": 9}]),
    )
    rows = _inst("AAPL,MSFT")
    assert [r["symbol"] for r in rows] == ["AAPL"]


def test_inst_rejection_keeps_cache_hits(inst_env, monkeypatch):
    monkeypatch.setattr(
        institutional_ownership,
        "_get_cached_institutional",
        lambda s, *a, **k: [{"symbol": "AAPL", "investors": 9}] if s == "AAPL" else [],
    )
    rows = _inst("AAPL,MSFT")
    assert [r["symbol"] for r in rows] == ["AAPL"]


def test_inst_rejection_not_masked_by_stale_rows(inst_env, monkeypatch):
    def stored(s, *a, allow_stale=False, **k):
        return [{"symbol": s, "investors": 1}] if allow_stale else []

    monkeypatch.setattr(institutional_ownership, "_get_cached_institutional", stored)
    with pytest.raises(UnauthorizedError):
        _inst("AAPL")


def test_inst_rescued_rejection_returns_rows(inst_env, monkeypatch):
    monkeypatch.setattr(
        institutional_ownership,
        "_try_sec_13f",
        _returning([{"symbol": "AAPL", "investors": 9}]),
    )
    assert [r["symbol"] for r in _inst("AAPL")] == ["AAPL"]


def test_inst_non_auth_failure_still_returns_empty(inst_env, monkeypatch):
    async def _boom(*args: Any, **kwargs: Any):
        raise UnauthorizedError("Unauthorized FMP request -> 500 -> upstream down")

    monkeypatch.setattr(FMPInstitutionalOwnershipFetcher, "aextract_data", _boom)
    assert _inst("AAPL") == []
