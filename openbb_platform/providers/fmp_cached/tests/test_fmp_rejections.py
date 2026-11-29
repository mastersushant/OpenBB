"""FMP key / plan rejections are surfaced, never hidden as empty data (#1416).

``etf_holdings`` and ``institutional_ownership`` walk several tiers. A 401 /
402 / 403 or plan-upgrade answer from FMP raises only when no other source
answered any requested symbol or stored a row. Whenever any rows can be
returned (stored copy, another tier, cache hit) they are returned and the
rejection becomes an ``OpenBBWarning`` that reaches ``OBBject.warnings``. The
error and the warning never carry the upstream body, URL or API key.

Hermetic: the cache, the store and every non-FMP tier are patched.
"""

from __future__ import annotations

import asyncio
import logging
import warnings
from typing import Any

import pytest
from openbb_core.app.model.abstract.warning import OpenBBWarning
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


def _with_warnings(fn, *args):
    """Run ``fn`` and return ``(result, [OpenBBWarning messages])``."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = fn(*args)
    return result, [str(w.message) for w in caught if w.category is OpenBBWarning]


def _assert_sanitized_warning(msgs):
    assert len(msgs) == 1
    assert "402" in msgs[0] or "403" in msgs[0]
    assert SECRET not in msgs[0]
    assert "apikey" not in msgs[0].lower()
    assert "http" not in msgs[0].lower()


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


def test_etf_rejection_with_stored_rows_serves_them_and_warns(etf_env, monkeypatch):
    """#1416: stored rows are results; the rejection is a warning."""
    monkeypatch.setattr(
        etf_holdings,
        "_get_cached_etf_holdings",
        lambda s, allow_stale=False: (
            [{"symbol": "AAPL", "weight": 100.0}] if allow_stale else []
        ),
    )
    rows, msgs = _with_warnings(_etf)
    assert [r["symbol"] for r in rows] == ["AAPL"]
    _assert_sanitized_warning(msgs)
    assert "SPY" not in msgs[0]


@pytest.mark.parametrize("tier", ["_try_issuer", "_try_nport"])
def test_etf_rejection_rescued_by_later_tier_returns_rows_and_warns(
    etf_env, monkeypatch, caplog, tier
):
    monkeypatch.setattr(
        etf_holdings, tier, _returning([{"symbol": "AAPL", "weight": 100.0}])
    )
    with caplog.at_level(logging.WARNING):
        rows, msgs = _with_warnings(_etf)
    assert [r["symbol"] for r in rows] == ["AAPL"]
    _assert_sanitized_warning(msgs)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_etf_non_auth_failure_still_returns_empty(etf_env, monkeypatch):
    async def _boom(*args: Any, **kwargs: Any):
        raise UnauthorizedError("Unauthorized FMP request -> 500 -> upstream down")

    monkeypatch.setattr(FMPEtfHoldingsFetcher, "aextract_data", _boom)
    rows, msgs = _with_warnings(_etf)
    assert rows == [] and not msgs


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
    rows, msgs = _with_warnings(_inst, "AAPL,MSFT")
    assert [r["symbol"] for r in rows] == ["AAPL"]
    _assert_sanitized_warning(msgs)


def test_inst_partial_warning_names_only_unanswered_symbols(inst_env, monkeypatch):
    """#1416 F1: MSFT is named as unanswered; AAPL (rescued) is not."""
    monkeypatch.setattr(
        institutional_ownership,
        "_try_yfinance",
        _returning([{"symbol": "AAPL", "investors": 9}]),
    )
    _, msgs = _with_warnings(_inst, "AAPL,MSFT")
    assert "unanswered: MSFT" in msgs[0]
    assert "AAPL" not in msgs[0]


def test_inst_fully_rescued_warning_names_no_unanswered_symbol(inst_env, monkeypatch):
    monkeypatch.setattr(
        institutional_ownership,
        "_try_yfinance",
        _returning(
            [{"symbol": "AAPL", "investors": 9}, {"symbol": "MSFT", "investors": 8}]
        ),
    )
    _, msgs = _with_warnings(_inst, "AAPL,MSFT")
    assert "AAPL" not in msgs[0]
    assert "MSFT" not in msgs[0]
    assert "no requested symbols unanswered" in msgs[0]


def test_inst_rejection_keeps_cache_hits(inst_env, monkeypatch):
    monkeypatch.setattr(
        institutional_ownership,
        "_get_cached_institutional",
        lambda s, *a, **k: [{"symbol": "AAPL", "investors": 9}] if s == "AAPL" else [],
    )
    rows, msgs = _with_warnings(_inst, "AAPL,MSFT")
    assert [r["symbol"] for r in rows] == ["AAPL"]
    _assert_sanitized_warning(msgs)


def test_inst_rejection_with_stored_rows_serves_them_and_warns(inst_env, monkeypatch):
    def stored(s, *a, allow_stale=False, **k):
        return [{"symbol": s, "investors": 1}] if allow_stale else []

    monkeypatch.setattr(institutional_ownership, "_get_cached_institutional", stored)
    rows, msgs = _with_warnings(_inst, "AAPL")
    assert [r["symbol"] for r in rows] == ["AAPL"]
    _assert_sanitized_warning(msgs)


def test_inst_rescued_rejection_returns_rows_and_warns(inst_env, monkeypatch):
    monkeypatch.setattr(
        institutional_ownership,
        "_try_sec_13f",
        _returning([{"symbol": "AAPL", "investors": 9}]),
    )
    rows, msgs = _with_warnings(_inst, "AAPL")
    assert [r["symbol"] for r in rows] == ["AAPL"]
    _assert_sanitized_warning(msgs)


def test_inst_non_auth_failure_still_returns_empty(inst_env, monkeypatch):
    async def _boom(*args: Any, **kwargs: Any):
        raise UnauthorizedError("Unauthorized FMP request -> 500 -> upstream down")

    monkeypatch.setattr(FMPInstitutionalOwnershipFetcher, "aextract_data", _boom)
    rows, msgs = _with_warnings(_inst, "AAPL")
    assert rows == [] and not msgs
