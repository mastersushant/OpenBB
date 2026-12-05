"""Sector heat route with no date (#1508), replayed from a recorded cassette.

Kept apart from ``test_market_overview_1508`` so the market-breadth policy
evidence there runs without the cassette plugins.
"""

# pylint: disable=redefined-outer-name

from __future__ import annotations

from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_fmp_cached.utils import trading_days


@pytest.fixture
def no_db_holidays(monkeypatch):
    """Use the computed holiday fallback only (no market_holidays table read)."""
    monkeypatch.setattr(
        trading_days,
        "_holidays",
        lambda start, end: {date(2026, 7, 3), date(2026, 11, 26), date(2026, 12, 25)},
    )


@pytest.mark.record_http
def test_heat_route_without_date_returns_200(monkeypatch, no_db_holidays):
    """The sector heat route with no date answers 200 from the cassette (#1508)."""
    from openbb_fmp_cached.routers.market_performance_router import router

    monkeypatch.setattr(trading_days, "market_today", lambda: date(2026, 7, 19))
    app = FastAPI()
    app.include_router(router.api_router)
    client = TestClient(app)
    # The REST app sends an (empty) JSON body for provider-model GET routes.
    response = client.request(
        "GET",
        "/sector_performance_snapshot",
        params={"provider": "fmp_cached"},
        json={},
    )
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert results, "an empty heat map from a recorded snapshot = broken path"
    assert {row["date"] for row in results} == {"2026-07-17"}
    assert all(row.get("sector") for row in results)
