# ruff: noqa: D101, D102, D103, D107, D401
"""The twelve fetchers that had no fmp_cached counterpart (#1307).

Insider latest / by reporting name / transaction types, press-release and
stock-news feeds, SEC company search by CIK / symbol / name, House and Senate
trades by name, employee count and the 10-K workbook. The fixtures are real
FMP answers recorded with ``scripts/pi_fmp_record_rest.py``; every recorded
request is the contract for what the fetcher sends. None of these endpoints
returned 402 for our key, so no ``plan_limited`` entry applies.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from openbb_fmp_cached import fmp_cached_provider
from openbb_fmp_cached.utils import raw_response_store as store
from openbb_fmp_cached.utils.plan_limited import is_plan_limited

_FIXTURES = Path(__file__).parent / "fixtures" / "fmp_rest"
_ASSETS = Path(__file__).parents[1] / "openbb_fmp_cached" / "assets"
_CREDS = {"fmp_cached_api_key": "MOCK_API_KEY"}


def _fixture(name: str) -> dict:
    return json.loads((_FIXTURES / f"{name}.json").read_text("utf-8"))


# model, fixture, given params, params FMP must receive, fields the first row has
CASES: list[tuple[str, str, dict[str, Any], dict[str, str], dict[str, type]]] = [
    (
        "InsiderTradingLatest",
        "insider-trading-latest",
        {"page": 0, "limit": 5},
        {"page": "0", "limit": "5"},
        {"symbol": str, "price": float, "reporting_name": str, "form_type": str},
    ),
    (
        "InsiderTradingReportingName",
        "insider-trading-reporting-name",
        {"name": "Cook"},
        {"name": "Cook"},
        {"reporting_cik": str, "reporting_name": str},
    ),
    (
        "InsiderTradingTransactionTypes",
        "insider-trading-transaction-type",
        {},
        {},
        {"transaction_type": str},
    ),
    (
        "PressReleasesLatest",
        "news-press-releases-latest",
        {"page": 0, "limit": 3},
        {"page": "0", "limit": "3"},
        {"symbol": str, "published_date": str, "title": str, "text": str},
    ),
    (
        "StockNewsLatest",
        "news-stock-latest",
        {"page": 0, "limit": 3},
        {"page": "0", "limit": "3"},
        {"symbol": str, "published_date": str, "title": str, "url": str},
    ),
    (
        "SecCompanySearchCik",
        "sec-filings-company-search-cik",
        {"cik": "320193"},
        {"cik": "320193"},
        {"cik": str, "name": str, "sic_code": str, "industry_title": str},
    ),
    (
        "SecCompanySearchSymbol",
        "sec-filings-company-search-symbol",
        {"symbol": "AAPL"},
        {"symbol": "AAPL"},
        {"cik": str, "name": str, "business_address": str},
    ),
    (
        "SecCompanySearchName",
        "sec-filings-company-search-name",
        {"company": "Apple"},
        {"company": "Apple"},
        {"cik": str, "name": str, "phone_number": str},
    ),
    (
        "HouseTradesByName",
        "house-trades-by-name",
        {"name": "Pelosi"},
        {"name": "Pelosi"},
        {"symbol": str, "lastName": str, "amount": str},
    ),
    (
        "SenateTradesByName",
        "senate-trades-by-name",
        {"name": "Cruz"},
        {"name": "Cruz"},
        {"symbol": str, "lastName": str, "amount": str},
    ),
    (
        "EmployeeCount",
        "employee-count",
        {"symbol": "AAPL", "limit": 3},
        {"symbol": "AAPL", "limit": "3"},
        {"symbol": str, "employee_count": int, "period_of_report": str},
    ),
]

_IDS = [c[0] for c in CASES]


class FakeWriter:
    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple]] = []
        self.many: list[tuple[str, list[tuple]]] = []

    def ensure_tables(self) -> None:
        """No tables to create."""

    def execute(self, sql: str, params: tuple = ()) -> int:
        self.statements.append((sql, params))
        return 1

    def executemany(self, sql: str, rows: list[tuple]) -> int:
        self.many.append((sql, rows))
        return len(rows)


@pytest.fixture
def writer(monkeypatch) -> FakeWriter:
    fake = FakeWriter()
    monkeypatch.setattr(store, "_WRITER", fake)
    return fake


@pytest.fixture
def http(monkeypatch):
    seen: list[httpx.Request] = []
    state: dict[str, Any] = {"body": b"[]", "status": 200, "headers": {}}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            state["status"], content=state["body"], headers=state["headers"]
        )

    real = httpx.AsyncClient

    class _Client(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return seen, state


def test_all_twelve_models_are_registered_exactly_once():
    expected = {c[0] for c in CASES} | {"FinancialReportsXlsx"}
    registered = set(fmp_cached_provider.fetcher_dict)
    assert expected <= registered
    assert len(expected) == 12


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "fixture", "given", "sent", "fields"), CASES, ids=_IDS
)
async def test_fetcher_sends_the_recorded_request_and_parses_the_recorded_answer(
    model, fixture, given, sent, fields, http, writer
):
    seen, state = http
    doc = _fixture(fixture)
    assert doc["status"] == 200
    assert {k: str(v) for k, v in doc["params"].items()} == sent
    state["body"] = json.dumps(doc["body"]).encode()
    fetcher = fmp_cached_provider.fetcher_dict[model]
    query = fetcher.transform_query(given)
    raw = await fetcher.aextract_data(query, _CREDS)
    (request,) = seen
    assert request.url.path == "/stable" + doc["path"]
    wire = dict(request.url.params)
    assert wire.pop("apikey") == "MOCK_API_KEY"
    assert wire == sent
    assert "unused" not in wire
    rows = fetcher.transform_data(query, raw)
    assert len(rows) == len(doc["body"]) > 0, "empty on realistic input is a bug"
    first = rows[0].model_dump()
    for name, kind in fields.items():
        assert isinstance(first.get(name), kind), (model, name, first.get(name))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "fixture", "given", "sent", "fields"), CASES, ids=_IDS
)
async def test_answer_is_stored_raw_under_the_mcp_request_key(
    model, fixture, given, sent, fields, http, writer
):
    seen, state = http
    doc = _fixture(fixture)
    body = json.dumps(doc["body"]).encode()
    state["body"] = body
    fetcher = fmp_cached_provider.fetcher_dict[model]
    await fetcher.aextract_data(fetcher.transform_query(given), _CREDS)
    retention = store.retention_for(doc["path"])
    assert retention in {"feed", "revisable", "reference"}
    ((sql, params),) = writer.statements
    table = "fmp_mcp_ephemeral" if retention == "feed" else "fmp_mcp_document"
    assert f"INSERT INTO {table}" in sql
    assert params[0] == store.request_key(doc["path"], sent)
    assert params[3] == doc["path"] and params[5] == retention
    assert gzip.decompress(params[7]) == body
    if retention == "feed":
        ((many_sql, many_rows),) = writer.many
        assert "fmp_mcp_feed_item" in many_sql
        assert len(many_rows) == len(
            {json.dumps(r, sort_keys=True) for r in doc["body"]}
        )
    else:
        assert writer.many == []


@pytest.mark.parametrize(
    ("model", "missing"),
    [
        ("InsiderTradingReportingName", {}),
        ("SecCompanySearchCik", {}),
        ("SecCompanySearchSymbol", {}),
        ("SecCompanySearchName", {}),
        ("HouseTradesByName", {}),
        ("SenateTradesByName", {}),
        ("EmployeeCount", {}),
        ("FinancialReportsXlsx", {"symbol": "AAPL"}),
    ],
)
def test_required_arguments_are_enforced(model, missing):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        fmp_cached_provider.fetcher_dict[model].transform_query(missing)


@pytest.mark.asyncio
async def test_name_search_with_no_match_returns_empty_and_says_so(
    http, writer, caplog
):
    """Senate trades for a name with no disclosures: [] is returned, never stored."""
    seen, state = http
    state["body"] = b"[]"
    fetcher = fmp_cached_provider.fetcher_dict["SenateTradesByName"]
    query = fetcher.transform_query({"name": "Nobody"})
    with caplog.at_level(logging.DEBUG, logger=store.logger.name):
        raw = await fetcher.aextract_data(query, _CREDS)
    assert fetcher.transform_data(query, raw) == []
    assert writer.statements == []
    empty = [r for r in caplog.records if "empty answer" in r.getMessage()]
    assert empty and all(r.levelno == logging.DEBUG for r in empty)


@pytest.mark.asyncio
async def test_payment_required_propagates(http, writer):
    seen, state = http
    state.update(status=402, body=b"Payment Required")
    fetcher = fmp_cached_provider.fetcher_dict["InsiderTradingLatest"]
    with pytest.raises(httpx.HTTPStatusError):
        await fetcher.aextract_data(fetcher.transform_query({}), _CREDS)
    assert writer.statements == []


@pytest.mark.parametrize("model", [c[0] for c in CASES] + ["FinancialReportsXlsx"])
def test_recorded_calls_were_not_plan_limited(model):
    """Every endpoint answered 200 for our key, so none is registered as plan-limited."""
    assert is_plan_limited(model) is False


# --- 10-K workbook ---------------------------------------------------------------


def _xlsx() -> tuple[dict, bytes]:
    doc = _fixture("financial-reports-xlsx")
    return doc, base64.b64decode(doc["body"]["content_base64"])


@pytest.mark.asyncio
async def test_xlsx_fetcher_returns_the_workbook_and_stores_the_exact_bytes(
    http, writer
):
    seen, state = http
    doc, workbook = _xlsx()
    assert workbook[:4] == b"PK\x03\x04", "the recorded answer is a real xlsx"
    state["body"] = workbook
    state["headers"] = {
        "content-type": "application/json; charset=utf-8",
        "content-disposition": doc["body"]["content_disposition"],
    }
    fetcher = fmp_cached_provider.fetcher_dict["FinancialReportsXlsx"]
    query = fetcher.transform_query({"symbol": "AAPL", "year": 2024, "period": "FY"})
    raw = await fetcher.aextract_data(query, _CREDS)
    (request,) = seen
    assert request.url.path == "/stable/financial-reports-xlsx"
    wire = dict(request.url.params)
    assert wire.pop("apikey") == "MOCK_API_KEY"
    assert wire == {"symbol": "AAPL", "year": "2024", "period": "FY"}
    (row,) = fetcher.transform_data(query, raw)
    data = row.model_dump()
    assert data["symbol"] == "AAPL" and data["year"] == 2024 and data["period"] == "FY"
    assert data["file_name"] == "AAPL_2024_FY_.xlsx"
    assert data["size_bytes"] == len(workbook) == doc["body"]["size"]
    assert data["sha256"] == hashlib.sha256(workbook).hexdigest()
    assert base64.b64decode(data["content_base64"]) == workbook
    # stored once, untouched, as a kept-forever immutable document
    ((sql, params),) = writer.statements
    assert "INSERT INTO fmp_mcp_document" in sql
    assert params[5] == "immutable-doc" and params[8] is not None
    assert gzip.decompress(params[7]) == workbook
    assert params[0] == store.request_key("/financial-reports-xlsx", wire)


@pytest.mark.asyncio
async def test_xlsx_fetcher_rejects_an_answer_that_is_not_a_workbook(http, writer):
    seen, state = http
    state["body"] = b'{"Error Message": "Limit Reach"}'
    fetcher = fmp_cached_provider.fetcher_dict["FinancialReportsXlsx"]
    query = fetcher.transform_query({"symbol": "AAPL", "year": 2024, "period": "FY"})
    with pytest.raises(RuntimeError, match="not an XLSX workbook"):
        await fetcher.aextract_data(query, _CREDS)
    assert writer.statements == []


# --- routes ----------------------------------------------------------------------


ROUTES = {
    "InsiderTradingLatest": ("insider_trading_latest", {"page", "limit", "date"}),
    "InsiderTradingReportingName": ("insider_trading_reporting_name", {"name"}),
    "InsiderTradingTransactionTypes": ("insider_trading_transaction_types", set()),
    "PressReleasesLatest": ("press_releases_latest", {"page", "limit", "from", "to"}),
    "StockNewsLatest": ("stock_news_latest", {"page", "limit", "from", "to"}),
    "SecCompanySearchCik": ("sec_company_search_cik", {"cik"}),
    "SecCompanySearchSymbol": ("sec_company_search_symbol", {"symbol"}),
    "SecCompanySearchName": ("sec_company_search_name", {"company"}),
    "HouseTradesByName": ("house_trades_by_name", {"name"}),
    "SenateTradesByName": ("senate_trades_by_name", {"name"}),
    "EmployeeCount": ("employee_count", {"symbol", "limit"}),
    "FinancialReportsXlsx": ("financial_reports_xlsx", {"symbol", "year", "period"}),
}


def test_every_new_model_has_a_provider_owned_route_in_the_manifest():
    manifest = {
        row["model"]: row
        for row in json.loads((_ASSETS / "model_routes.json").read_text("utf-8"))[
            "routes"
        ]
    }
    for model, (command, arguments) in ROUTES.items():
        row = manifest[model]
        assert row["command"] == command
        assert row["canonical_route"] == f"/fmp_cached/{command}"
        assert set(row["arguments"]) == arguments
        assert row["providers"] == ["fmp_cached"]


def _example_params(router, model: str) -> dict:
    route = next(
        r
        for r in router.router.api_router.routes
        if r.openapi_extra and r.openapi_extra.get("model") == model
    )
    (example,) = route.openapi_extra["examples"]
    return dict(example.parameters)


@pytest.mark.parametrize(
    ("model", "required"),
    [
        ("HouseTradesByName", "name"),
        ("SenateTradesByName", "name"),
        ("SecCompanySearchName", "company"),
        ("SecCompanySearchCik", "cik"),
        ("SecCompanySearchSymbol", "symbol"),
        ("InsiderTradingReportingName", "name"),
        ("EmployeeCount", "symbol"),
    ],
)
def test_published_examples_carry_the_required_parameter(model, required):
    from openbb_fmp_cached.routers import corporate_router, government_news_router

    router = (
        government_news_router
        if model in ("HouseTradesByName", "SenateTradesByName")
        else corporate_router
    )
    example = _example_params(router, model)
    assert example.get(required), (model, example)
