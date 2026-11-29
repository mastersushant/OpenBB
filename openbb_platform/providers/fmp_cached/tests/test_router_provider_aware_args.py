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


def _request(path: str = "/x", **params: str):
    from types import SimpleNamespace

    return SimpleNamespace(query_params=params, url=SimpleNamespace(path=path))


def _dependency(module, arguments, cached, model):
    if module is analyst_router:
        return module._reject_unknown(frozenset(arguments), frozenset(cached), model)
    return module._reject_unknown(arguments, cached, model)


def _routers():
    from openbb_fmp_cached.routers import (
        corporate_router,
        government_news_router,
        market_performance_router,
        reference_history_router,
        search_router,
    )

    return [
        ("analyst", analyst_router),
        ("intraday", intraday_router),
        ("statements", statements_router),
        ("corporate", corporate_router),
        ("gov-news", government_news_router),
        ("market-perf", market_performance_router),
        ("search", search_router),
        ("history", reference_history_router),
    ]


ROUTERS = _routers()
# a model both providers serve (fmp first in the provider list)
SHARED_MODEL = "IncomeStatementAsReported"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module", [m for _, m in ROUTERS], ids=[name for name, _ in ROUTERS]
)
async def test_without_a_provider_the_effective_default_provider_decides(
    module, monkeypatch
):
    """No ``provider``: validate like the provider the command would then use.

    That is the user's configured default for the command, else the first provider
    of the route (``fmp`` for shared models). A cached-only argument is therefore a
    422 unless the effective provider is ``fmp_cached``.
    """
    from fastapi import HTTPException
    from openbb_fmp_cached.routers import _provider_choice

    check = _dependency(module, {"symbol"}, {"symbol", "limit"}, SHARED_MODEL)
    monkeypatch.setattr(_provider_choice, "_configured_default", lambda path: None)
    with pytest.raises(HTTPException) as strict:
        await check(_request(symbol="A", limit="5"))
    assert strict.value.detail == "Unknown query arguments: limit"
    await check(_request(symbol="A"))

    monkeypatch.setattr(
        _provider_choice, "_configured_default", lambda path: "fmp_cached"
    )
    await check(_request(symbol="A", limit="5"))
    with pytest.raises(HTTPException) as unknown:
        await check(_request(symbol="A", bogus="1"))
    assert unknown.value.detail == "Unknown query arguments: bogus"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module", [m for _, m in ROUTERS], ids=[name for name, _ in ROUTERS]
)
async def test_an_explicit_provider_always_wins(module, monkeypatch):
    from fastapi import HTTPException
    from openbb_fmp_cached.routers import _provider_choice

    monkeypatch.setattr(
        _provider_choice, "_configured_default", lambda path: "fmp_cached"
    )
    check = _dependency(module, {"symbol"}, {"symbol", "limit"}, SHARED_MODEL)
    with pytest.raises(HTTPException):
        await check(_request(symbol="A", limit="5", provider="fmp"))
    await check(_request(symbol="A", limit="5", provider="fmp_cached"))


def test_route_provider_order_and_unresolvable_models():
    from openbb_fmp_cached.routers import _provider_choice

    assert _provider_choice.route_providers(SHARED_MODEL)[0] == "fmp"
    assert _provider_choice.route_providers("InsiderTradingLatest") == ["fmp_cached"]
    assert _provider_choice.route_providers("NoSuchModel") == []
    # unresolvable: the strict (fmp) argument set
    assert _provider_choice.effective_provider(_request(), "NoSuchModel") == "fmp"


def test_as_reported_without_a_provider_is_a_422_for_limit_through_the_router():
    """FastAPI path: ``limit`` without ``provider`` is rejected (fmp is strict)."""
    response = _client(statements_router).get(
        "/income_statement_as_reported", params={"symbol": "AAPL", "limit": "5"}
    )
    assert response.status_code == 422
    assert "Unknown query arguments: limit" in str(response.json()["detail"])
