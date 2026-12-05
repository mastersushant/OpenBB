"""Sector and industry snapshot/history route tests."""

# ruff: noqa: D103

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_fmp_cached import fmp_cached_provider
from openbb_fmp_cached.routers import market_performance_router
from openbb_fmp_cached.routers.market_performance_router import router
from pydantic import ValidationError

MODELS = {
    "SectorPerformanceSnapshot": (
        "sector_performance_snapshot",
        ("date", "exchange", "sector"),
    ),
    "IndustryPerformanceSnapshot": (
        "industry_performance_snapshot",
        ("date", "exchange", "industry"),
    ),
    "SectorPeSnapshot": ("sector_pe_snapshot", ("date", "exchange", "sector")),
    "IndustryPeSnapshot": ("industry_pe_snapshot", ("date", "exchange", "industry")),
    "HistoricalSectorPerformance": (
        "historical_sector_performance",
        ("sector", "from", "to", "exchange"),
    ),
    "HistoricalIndustryPerformance": (
        "historical_industry_performance",
        ("industry", "from", "to", "exchange"),
    ),
    "HistoricalSectorPe": (
        "historical_sector_pe",
        ("sector", "from", "to", "exchange"),
    ),
    "HistoricalIndustryPe": (
        "historical_industry_pe",
        ("industry", "from", "to", "exchange"),
    ),
}


def _manifest() -> list[dict]:
    path = Path(__file__).parents[1] / "openbb_fmp_cached/assets/model_routes.json"
    return json.loads(path.read_text(encoding="utf-8"))["routes"]


def test_eight_market_performance_models_have_stable_routes():
    evidence = {row["model"]: row for row in _manifest() if row["model"] in MODELS}
    assert set(evidence) == set(MODELS)
    paths = {route.path for route in router.api_router.routes}
    for model, (command, argument) in MODELS.items():
        arguments = argument if isinstance(argument, tuple) else (argument,)
        assert evidence[model]["command"] == command
        assert set(evidence[model]["arguments"]) == set(arguments)
        assert f"/{command}" in paths


@pytest.mark.parametrize(
    ("model", "argument", "value"),
    [
        ("SectorPerformanceSnapshot", "date", "2025-01-02"),
        ("IndustryPerformanceSnapshot", "date", "2025-01-02"),
        ("SectorPeSnapshot", "date", "2025-01-02"),
        ("IndustryPeSnapshot", "date", "2025-01-02"),
        ("HistoricalSectorPerformance", "sector", "Technology"),
        ("HistoricalIndustryPerformance", "industry", "Software"),
        ("HistoricalSectorPe", "sector", "Technology"),
        ("HistoricalIndustryPe", "industry", "Software"),
    ],
)
def test_snapshot_and_history_queries_keep_real_filters(model, argument, value):
    fetcher = fmp_cached_provider.fetcher_dict[model]
    query = fetcher.transform_query({argument: value})
    assert getattr(query, argument) == value
    if argument == "date":
        # Snapshots default to the latest trading day (#1508).
        assert fetcher.transform_query({}).date is None
        return
    with pytest.raises(ValidationError):
        fetcher.transform_query({})


def test_empty_performance_responses_remain_empty():
    for model, (_, argument) in MODELS.items():
        primary = argument[0] if isinstance(argument, tuple) else argument
        value = "2025-01-02" if primary == "date" else "Technology"
        fetcher = fmp_cached_provider.fetcher_dict[model]
        query = fetcher.transform_query({primary: value})
        assert fetcher.transform_data(query, []) == []


def test_cached_history_accepts_date_window_and_exchange_but_not_unknown_filters():
    """``from``/``to``/``exchange`` reach the fetcher (#1306); unknown names do not."""
    app = FastAPI()
    app.include_router(router.api_router)
    client = TestClient(app)
    rejected = client.get(
        "/historical_sector_performance",
        params={"provider": "fmp_cached", "sector": "Technology", "url": "x"},
    )
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "Unknown query arguments: url"

    captured = {}

    async def _capture(**kwargs):
        captured["extra"] = kwargs["extra_params"]
        return market_performance_router.OBBject(results=[], provider="fmp_cached")

    with patch.object(market_performance_router, "_dispatch", side_effect=_capture):
        accepted = client.request(
            "GET",
            "/historical_sector_performance",
            params={
                "provider": "fmp_cached",
                "sector": "Technology",
                "from": "2025-01-01",
                "to": "2025-01-31",
                "exchange": "NASDAQ",
            },
            json={},
        )
    assert accepted.status_code == 200
    assert captured["extra"].exchange == "NASDAQ"


def test_cached_snapshots_accept_exchange_and_group_filters():
    app = FastAPI()
    app.include_router(router.api_router)
    client = TestClient(app)
    for path, group in (
        ("/sector_performance_snapshot", "sector"),
        ("/industry_pe_snapshot", "industry"),
    ):
        response = client.get(
            path,
            params={
                "provider": "fmp_cached",
                "date": "2025-01-02",
                "exchange": "NASDAQ",
                group: "x",
                "url": "u",
            },
        )
        assert response.status_code == 422
        assert response.json()["detail"] == "Unknown query arguments: url"
