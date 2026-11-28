# ruff: noqa: D103
"""Live smoke tests for the endpoints added in #1307 (needs an FMP key; never run in CI).

One test per public entry point: a real call must return rows whose shape the
fetcher understands. The raw-store writer is replaced by the autouse fixture in
``conftest.py``, so these tests never write to a database.
"""

from __future__ import annotations

import pytest
from openbb_fmp_cached import fmp_cached_provider
from openbb_fmp_cached.models.available_directories import _resolve_api_key

CALLS = [
    ("InsiderTradingLatest", {"page": 0, "limit": 3}),
    ("InsiderTradingReportingName", {"name": "Cook"}),
    ("InsiderTradingTransactionTypes", {}),
    ("PressReleasesLatest", {"page": 0, "limit": 3}),
    ("StockNewsLatest", {"page": 0, "limit": 3}),
    ("SecCompanySearchCik", {"cik": "320193"}),
    ("SecCompanySearchSymbol", {"symbol": "AAPL"}),
    ("SecCompanySearchName", {"company": "Apple"}),
    ("HouseTradesByName", {"name": "Pelosi"}),
    ("SenateTradesByName", {"name": "Cruz"}),
    ("EmployeeCount", {"symbol": "AAPL", "limit": 3}),
    ("FinancialReportsXlsx", {"symbol": "AAPL", "year": 2024, "period": "FY"}),
]


@pytest.fixture(scope="module")
def credentials() -> dict[str, str]:
    try:
        return {"fmp_cached_api_key": _resolve_api_key(None)}
    except RuntimeError:
        pytest.skip("no FMP key configured")


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "params"), CALLS, ids=[c[0] for c in CALLS])
async def test_live_answer_is_non_empty_and_parses(model, params, credentials):
    fetcher = fmp_cached_provider.fetcher_dict[model]
    query = fetcher.transform_query(params)
    raw = await fetcher.aextract_data(query, credentials)
    assert raw, f"{model}: empty live answer for a known-good request"
    assert fetcher.transform_data(query, raw)
