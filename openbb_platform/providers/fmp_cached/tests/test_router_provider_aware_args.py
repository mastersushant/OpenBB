# ruff: noqa: D103
"""The #1306 extras are accepted only for ``provider=fmp_cached``.

The other provider (``fmp``) never declared them, so it keeps its 422.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_fmp_cached.routers import analyst_router, intraday_router, statements_router

CASES = [
    (analyst_router, "/ratings_historical", {"symbol": "AAPL"}, "limit"),
    (analyst_router, "/grades_historical", {"symbol": "AAPL"}, "limit"),
    (statements_router, "/income_statement_as_reported", {"symbol": "AAPL"}, "limit"),
    (
        statements_router,
        "/balance_sheet_statement_as_reported",
        {"symbol": "A"},
        "period",
    ),
    (statements_router, "/cash_flow_statement_as_reported", {"symbol": "A"}, "limit"),
    (
        statements_router,
        "/financial_statement_full_as_reported",
        {"symbol": "A"},
        "period",
    ),
    (intraday_router, "/holidays_by_exchange", {"exchange": "NASDAQ"}, "from"),
    (intraday_router, "/holidays_by_exchange", {"exchange": "NASDAQ"}, "to"),
]


def _client(module) -> TestClient:
    app = FastAPI()
    app.include_router(module.router.api_router)
    return TestClient(app)


@pytest.mark.parametrize(("module", "path", "base", "extra"), CASES)
def test_extra_is_rejected_for_fmp_and_accepted_for_fmp_cached(
    module, path, base, extra
):
    client = _client(module)
    rejected = client.get(path, params={"provider": "fmp", **base, extra: "5"})
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == f"Unknown query arguments: {extra}"
    done = module.OBBject(results=[], provider="fmp_cached")
    with patch.object(module, "_dispatch", new=AsyncMock(return_value=done)):
        accepted = client.request(
            "GET",
            path,
            params={"provider": "fmp_cached", **base, extra: "5"},
            json={},
        )
    assert accepted.status_code == 200


@pytest.mark.parametrize(("module", "path", "base", "extra"), CASES)
def test_unknown_names_are_rejected_for_fmp_cached_too(module, path, base, extra):
    response = _client(module).get(
        path, params={"provider": "fmp_cached", **base, "bogus": "1"}
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "Unknown query arguments: bogus"


def _request(**params: str):
    from types import SimpleNamespace

    return SimpleNamespace(query_params=params)


def _dependency(module, arguments, cached):
    if module is analyst_router:
        return module._reject_unknown(frozenset(arguments), frozenset(cached))
    return module._reject_unknown(arguments, cached)


ROUTER_MODULES = [analyst_router, intraday_router, statements_router]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module",
    ROUTER_MODULES
    + [
        __import__("openbb_fmp_cached.routers.corporate_router", fromlist=["x"]),
        __import__("openbb_fmp_cached.routers.government_news_router", fromlist=["x"]),
        __import__(
            "openbb_fmp_cached.routers.market_performance_router", fromlist=["x"]
        ),
        __import__("openbb_fmp_cached.routers.search_router", fromlist=["x"]),
        __import__(
            "openbb_fmp_cached.routers.reference_history_router", fromlist=["x"]
        ),
    ],
    ids=[
        "analyst",
        "intraday",
        "statements",
        "corporate",
        "gov-news",
        "market-perf",
        "search",
        "history",
    ],
)
async def test_without_a_provider_the_union_of_both_argument_sets_is_accepted(module):
    """No ``provider`` given: either may be chosen later, so accept the union."""
    from fastapi import HTTPException

    check = _dependency(module, {"symbol"}, {"symbol", "limit"})
    await check(_request(symbol="A", limit="5"))
    with pytest.raises(HTTPException):
        await check(_request(symbol="A", limit="5", provider="fmp"))
    await check(_request(symbol="A", limit="5", provider="fmp_cached"))
    with pytest.raises(HTTPException) as unknown:
        await check(_request(symbol="A", bogus="1"))
    assert unknown.value.detail == "Unknown query arguments: bogus"
