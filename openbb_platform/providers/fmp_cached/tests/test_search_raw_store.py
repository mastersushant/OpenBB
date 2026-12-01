"""Search-style fetchers store FMP's raw answers in the MCP store tables (#1306).

The MCP server (``openbb_fmp_cached_mcp``) must be able to answer the same
request from what an OpenBB command stored: same row key, same table, same
TTL. Error bodies and empty answers are never stored, a store failure never
drops the fetched data, and the database override ContextVar is honoured.
"""

# ruff: noqa: D101, D102, D103, D107, D401
from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any

import httpx
import pytest
from openbb_fmp_cached import fmp_cached_provider
from openbb_fmp_cached.utils import mcp_raw_store
from openbb_fmp_cached.utils.database import _database_override, database_override

pytest.importorskip(
    "openbb_fmp_cached_mcp", reason="parity tests need the fmp_cached_mcp extension"
)

# pylint: disable=wrong-import-position,wrong-import-order
from openbb_fmp_cached_mcp.endpoint_map import PARAM_RENAMES, endpoint_spec
from openbb_fmp_cached_mcp.policy import resolve_policy
from openbb_fmp_cached_mcp.server import _apply_defaults
from openbb_fmp_cached_mcp.service import StoreBackedUpstream
from openbb_fmp_cached_mcp.store import (
    DOCUMENT_TABLE,
    EPHEMERAL_TABLE,
    FEED_ITEM_TABLE,
    SqliteDatabase,
    Store,
    request_key,
)
from openbb_fmp_cached_mcp.upstream import to_rest_params

_CREDS = {"fmp_cached_api_key": "MOCK_API_KEY"}
_NOW = dt.datetime(2026, 11, 30, 15, 0, tzinfo=dt.timezone.utc)
_ROWS = [{"symbol": "AAPL", "name": "Apple Inc.", "date": "2026-01-02"}]

# model, OpenBB params, MCP tool, MCP arguments (hosted names) for the same request
CASES: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = [
    (
        "SearchSymbol",
        {"query": "AAPL", "limit": 3, "exchange": "NASDAQ"},
        "search",
        {
            "endpoint": "search-symbol",
            "query": "AAPL",
            "limit": 3,
            "exchange": "NASDAQ",
        },
    ),
    (
        "SearchCik",
        {"cik": "320193"},
        "search",
        {"endpoint": "search-CIK", "cik": "320193"},
    ),
    (
        "SectorPerformanceSnapshot",
        {"date": "2026-01-05"},
        "marketPerformance",
        {"endpoint": "sector-performance-snapshot", "date": "2026-01-05"},
    ),
    (
        "SectorPerformanceSnapshot",
        {"date": "2026-11-30"},
        "marketPerformance",
        {"endpoint": "sector-performance-snapshot", "date": "2026-11-30"},
    ),
    (
        "HistoricalSectorPerformance",
        {"sector": "Energy"},
        "marketPerformance",
        {"endpoint": "historical-sector-performance", "sector": "Energy"},
    ),
    (
        "HistoricalSectorPerformance",
        {"sector": "Energy", "from_date": "2025-01-01", "to_date": "2025-06-30"},
        "marketPerformance",
        {
            "endpoint": "historical-sector-performance",
            "sector": "Energy",
            "from_date": "2025-01-01",
            "to_date": "2025-06-30",
        },
    ),
    (
        "StockQuote",
        {"symbol": "AAPL"},
        "quote",
        {"endpoint": "quote", "symbol": "AAPL"},
    ),
]
_IDS = [f"{c[0]}-{i}" for i, c in enumerate(CASES)]


@pytest.fixture
def store(monkeypatch):
    s = Store(SqliteDatabase(":memory:"), now=lambda: _NOW)
    s.create_tables()
    mcp_raw_store.set_store_factory(lambda: s)
    yield s
    mcp_raw_store.set_store_factory(None)


@pytest.fixture
def fmp(monkeypatch):
    """Mock FMP: answers with ``state['status']`` / ``state['body']``."""
    state: dict[str, Any] = {"status": 200, "body": json.dumps(_ROWS).encode()}
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        state["sent"] = dict(request.url.params)
        return httpx.Response(state["status"], content=state["body"])

    class _Client(real):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return state


async def _run(model: str, params: dict[str, Any]) -> Any:
    fetcher = fmp_cached_provider.fetcher_dict[model]
    result = await fetcher.fetch_data(params, _CREDS)
    return result


def _mcp_key(tool: str, args: dict[str, Any]) -> str:
    """The key the MCP server derives for the same call (server.call_tool path)."""
    spec = endpoint_spec(tool, args["endpoint"])
    return request_key(
        spec["path"], to_rest_params(_apply_defaults(spec, args), PARAM_RENAMES)
    )


class _DeadUpstream:
    secret = "MOCK_API_KEY"

    async def fetch(self, path: str, params: dict[str, str]):
        raise AssertionError(
            f"MCP went to FMP for {path} {params}: not served from store"
        )


# --- (1) key parity -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("model,params,tool,args", CASES, ids=_IDS)
async def test_mcp_server_serves_the_stored_answer(
    store, fmp, model, params, tool, args
):
    await _run(model, params)
    key = _mcp_key(tool, args)
    stored = store.get_response(DOCUMENT_TABLE, key) or store.get_response(
        EPHEMERAL_TABLE, key
    )
    assert stored is not None, "no row under the MCP server's key"
    assert stored.body == fmp["body"]
    # The MCP server itself answers from the store without calling FMP.
    service = StoreBackedUpstream(_DeadUpstream(), store, now=lambda: _NOW)  # type: ignore[arg-type]
    result = await service.fetch_tool(tool, args)
    assert result.state == "cached"
    assert result.response.body == fmp["body"]


# --- (2)+(3) TTL and table parity with resolve_policy --------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("model,params,tool,args", CASES, ids=_IDS)
async def test_table_and_ttl_match_resolve_policy(
    store, fmp, model, params, tool, args
):
    await _run(model, params)
    policy = resolve_policy(tool, args, today=_NOW.date())
    table = EPHEMERAL_TABLE if policy.mode == "ephemeral" else DOCUMENT_TABLE
    other = DOCUMENT_TABLE if table == EPHEMERAL_TABLE else EPHEMERAL_TABLE
    stored = store.get_response(table, _mcp_key(tool, args))
    assert stored is not None, f"expected a row in {table}"
    assert store.count(other) == 0
    expected = (
        None
        if policy.refresh_s is None
        else _NOW + dt.timedelta(seconds=policy.refresh_s)
    )
    assert stored.fresh_until == expected
    assert dict(store.dump(table)[0])["retention"] == policy.retention


@pytest.mark.asyncio
async def test_series_without_range_is_ephemeral_and_with_past_range_is_kept(
    store, fmp
):
    await _run("HistoricalSectorPerformance", {"sector": "Energy"})
    assert store.count(DOCUMENT_TABLE) == 0
    assert store.count(EPHEMERAL_TABLE) == 1
    await _run(
        "HistoricalSectorPerformance",
        {"sector": "Energy", "from_date": "2025-01-01", "to_date": "2025-06-30"},
    )
    assert store.count(DOCUMENT_TABLE) == 1


@pytest.mark.asyncio
async def test_feed_listing_items_are_kept(store, fmp):
    await _run("StockNewsLatest", {"limit": 5})
    assert store.count(EPHEMERAL_TABLE) == 1
    assert store.count(FEED_ITEM_TABLE) == 1


# --- (4) database scope -------------------------------------------------------


class _RecordingDb(SqliteDatabase):
    def __init__(self) -> None:
        super().__init__(":memory:")
        self.scopes: list[str | None] = []
        self.creates = 0

    def execute(self, sql: str, params: tuple = ()) -> int:
        self.scopes.append(_database_override.get())
        self.creates += sql.startswith("CREATE TABLE")
        return super().execute(sql, params)


@pytest.mark.asyncio
async def test_writes_keep_the_callers_database_and_readiness_is_per_database(fmp):
    db = _RecordingDb()
    s = Store(db, now=lambda: _NOW)
    mcp_raw_store.set_store_factory(lambda: s)
    try:
        with database_override("scope_a"):
            await _run("SearchSymbol", {"query": "AAPL"})
            await _run("SearchSymbol", {"query": "MSFT"})
        with database_override("scope_b"):
            await _run("SearchSymbol", {"query": "AAPL"})
    finally:
        mcp_raw_store.set_store_factory(None)
    assert set(db.scopes) == {"scope_a", "scope_b"}
    assert db.scopes[0] == "scope_a" and db.scopes[-1] == "scope_b"
    assert db.creates == 6  # three tables, once per database


# --- (5) error bodies are never stored -----------------------------------------

_ERRORS = [
    (200, b'{"Error Message": "Invalid API KEY."}'),
    (200, b"<html><body>502 Bad Gateway</body></html>"),
    (401, b'{"Error Message": "Invalid API KEY."}'),
    (402, b"Restricted Endpoint"),
    (404, b"[]"),
    (500, b'{"error": "internal"}'),
    (503, b'[{"symbol": "AAPL"}]'),  # a good-looking body on a 5xx
]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body", _ERRORS)
async def test_error_answers_are_never_stored(store, fmp, status, body):
    fmp["status"], fmp["body"] = status, body
    with pytest.raises(Exception):  # noqa: B017  # pylint: disable=broad-except
        await _run("SearchSymbol", {"query": "AAPL"})
    assert [store.count(t) for t in (DOCUMENT_TABLE, EPHEMERAL_TABLE)] == [0, 0]


@pytest.mark.asyncio
async def test_empty_answers_are_never_stored(store, fmp):
    fmp["body"] = b"[]"
    try:
        await _run("SearchSymbol", {"query": "NOSUCH"})
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        pass  # OpenBB may report "no data"; only the store matters here
    assert [store.count(t) for t in (DOCUMENT_TABLE, EPHEMERAL_TABLE)] == [0, 0]


@pytest.mark.parametrize("status,body", _ERRORS + [(200, b"[]"), (200, b" {} ")])
def test_storable_rejects_errors_and_empties(status, body):
    assert mcp_raw_store.storable("search-symbol", status, body) is False


def test_storable_accepts_a_good_answer():
    assert mcp_raw_store.storable("search-symbol", 200, json.dumps(_ROWS).encode())


# --- (6) a store failure never drops the data ----------------------------------


class _BrokenDb(SqliteDatabase):
    def __init__(self) -> None:
        super().__init__(":memory:")
        self.calls = 0

    def execute(self, sql: str, params: tuple = ()) -> int:
        self.calls += 1
        raise RuntimeError("disk full")


@pytest.mark.asyncio
async def test_store_failure_keeps_the_fetched_data_and_backs_off(fmp, caplog):
    db = _BrokenDb()
    mcp_raw_store.set_store_factory(lambda: Store(db, now=lambda: _NOW))
    try:
        first = await _run("SearchSymbol", {"query": "AAPL"})
        second = await _run("SearchSymbol", {"query": "AAPL"})
    finally:
        mcp_raw_store.set_store_factory(None)
    assert [r.symbol for r in first] == ["AAPL"]
    assert [r.symbol for r in second] == ["AAPL"]
    assert db.calls == 1  # second write skipped while the scope backs off
    assert any("not stored" in r.getMessage() for r in caplog.records)


# --- bounded store write (C2) and missing extension (C3) ----------------------


def _patch_store(monkeypatch, fake):
    from openbb_fmp_cached.models import search_endpoints

    monkeypatch.setattr(search_endpoints, "store_raw_answer", fake)
    return search_endpoints


def test_raw_answer_stored_through_sdk_blocking_portal(fmp, monkeypatch):
    """The SDK path (``run_async``) closes its loop after the call: the write
    must be awaited, not left as a fire-and-forget task (#1306).
    """
    from openbb_core.provider.utils.helpers import run_async

    stored: list[str] = []

    async def fake(path, sent, status, body):
        await asyncio.sleep(0.05)  # an async store step, as a real DB write has
        stored.append(path)

    from openbb_fmp_cached.models import search_endpoints

    monkeypatch.setattr(mcp_raw_store, "store_raw_answer", fake)
    monkeypatch.setattr(search_endpoints, "store_raw_answer", fake, raising=False)
    fetcher = fmp_cached_provider.fetcher_dict["SearchSymbol"]
    rows = run_async(fetcher.fetch_data, {"query": "AAPL"}, _CREDS)
    assert [r.symbol for r in rows] == ["AAPL"]
    assert stored == ["search-symbol"]


@pytest.mark.asyncio
async def test_slow_store_is_bounded_and_data_intact(fmp, monkeypatch, caplog):
    mod = _patch_store(monkeypatch, None)
    monkeypatch.setattr(mod, "RAW_STORE_TIMEOUT_S", 0.3)
    cancelled: list[bool] = []

    async def slow(path, sent, status, body):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(mod, "store_raw_answer", slow)
    fetcher = fmp_cached_provider.fetcher_dict["SearchSymbol"]
    loop = asyncio.get_running_loop()
    start = loop.time()
    with caplog.at_level("WARNING"):
        rows = await fetcher.fetch_data({"query": "AAPL"}, _CREDS)
    assert loop.time() - start < 1.0
    assert [r.symbol for r in rows] == ["AAPL"]
    assert cancelled == [True]
    warnings = [r for r in caplog.records if "not stored" in r.getMessage()]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_failing_store_keeps_data_and_warns_once(fmp, monkeypatch, caplog):
    async def boom(path, sent, status, body):
        raise RuntimeError("secret-body")

    _patch_store(monkeypatch, boom)
    fetcher = fmp_cached_provider.fetcher_dict["SearchSymbol"]
    with caplog.at_level("WARNING"):
        rows = await fetcher.fetch_data({"query": "AAPL"}, _CREDS)
    assert [r.symbol for r in rows] == ["AAPL"]
    warnings = [r for r in caplog.records if "not stored" in r.getMessage()]
    assert len(warnings) == 1
    assert "secret-body" not in warnings[0].getMessage()


def test_extension_missing_means_not_storable_and_fetch_succeeds(fmp, monkeypatch):
    import asyncio
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("openbb_fmp_cached_mcp"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert (
        mcp_raw_store.storable("search-symbol", 200, json.dumps(_ROWS).encode())
        is False
    )

    async def go():
        fetcher = fmp_cached_provider.fetcher_dict["SearchSymbol"]
        rows = await fetcher.fetch_data({"query": "AAPL"}, _CREDS)
        return rows

    assert [r.symbol for r in asyncio.run(go())] == ["AAPL"]


# --- (7) one bad feed row never costs the good rows or marks the store down --


class _PickyDb(SqliteDatabase):
    """Rejects the batch, and any single row whose body holds ``bad``."""

    def __init__(self, error: type[Exception]) -> None:
        super().__init__(":memory:")
        self.error = error

    def executemany(self, sql: str, rows: list[tuple]) -> int:
        if "INSERT INTO" in sql and any("bad" in str(c) for r in rows for c in r):
            raise self.error("rejected")
        return super().executemany(sql, rows)


@pytest.fixture
def feed_write():
    def write(db, rows):
        mcp_raw_store.set_store_factory(lambda: Store(db, now=lambda: _NOW))
        mcp_raw_store._write(  # pylint: disable=protected-access
            "news/stock-latest", {}, json.dumps(rows).encode()
        )

    yield write
    mcp_raw_store.set_store_factory(None)  # also clears the back-off state


def test_bad_feed_row_keeps_good_rows_and_store_stays_up(feed_write, caplog):
    from openbb_fmp_cached_mcp.store import StoreDataError

    db = _PickyDb(StoreDataError)
    rows = [{"title": "ok1"}, {"title": "bad"}, {"title": "ok2"}]
    with caplog.at_level("WARNING"):
        feed_write(db, rows)
    stored = db.query(f"SELECT row_json FROM {FEED_ITEM_TABLE}")  # noqa: S608
    assert sorted(json.loads(r["row_json"])["title"] for r in stored) == ["ok1", "ok2"]
    assert not mcp_raw_store._down_until  # pylint: disable=protected-access
    assert sum("skipped 1" in r.getMessage() for r in caplog.records) == 1


def test_connection_error_still_marks_store_down(feed_write):
    from openbb_fmp_cached_mcp.store import StoreUnavailable

    db = _PickyDb(StoreUnavailable)
    with pytest.raises(StoreUnavailable):
        feed_write(db, [{"title": "bad"}])
    assert mcp_raw_store._down_until  # pylint: disable=protected-access
