"""Search-style fetchers forward every documented query parameter and store the answer (#1306).

Before this change ``_SearchFetcherBase._fetch`` sent one query field (plus the
key) and kept nothing: ``limit``, ``page``, ``from``/``to``, ``period`` and the
sector/industry/exchange filters of the same FMP endpoints were unreachable
through the OpenBB commands. The fixtures under ``fixtures/fmp_rest/`` are real
FMP answers recorded with ``scripts/pi_fmp_record_rest.py``; the recorded
request parameters are what each fetcher must send.
"""

# ruff: noqa: D101, D102, D103, D107, D401
from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from openbb_fmp_cached import fmp_cached_provider
from openbb_fmp_cached.models.search_endpoints import _SearchFetcherBase
from openbb_fmp_cached.utils import raw_response_store as store

_FIXTURES = Path(__file__).parent / "fixtures" / "fmp_rest"
_CREDS = {"fmp_cached_api_key": "MOCK_API_KEY"}


def _fixture(name: str) -> dict:
    return json.loads((_FIXTURES / f"{name}.json").read_text("utf-8"))


# model, fixture, input params (python names), params FMP must receive
CASES: list[tuple[str, str, dict[str, Any], dict[str, str]]] = [
    (
        "SearchCusip",
        "search-cusip",
        {"cusip": "594918104"},
        {"cusip": "594918104"},
    ),
    (
        "SearchIsin",
        "search-isin",
        {"isin": "US5949181045"},
        {"isin": "US5949181045"},
    ),
    (
        "SearchExchangeVariants",
        "search-exchange-variants",
        {"symbol": "MSFT"},
        {"symbol": "MSFT"},
    ),
    (
        "SearchName",
        "search-name",
        {"query": "Apple", "limit": 3, "exchange": "NASDAQ"},
        {"query": "Apple", "limit": "3", "exchange": "NASDAQ"},
    ),
    (
        "SearchSymbol",
        "search-symbol",
        {"query": "AAPL", "limit": 3, "exchange": "NASDAQ"},
        {"query": "AAPL", "limit": "3", "exchange": "NASDAQ"},
    ),
    (
        "SearchCik",
        "search-cik",
        {"cik": "320193", "limit": 1},
        {"cik": "320193", "limit": "1"},
    ),
    (
        "GradesHistorical",
        "grades-historical",
        {"symbol": "AAPL", "limit": 5},
        {"symbol": "AAPL", "limit": "5"},
    ),
    (
        "RatingsHistorical",
        "ratings-historical",
        {"symbol": "AAPL", "limit": 5},
        {"symbol": "AAPL", "limit": "5"},
    ),
    (
        "HouseLatest",
        "house-latest",
        {"page": 0, "limit": 3},
        {"page": "0", "limit": "3"},
    ),
    (
        "SenateLatest",
        "senate-latest",
        {"page": 0, "limit": 3},
        {"page": "0", "limit": "3"},
    ),
    (
        "NewsCryptoLatest",
        "news-crypto-latest",
        {"page": 0, "limit": 3},
        {"page": "0", "limit": "3"},
    ),
    (
        "NewsCrypto",
        "news-crypto",
        {
            "symbols": "BTCUSD",
            "from_date": "2026-11-20",
            "to_date": "2026-11-21",
            "limit": 3,
        },
        {
            "symbols": "BTCUSD",
            "from": "2026-11-20",
            "to": "2026-11-21",
            "limit": "3",
        },
    ),
    (
        "DelistedCompanies",
        "delisted-companies",
        {"page": 0, "limit": 3},
        {"page": "0", "limit": "3"},
    ),
    (
        "SecFilings8K",
        "sec-filings-8k",
        {"from_date": "2026-11-20", "to_date": "2026-11-21", "page": 0, "limit": 3},
        {"from": "2026-11-20", "to": "2026-11-21", "page": "0", "limit": "3"},
    ),
    (
        "SectorPerformanceSnapshot",
        "sector-performance-snapshot",
        {"date": "2026-11-20", "exchange": "NASDAQ"},
        {"date": "2026-11-20", "exchange": "NASDAQ"},
    ),
    (
        "IndustryPerformanceSnapshot",
        "industry-performance-snapshot",
        {
            "date": "2026-11-20",
            "exchange": "NASDAQ",
            "industry": "Software - Application",
        },
        {
            "date": "2026-11-20",
            "exchange": "NASDAQ",
            "industry": "Software - Application",
        },
    ),
    (
        "HistoricalSectorPerformance",
        "historical-sector-performance",
        {
            "sector": "Technology",
            "from_date": "2026-11-10",
            "to_date": "2026-11-20",
            "exchange": "NASDAQ",
        },
        {
            "sector": "Technology",
            "from": "2026-11-10",
            "to": "2026-11-20",
            "exchange": "NASDAQ",
        },
    ),
    (
        "IncomeStatementAsReported",
        "income-statement-as-reported",
        {"symbol": "AAPL", "limit": 2, "period": "FY"},
        {"symbol": "AAPL", "limit": "2", "period": "FY"},
    ),
    (
        "HolidaysByExchange",
        "holidays-by-exchange",
        {"exchange": "NASDAQ", "from_date": "2026-01-01", "to_date": "2026-12-31"},
        {"exchange": "NASDAQ", "from": "2026-01-01", "to": "2026-12-31"},
    ),
    (
        "EconomicIndicators",
        "economic-indicators",
        {"name": "GDP", "from_date": "2025-01-01", "to_date": "2026-01-01"},
        {"name": "GDP", "from": "2025-01-01", "to": "2026-01-01"},
    ),
]


# These two fetchers build their own request (3 parameters / a binary download)
# and have their own tests.
_OWN_HTTP = {"FinancialReportsJson", "FinancialReportsXlsx"}
# conftest skips ids containing "performance" as slow tests
_IDS = [c[1].replace("performance", "perf") for c in CASES]


class FakeWriter:
    """Records what would be written; no database."""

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
    """Replace the HTTP client with a transport that answers from a fixture body."""
    seen: list[httpx.Request] = []
    state: dict[str, Any] = {"body": b"[]", "status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(state["status"], content=state["body"])

    real = httpx.AsyncClient

    class _Client(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return seen, state


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "fixture", "given", "sent"), CASES, ids=_IDS)
async def test_every_documented_parameter_reaches_fmp(
    model, fixture, given, sent, http, writer
):
    seen, state = http
    doc = _fixture(fixture)
    # The fixture records the request that produced it: it is the contract.
    assert {k: str(v) for k, v in doc["params"].items()} == sent
    state["body"] = json.dumps(doc["body"]).encode()
    fetcher = fmp_cached_provider.fetcher_dict[model]
    query = fetcher.transform_query(given)
    rows = await fetcher.aextract_data(query, _CREDS)
    (request,) = seen
    wire = dict(request.url.params)
    assert wire.pop("apikey") == "MOCK_API_KEY"
    assert wire == sent
    assert "unused" not in wire
    assert rows == doc["body"]
    # transform_data accepts the recorded rows and keeps their count
    assert len(fetcher.transform_data(query, rows)) == len(doc["body"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "fixture", "given", "sent"), CASES, ids=_IDS)
async def test_fetched_answer_is_stored_under_the_full_request(
    model, fixture, given, sent, http, writer
):
    seen, state = http
    doc = _fixture(fixture)
    body = json.dumps(doc["body"]).encode()
    state["body"] = body
    fetcher = fmp_cached_provider.fetcher_dict[model]
    await fetcher.aextract_data(fetcher.transform_query(given), _CREDS)
    stored = writer.statements
    assert len(stored) == 1, f"{model}: exactly one raw answer must be stored"
    sql, params = stored[0]
    path = doc["path"]
    assert params[3] == path
    # keyed by the complete request, so a different limit is a different row
    assert params[0] == store.request_key(path, sent)
    assert json.loads(params[4]) == [list(i) for i in sorted(sent.items())]
    assert gzip.decompress(params[7]) == body
    assert "MOCK_API_KEY" not in repr(params)


@pytest.mark.asyncio
async def test_different_limits_are_different_stored_requests(http, writer):
    seen, state = http
    state["body"] = json.dumps(_fixture("search-name")["body"]).encode()
    fetcher = fmp_cached_provider.fetcher_dict["SearchName"]
    for limit in (1, 2):
        await fetcher.aextract_data(
            fetcher.transform_query({"query": "Apple", "limit": limit}), _CREDS
        )
    keys = {params[0] for _, params in writer.statements}
    assert len(keys) == 2


@pytest.mark.asyncio
async def test_unset_optional_parameters_are_not_sent(http, writer):
    seen, state = http
    state["body"] = json.dumps(_fixture("search-name")["body"]).encode()
    fetcher = fmp_cached_provider.fetcher_dict["SearchName"]
    await fetcher.aextract_data(fetcher.transform_query({"query": "Apple"}), _CREDS)
    wire = dict(seen[0].url.params)
    assert set(wire) == {"query", "apikey"}


@pytest.mark.asyncio
async def test_empty_answer_is_returned_but_not_stored(http, writer):
    seen, state = http
    state["body"] = b"[]"
    fetcher = fmp_cached_provider.fetcher_dict["SearchName"]
    rows = await fetcher.aextract_data(
        fetcher.transform_query({"query": "zzzzzzzz"}), _CREDS
    )
    assert rows == []
    assert writer.statements == []


@pytest.mark.asyncio
async def test_fmp_error_is_raised_and_nothing_is_stored(http, writer):
    seen, state = http
    state.update(status=402, body=b"Payment Required")
    fetcher = fmp_cached_provider.fetcher_dict["SearchName"]
    with pytest.raises(httpx.HTTPStatusError):
        await fetcher.aextract_data(fetcher.transform_query({"query": "Apple"}), _CREDS)
    assert writer.statements == []


def _search_fetchers() -> list[tuple[str, type]]:
    return sorted(
        (model, fetcher)
        for model, fetcher in fmp_cached_provider.fetcher_dict.items()
        if isinstance(fetcher, type) and issubclass(fetcher, _SearchFetcherBase)
    )


def _minimal_params(fetcher: type) -> dict[str, Any]:
    """Required fields of the fetcher's query model, filled with plain values."""
    query_cls = fetcher.transform_query.__annotations__["return"]
    if isinstance(query_cls, str):
        query_cls = {c.__name__: c for c in _all_query_models()}[query_cls]
    values = {int: 1, str: "AAPL", float: 1.0, bool: False}
    out: dict[str, Any] = {}
    for name, field in query_cls.model_fields.items():
        if field.is_required():
            out[name] = values.get(field.annotation, "AAPL")
    return out


def _all_query_models() -> list[type]:
    from openbb_core.provider.abstract.query_params import QueryParams

    seen: list[type] = []
    stack = list(QueryParams.__subclasses__())
    while stack:
        cls = stack.pop()
        seen.append(cls)
        stack.extend(cls.__subclasses__())
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model", [m for m, _ in _search_fetchers() if m not in _OWN_HTTP]
)
async def test_required_only_call_sends_the_same_two_arguments_as_before(
    model, monkeypatch
):
    """Guard: a call with only required fields still calls ``_fetch(primary, creds)``."""
    from unittest.mock import AsyncMock

    fetcher = fmp_cached_provider.fetcher_dict[model]
    given = _minimal_params(fetcher)
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(fetcher, "_fetch", fetch)
    await fetcher.aextract_data(fetcher.transform_query(given), _CREDS)
    fetch.assert_awaited_once()
    args, kwargs = fetch.await_args
    assert len(args) == 2 and args[1] == _CREDS
    # the primary value is the one required field of the query model ("" when
    # the endpoint takes none), exactly what the per-fetcher code passed before
    required = [f for f in fetcher.transform_query(given).model_fields_set]
    expected = {str(given[f]) for f in required if f in given}
    assert args[0] in (expected | {""}) or not expected, (model, args[0], given)
    if fetcher._query_field not in ("", "unused") and given:
        assert args[0] != "", (model, "primary value was dropped")
    # optional fields default to "not sent"; only defaulted required-like ones
    # (page=0 on the 8-K feed) may appear
    assert set(kwargs) <= {"page", "limit", "_unkeyed"}, (model, kwargs)


@pytest.mark.asyncio
async def test_financial_reports_json_is_stored_with_all_three_parameters(http, writer):
    """The 3-parameter fetcher overrides ``_fetch`` and must store as well."""
    seen, state = http
    state["body"] = json.dumps(
        {"symbol": "AAPL", "year": "2024", "Cover Page": [{"a": 1}]}
    ).encode()
    fetcher = fmp_cached_provider.fetcher_dict["FinancialReportsJson"]
    query = fetcher.transform_query({"symbol": "AAPL", "year": 2024, "period": "FY"})
    rows = await fetcher.aextract_data(query, _CREDS)
    assert rows == [json.loads(state["body"])]
    ((_, params),) = writer.statements
    sent = {"symbol": "AAPL", "year": "2024", "period": "FY"}
    assert params[3] == "/financial-reports-json"
    assert params[0] == store.request_key("/financial-reports-json", sent)
    assert gzip.decompress(params[7]) == state["body"]


@pytest.mark.asyncio
async def test_undeclared_arguments_are_never_forwarded_to_fmp(http, writer):
    seen, state = http
    state["body"] = json.dumps(_fixture("search-name")["body"]).encode()
    fetcher = fmp_cached_provider.fetcher_dict["SearchName"]
    query = fetcher.transform_query(
        {"query": "Apple", "url": "https://example.com", "apikey": "other"}
    )
    await fetcher.aextract_data(query, _CREDS)
    assert dict(seen[0].url.params) == {"query": "Apple", "apikey": "MOCK_API_KEY"}
    ((_, params),) = writer.statements
    assert "example.com" not in repr(params)


@pytest.mark.asyncio
async def test_financial_reports_json_error_object_is_never_stored(http, writer):
    """A 200 error object must not become an immutable 10-K."""
    seen, state = http
    state["body"] = b'{"Error Message": "Limit Reach"}'
    fetcher = fmp_cached_provider.fetcher_dict["FinancialReportsJson"]
    query = fetcher.transform_query({"symbol": "AAPL", "year": 2024, "period": "FY"})
    await fetcher.aextract_data(query, _CREDS)
    assert writer.statements == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b'{"symbol": "AAPL", "period": "FY", "year": "2024"}',
        b'{"symbol": "AAPL", "period": "FY", "year": "2024", "Cover Page": []}',
    ],
    ids=["empty-dict", "metadata-only", "empty-sections"],
)
async def test_financial_reports_json_without_sections_is_not_stored(
    body, http, writer
):
    """A 10-K with no sections is an empty answer, never an immutable document."""
    seen, state = http
    state["body"] = body
    fetcher = fmp_cached_provider.fetcher_dict["FinancialReportsJson"]
    query = fetcher.transform_query({"symbol": "AAPL", "year": 2024, "period": "FY"})
    await fetcher.aextract_data(query, _CREDS)
    assert writer.statements == []


@pytest.mark.asyncio
async def test_financial_reports_json_with_sections_is_stored(http, writer):
    seen, state = http
    state["body"] = (
        b'{"symbol": "AAPL", "period": "FY", "year": "2024",'
        b' "Cover Page": [{"a": 1}]}'
    )
    fetcher = fmp_cached_provider.fetcher_dict["FinancialReportsJson"]
    query = fetcher.transform_query({"symbol": "AAPL", "year": 2024, "period": "FY"})
    await fetcher.aextract_data(query, _CREDS)
    assert len(writer.statements) == 1
