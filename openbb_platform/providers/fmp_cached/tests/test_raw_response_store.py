"""Raw response store for the search-style fetchers (#1306).

The store keeps the raw FMP JSON of every pass-through fetch in the same
tables the fmp_cached MCP server uses (``fmp_mcp_document`` for kept-forever
answers, ``fmp_mcp_ephemeral`` for the only prunable class and
``fmp_mcp_feed_item`` for feed items), so a response fetched through an
OpenBB command is a store hit for the MCP server and the other way round.

No test here touches a real database: the writer seam is replaced by a fake.
"""

# ruff: noqa: D101, D102, D103, D107, D401
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import importlib.util
import json
import logging
import sys
from pathlib import Path

import pytest
from openbb_fmp_cached.utils import raw_response_store as store

_NOW = dt.datetime(2026, 11, 28, 12, 0, 0, tzinfo=dt.timezone.utc)
_REPO = Path(__file__).resolve().parents[4]
_MCP_PKG = _REPO / "openbb_platform" / "extensions" / "fmp_cached_mcp"
_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "fmp_rest"


class FakeWriter:
    """Records statements instead of talking to MySQL."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.statements: list[tuple[str, tuple]] = []
        self.many: list[tuple[str, list[tuple]]] = []
        self.tables_ensured = 0
        self.fail = fail
        self.ensure_fail: Exception | None = None

    def ensure_tables(self) -> None:
        self.tables_ensured += 1
        if self.ensure_fail:
            raise self.ensure_fail

    def execute(self, sql: str, params: tuple = ()) -> int:
        if self.fail:
            raise self.fail
        self.statements.append((sql, params))
        return 1

    def executemany(self, sql: str, rows: list[tuple]) -> int:
        if self.fail:
            raise self.fail
        self.many.append((sql, rows))
        return len(rows)


@pytest.fixture
def writer(monkeypatch) -> FakeWriter:
    fake = FakeWriter()
    monkeypatch.setattr(store, "_WRITER", fake)
    return fake


def _row(params: tuple) -> dict:
    cols = (
        "cache_key",
        "tool",
        "endpoint",
        "path",
        "query_json",
        "retention",
        "status",
        "body",
        "fetched_at",
        "limit_at",
    )
    return dict(zip(cols, params, strict=True))


def test_request_key_matches_the_mcp_store():
    """A response stored here is a store hit for the MCP server (same key)."""
    spec = importlib.util.spec_from_file_location(
        "_mcp_store_for_key_parity",
        _MCP_PKG / "openbb_fmp_cached_mcp" / "store.py",
    )
    if spec is None or spec.loader is None or not _MCP_PKG.exists():
        pytest.skip("fmp_cached_mcp sources are not part of this checkout")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations here
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    for path, params in (
        ("/grades", {"symbol": "AAPL"}),
        ("/search-name", {"query": "Apple", "limit": "5"}),
        ("/news/stock-latest", {"limit": "2", "page": "0"}),
    ):
        assert store.request_key(path, params) == module.request_key(path, params)


def test_request_key_is_order_independent_and_param_sensitive():
    base = store.request_key("/search-name", {"query": "a", "limit": "5"})
    assert base == store.request_key("/search-name", {"limit": "5", "query": "a"})
    assert base != store.request_key("/search-name", {"query": "a", "limit": "6"})
    assert base != store.request_key("/search-name", {"query": "a"})


def test_endpoint_table_matches_the_mcp_endpoint_map():
    """Retention classes come from the MCP endpoint map, not from a guess."""
    path = _MCP_PKG / "openbb_fmp_cached_mcp" / "assets" / "endpoint_map.json"
    if not path.exists():
        pytest.skip("fmp_cached_mcp sources are not part of this checkout")
    first: dict[str, tuple[str, str, str]] = {}
    for tool, endpoints in json.loads(path.read_text("utf-8")).items():
        for endpoint, spec in endpoints.items():
            first.setdefault(
                spec["path"].lstrip("/"), (tool, endpoint, spec["retention"])
            )
    checked = 0
    for fmp_path, entry in store.ENDPOINTS.items():
        if fmp_path in first:
            assert entry == first[fmp_path], fmp_path
            checked += 1
    assert checked >= 100  # the table is mostly hosted endpoints


@pytest.mark.parametrize(
    ("path", "retention"),
    [
        ("grades", "revisable"),
        ("ratings-snapshot", "ephemeral"),
        ("news/stock-latest", "feed"),
        ("financial-reports-xlsx", "immutable-doc"),
        ("insider-trading-transaction-type", "reference"),
        ("commitment-of-traders-report", "series"),
    ],
)
def test_retention_class_per_path(path, retention):
    assert store.retention_for(path) == retention


def test_unknown_path_is_ephemeral_never_kept_forever():
    assert store.retention_for("not-a-known-endpoint") == "ephemeral"


def test_revisable_answer_goes_to_the_kept_forever_document_table(writer):
    rows = [{"symbol": "AAPL", "newGrade": "Buy"}]
    assert store.persist_raw_response("grades", {"symbol": "AAPL"}, rows, now=_NOW)
    ((sql, params),) = writer.statements
    assert "INSERT INTO fmp_mcp_document" in sql
    assert "ON DUPLICATE KEY UPDATE" in sql
    row = _row(params)
    assert row["cache_key"] == store.request_key("/grades", {"symbol": "AAPL"})
    assert (row["tool"], row["endpoint"], row["path"]) == (
        "analyst",
        "grades",
        "/grades",
    )
    assert row["retention"] == "revisable"
    assert row["status"] == 200
    assert json.loads(gzip.decompress(row["body"])) == rows
    assert row["fetched_at"] == "2026-11-28 12:00:00"
    # revisable documents are refreshed daily but never deleted
    assert row["limit_at"] == "2026-11-29 12:00:00"
    assert writer.tables_ensured == 1


def test_immutable_document_has_no_refresh_deadline(writer):
    store.persist_raw_response(
        "financial-reports-xlsx",
        {"symbol": "AAPL", "year": 2024, "period": "FY"},
        [{"blob": "x"}],
        now=_NOW,
    )
    ((sql, params),) = writer.statements
    assert "fmp_mcp_document" in sql
    row = _row(params)
    assert row["limit_at"] is None
    assert json.loads(row["query_json"]) == [
        ["period", "FY"],
        ["symbol", "AAPL"],
        ["year", "2024"],
    ]


def test_ephemeral_answer_goes_to_the_prunable_table_with_a_ttl(writer):
    store.persist_raw_response(
        "ratings-snapshot", {"symbol": "AAPL"}, [{"symbol": "AAPL"}], now=_NOW
    )
    ((sql, params),) = writer.statements
    assert "INSERT INTO fmp_mcp_ephemeral" in sql
    assert "fmp_mcp_document" not in sql
    row = _row(params)
    assert row["retention"] == "ephemeral"
    assert row["limit_at"] == "2026-11-28 12:15:00"  # 900 s default TTL


def test_feed_keeps_every_item_forever_and_the_listing_briefly(writer):
    items = [
        {"symbol": "A", "title": "one", "url": "u1"},
        {"symbol": "B", "title": "two", "url": "u2"},
        {"symbol": "A", "title": "one", "url": "u1"},  # duplicate collapses
    ]
    store.persist_raw_response(
        "news/stock-latest", {"limit": 3, "page": 0}, items, now=_NOW
    )
    ((sql, params),) = writer.statements
    assert "INSERT INTO fmp_mcp_ephemeral" in sql
    assert _row(params)["limit_at"] == "2026-11-28 12:10:00"  # 600 s listing TTL
    ((many_sql, many_rows),) = writer.many
    assert "INSERT INTO fmp_mcp_feed_item" in many_sql
    assert len(many_rows) == 2
    canonical = json.dumps(items[0], ensure_ascii=False, sort_keys=True)
    expected_id = hashlib.sha256(canonical.encode()).hexdigest()
    assert {r[1] for r in many_rows} >= {expected_id}
    assert {r[0] for r in many_rows} == {"/news/stock-latest"}  # MCP family


def test_empty_answer_is_not_stored_and_is_logged(writer, caplog):
    with caplog.at_level(logging.DEBUG, logger=store.logger.name):
        stored = store.persist_raw_response("grades", {"symbol": "ZZZZ"}, [], now=_NOW)
    assert stored is False
    assert writer.statements == [] and writer.many == []
    empty = [r for r in caplog.records if "empty answer" in r.getMessage()]
    assert empty and all(r.levelno == logging.DEBUG for r in empty)


def test_the_api_key_is_never_part_of_the_stored_request(writer):
    store.persist_raw_response(
        "grades",
        {"symbol": "AAPL", "apikey": "SECRET-VALUE"},
        [{"symbol": "AAPL"}],
        now=_NOW,
    )
    ((sql, params),) = writer.statements
    assert "SECRET-VALUE" not in repr(params)
    assert "apikey" not in repr(params)
    assert _row(params)["cache_key"] == store.request_key("/grades", {"symbol": "AAPL"})


def test_a_failing_database_never_loses_the_fetched_answer(writer, caplog):
    writer.fail = RuntimeError("db down")
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        stored = store.persist_raw_response(
            "grades", {"symbol": "AAPL"}, [{"symbol": "AAPL"}], now=_NOW
        )
    assert stored is False
    assert [r for r in caplog.records if "not stored" in r.getMessage()]
    assert "db down" not in caplog.text  # driver text can carry credentials


def test_oversized_answer_is_skipped(writer, monkeypatch):
    monkeypatch.setattr(store, "MAX_STORED_BODY_BYTES", 10)
    assert not store.persist_raw_response(
        "grades", {"symbol": "AAPL"}, [{"symbol": "AAPL" * 10}], now=_NOW
    )
    assert writer.statements == []


def test_recorded_fixture_round_trips_through_the_store(writer):
    """Realistic rows (recorded from FMP) survive gzip + JSON unchanged."""
    fixture = _FIXTURE_DIR / "grades-historical.json"
    rows = json.loads(fixture.read_text("utf-8"))["body"]
    assert rows, "fixture must not be empty (loud-empty rule)"
    store.persist_raw_response(
        "grades-historical", {"symbol": "AAPL", "limit": 5}, rows, now=_NOW
    )
    ((_, params),) = writer.statements
    assert json.loads(gzip.decompress(_row(params)["body"])) == rows


def _load_mcp_store():
    spec = importlib.util.spec_from_file_location(
        "_mcp_store_for_feed_parity",
        _MCP_PKG / "openbb_fmp_cached_mcp" / "store.py",
    )
    if spec is None or spec.loader is None or not _MCP_PKG.exists():
        pytest.skip("fmp_cached_mcp sources are not part of this checkout")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def test_feed_items_have_the_same_family_and_ids_as_the_mcp_store(writer):
    """The MCP server stores feed items under the path with its leading slash."""
    mcp = _load_mcp_store()
    rows = [
        {"symbol": "A", "title": "one", "url": "u1"},
        {"symbol": "B", "title": "two", "url": "u2"},
        {"symbol": "A", "title": "one", "url": "u1"},
    ]
    mcp_store = mcp.Store(mcp.SqliteDatabase(":memory:"))
    mcp_store.create_tables()
    mcp_store.put_feed_items("/news/stock-latest", rows)
    expected = {
        (r["family"], r["item_id"], r["row_json"])
        for r in mcp_store.dump(mcp.FEED_ITEM_TABLE)
    }
    store.persist_raw_response("news/stock-latest", {"limit": 3}, rows, now=_NOW)
    ((_, many_rows),) = writer.many
    assert {(r[0], r[1], r[2]) for r in many_rows} == expected


# --- store-down circuit breaker ---------------------------------------------------


class OperationalError(Exception):
    """Same name as the MySQL driver's outage error (matched by name)."""


class DataError(Exception):
    """A rejected statement, not an outage."""


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(store, "_monotonic", lambda: now["t"])
    monkeypatch.setattr(store._BREAKER, "until", None)
    return now


def test_second_write_inside_the_window_does_not_touch_the_database(writer, clock):
    writer.fail = OperationalError(2003)
    row = [{"symbol": "AAPL"}]
    assert not store.persist_raw_response("grades", {"symbol": "A"}, row, now=_NOW)
    assert writer.tables_ensured == 1
    clock["t"] += store.STORE_RETRY_S - 1
    assert not store.persist_raw_response("grades", {"symbol": "B"}, row, now=_NOW)
    assert writer.tables_ensured == 1, "no connection attempt while the store is down"


def test_writes_resume_after_the_backoff(writer, clock):
    writer.fail = OperationalError(2003)
    row = [{"symbol": "AAPL"}]
    store.persist_raw_response("grades", {"symbol": "A"}, row, now=_NOW)
    writer.fail = None
    clock["t"] += store.STORE_RETRY_S + 1
    assert store.persist_raw_response("grades", {"symbol": "B"}, row, now=_NOW)
    assert writer.tables_ensured == 2


def test_a_rejected_statement_is_not_an_outage(writer, clock):
    writer.fail = DataError(1406)
    row = [{"symbol": "AAPL"}]
    assert not store.persist_raw_response("grades", {"symbol": "A"}, row, now=_NOW)
    writer.fail = None
    assert store.persist_raw_response("grades", {"symbol": "B"}, row, now=_NOW)


def test_outage_is_logged_once_per_window(writer, clock, caplog):
    writer.fail = OperationalError(2003)
    row = [{"symbol": "AAPL"}]
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        for symbol in "ABC":
            store.persist_raw_response("grades", {"symbol": symbol}, row, now=_NOW)
    unavailable = [r for r in caplog.records if "store unavailable" in r.getMessage()]
    assert len(unavailable) == 1


# --- error bodies are never stored --------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        b'{"Error Message": "Limit Reach . Please upgrade"}',
        b'{"error": "boom"}',
        b"\xef\xbb\xbf" + b'{"Error Message": "bom"}',
        b"<html>Bad gateway</html>",
        b"",
    ],
)
def test_error_or_non_json_bodies_are_not_stored(writer, body):
    stored = store.persist_raw_response(
        "financial-reports-json",
        {"symbol": "AAPL"},
        [{"Error Message": "x"}],
        body=body,
        now=_NOW,
    )
    assert stored is False
    assert writer.statements == [] and writer.many == []


def test_a_normal_object_without_an_error_key_is_stored(writer):
    assert store.persist_raw_response(
        "financial-reports-json",
        {"symbol": "AAPL"},
        [{"symbol": "AAPL"}],
        body=b'{"symbol": "AAPL", "error": 0}',
        now=_NOW,
    )


def test_a_workbook_is_stored_although_it_is_not_json(writer):
    assert store.persist_raw_response(
        "financial-reports-xlsx",
        {"symbol": "AAPL", "year": 2024, "period": "FY"},
        [{"k": 1}],
        body=b"PK\x03\x04binary",
        now=_NOW,
    )
    ((_, params),) = writer.statements
    assert _row(params)["retention"] == "immutable-doc"


class ProgrammingError(Exception):
    """Same name as the driver's privilege/missing-table error (1142 / 1146)."""


@pytest.mark.parametrize("code", [1142, 1146])
def test_table_creation_failure_backs_off_for_a_long_time(writer, clock, caplog, code):
    """No CREATE privilege or a missing table is not fixed in a minute: 10 min."""
    writer.ensure_fail = ProgrammingError(code)
    row = [{"symbol": "AAPL"}]
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        for symbol in "ABC":
            assert not store.persist_raw_response(
                "grades", {"symbol": symbol}, row, now=_NOW
            )
    assert writer.tables_ensured == 1
    assert len([r for r in caplog.records if "tables" in r.getMessage()]) == 1
    clock["t"] += store.TABLES_RETRY_S - 1
    store.persist_raw_response("grades", {"symbol": "D"}, row, now=_NOW)
    assert writer.tables_ensured == 1
    clock["t"] += 2
    writer.ensure_fail = None
    assert store.persist_raw_response("grades", {"symbol": "E"}, row, now=_NOW)
    assert writer.tables_ensured == 2


def test_table_backoff_is_longer_than_the_connection_backoff():
    assert store.TABLES_RETRY_S >= 10 * 60 > store.STORE_RETRY_S


def test_an_outage_while_creating_tables_backs_off_briefly(writer, clock):
    """An unreachable server clears by itself: 60 s, not the 10-minute DDL wait."""
    writer.ensure_fail = OperationalError(2003)
    row = [{"symbol": "AAPL"}]
    assert not store.persist_raw_response("grades", {"symbol": "A"}, row, now=_NOW)
    clock["t"] += store.STORE_RETRY_S + 1
    writer.ensure_fail = None
    assert store.persist_raw_response("grades", {"symbol": "B"}, row, now=_NOW)
    assert writer.tables_ensured == 2
