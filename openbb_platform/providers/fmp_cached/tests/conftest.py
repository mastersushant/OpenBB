"""Pytest configuration for FMP Cached provider tests."""

import asyncio
import importlib.util
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest


def pytest_configure(config):
    """Configure pytest with custom markers."""
    config.addinivalue_line("markers", "unit: Unit tests")
    config.addinivalue_line("markers", "integration: Integration tests")
    config.addinivalue_line("markers", "slow: Slow running tests")
    config.addinivalue_line("markers", "database: Tests requiring database")
    config.addinivalue_line("markers", "api: Tests requiring API access")


_TESTS_DIR = Path(__file__).resolve().parent


def _skip_unopted_integration(items):
    """Skip this suite's integration tests (not other suites') unless opted in."""
    if os.environ.get("FMP_CACHED_TESTS_ALLOW_REAL_DB") == "1":
        return
    skip_integration = pytest.mark.skip(
        reason="integration test: set FMP_CACHED_TESTS_ALLOW_REAL_DB=1 and "
        "provide the openbb_fmp_cache_scratch database"
    )
    for item in items:
        path = Path(str(getattr(item, "path", ""))).resolve()
        if _TESTS_DIR in path.parents and item.get_closest_marker("integration"):
            item.add_marker(skip_integration)


def pytest_collection_modifyitems(config, items):
    """Modify test collection to add markers automatically."""
    _skip_unopted_integration(items)
    for item in items:
        # Add unit marker to tests not marked otherwise
        if not any(
            mark.name in ["integration", "slow", "database", "api"]
            for mark in item.iter_markers()
        ):
            item.add_marker(pytest.mark.unit)

        # Add slow marker to performance tests
        is_unit_router_contract = "test_market_performance_router.py" in item.nodeid
        if (
            "performance" in item.nodeid
            and not is_unit_router_contract
            or "scalability" in item.nodeid
        ):
            item.add_marker(pytest.mark.slow)

        # Add database marker to database-related tests
        if "database" in item.nodeid or "cache" in item.nodeid:
            item.add_marker(pytest.mark.database)

        # Add API marker to API-related tests
        if "fmp" in item.nodeid or "api" in item.nodeid:
            item.add_marker(pytest.mark.api)


def _load_db_guard():
    """Load the guard from this checkout by path (a stale install cannot win).

    Registered as ``openbb_fmp_cached.testing`` so tests patch the module that is
    actually installed.
    """
    name = "openbb_fmp_cached.testing"
    path = Path(__file__).resolve().parents[1] / "openbb_fmp_cached" / "testing.py"
    loaded = sys.modules.get(name)
    if loaded is not None and Path(loaded.__file__).resolve() == path:
        return loaded
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # tests import it by this name and patch it
    spec.loader.exec_module(module)
    return module


_load_db_guard()  # register at import time, before any test module imports it


@pytest.fixture(scope="session", autouse=True)
def _no_real_mysql():
    """Refuse real MySQL connections unless FMP_CACHED_TESTS_ALLOW_REAL_DB=1 (#1405)."""
    restore = _load_db_guard().install_db_guard()
    yield
    restore()


@pytest.fixture(scope="session")
def event_loop():
    """Create an instance of the default event loop for the test session."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def mock_database():
    """Provide a mock database connection for testing."""
    mock_db = MagicMock()
    mock_db.execute.return_value = None
    mock_db.fetchall.return_value = []
    mock_db.fetchone.return_value = None
    return mock_db


@pytest.fixture
def mock_credentials():
    """Provide mock FMP API credentials for testing."""
    return {"fmp_api_key": "test_api_key_123456"}


@pytest.fixture
def sample_cache_data():
    """Provide sample cached data for testing."""
    return [
        {
            "symbol": "AAPL",
            "date": "2024-01-02",
            "open": 184.0,
            "high": 186.0,
            "low": 183.0,
            "close": 185.0,
            "volume": 45000000,
            "change": 1.0,
            "changePercent": 0.54,
            "vwap": 184.5,
        },
        {
            "symbol": "AAPL",
            "date": "2024-01-03",
            "open": 185.0,
            "high": 187.0,
            "low": 184.0,
            "close": 186.0,
            "volume": 42000000,
            "change": 1.0,
            "changePercent": 0.54,
            "vwap": 185.5,
        },
    ]


@pytest.fixture
def sample_fmp_response():
    """Provide sample FMP API response data for testing."""
    return [
        {
            "date": "2024-01-02",
            "open": 184.0,
            "high": 186.0,
            "low": 183.0,
            "close": 185.0,
            "adjClose": 185.0,
            "volume": 45000000,
            "unadjustedVolume": 45000000,
            "change": 1.0,
            "changePercent": 0.54,
            "vwap": 184.5,
            "label": "January 02, 24",
            "changeOverTime": 0.0054,
        }
    ]


@pytest.fixture
def cleanup_database():
    """Cleanup fixture that runs after database tests."""
    yield  # Test runs here
    # Cleanup code would go here if needed


def pytest_runtest_setup(item):
    """Set up marker-driven skips before each test."""
    # Skip slow tests unless specifically requested
    if "slow" in [
        mark.name for mark in item.iter_markers()
    ] and not item.config.getoption("--runslow", default=False):
        pytest.skip("need --runslow option to run slow tests")


def pytest_addoption(parser):
    """Add custom command line options."""
    parser.addoption(
        "--runslow", action="store_true", default=False, help="run slow tests"
    )
    parser.addoption(
        "--runintegration",
        action="store_true",
        default=False,
        help="run integration tests",
    )
    parser.addoption(
        "--database-url",
        action="store",
        default="sqlite:///:memory:",
        help="database URL for testing",
    )


# Mock for jupyter environment check removed - no longer needed


@pytest.fixture(scope="session")
def setup_test_database():
    """Create the scratch database once per session when opted in.

    Never forces FMP_CACHE_TEST_MODE (it hard-codes the LIVE
    ``openbb_fmp_cache_test`` database, #1405). Only this call may open a
    database-less connection (CREATE DATABASE IF NOT EXISTS ...scratch). The
    scratch override itself is per test (``setup_test_tables``), so later tests
    never see a scratch pool.
    """
    from openbb_fmp_cached.testing import (
        SCRATCH_DATABASE,
        allow_scratch_database_creation,
        real_db_allowed,
    )
    from openbb_fmp_cached.utils.database import database_override, init_database

    with database_override(SCRATCH_DATABASE):
        if real_db_allowed():
            with allow_scratch_database_creation():
                init_database(auto_create=True)
        else:
            # Never connect: FMP_CACHE_AUTO_CREATE_DB=true in a dev env must not
            # make every fixture-dependent unit test fail on the guard.
            init_database(auto_create=False)

    yield

    # Cleanup after all tests (optional - comment out if you want to inspect data)
    # try:
    #     execute_query("DROP DATABASE IF EXISTS openbb_fmp_cache_test")
    # except:
    #     pass


# ---------------------------------------------------------------------------
# SQLite double that speaks the provider's MySQL dialect (#1302, #1303).
# ---------------------------------------------------------------------------


class MySqlishSeam:
    """SQLite stand-in for ``execute_query`` / ``execute_many``."""

    def __init__(self) -> None:
        # check_same_thread=False: some tests drive the seam from threads.
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("DATABASE", 0, lambda: "main")
        self.conn.create_function("JSON_UNQUOTE", 1, lambda v: v)
        # The database clock. None = SQLite's own UTC clock; a test may
        # set it to prove a reader uses the DB clock, not Python's.
        self.clock: str | None = None
        self.conn.create_function(
            "DB_NOW",
            0,
            lambda: self.clock
            or self.conn.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0],
        )
        self.statements: list[str] = []

    @staticmethod
    def _translate(query: str) -> str:
        q = query.strip().rstrip(";")
        q = re.sub(r"\)\s*ENGINE=.*\Z", ")", q, flags=re.S)
        q = re.sub(r"^INSERT IGNORE", "INSERT OR IGNORE", q)
        m = re.match(
            r"ALTER TABLE (\w+) ADD UNIQUE KEY (\w+) \(([^)]*)\)\Z", q, flags=re.S
        )
        if m:
            return f"CREATE UNIQUE INDEX {m[2]} ON {m[1]} ({m[3]})"
        if "ON DUPLICATE KEY UPDATE" in q:
            head, tail = q.split("ON DUPLICATE KEY UPDATE", 1)
            tail = re.sub(r"VALUES\((\w+)\)", r"excluded.\1", tail)
            q = f"{head} ON CONFLICT DO UPDATE SET {tail}"
        # MySQL interval arithmetic on the database clock (#1406).
        q = q.replace(
            "CURRENT_TIMESTAMP - INTERVAL %s SECOND",
            "datetime(DB_NOW(), '-' || %s || ' seconds')",
        )
        return q.replace("%s", "?")

    def _index_rows(self, table: str) -> list[dict[str, Any]]:
        rows = []
        for idx in self.conn.execute(f"PRAGMA index_list({table})").fetchall():
            for col in self.conn.execute(f"PRAGMA index_info({idx['name']})"):
                rows.append(
                    {
                        "index_name": idx["name"],
                        "column_name": col["name"],
                        "non_unique": 0 if idx["unique"] else 1,
                    }
                )
        return rows

    def __call__(self, query: str, params: tuple = ()):
        self.statements.append(query)
        if "information_schema.STATISTICS" in query:
            return self._index_rows(params[0])
        cursor = self.conn.execute(self._translate(query), tuple(params))
        if query.strip().upper().startswith("SELECT"):
            return [dict(r) for r in cursor.fetchall()]
        self.conn.commit()
        return cursor.rowcount

    def many(self, query: str, params_list: list) -> int:
        self.statements.append(query)
        cursor = self.conn.executemany(self._translate(query), params_list)
        self.conn.commit()
        return cursor.rowcount

    def rows(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def mark_fetched(
        self,
        table: str,
        symbol: str,
        periods: tuple[str, ...],
        requested: int,
        returned: int,
        fetched_at: str | None = None,
    ) -> None:
        """Record a past fetch in ``fmp_statement_fetch_state`` (#1406)."""
        from openbb_fmp_cached.utils import durable_cache

        self.conn.executescript(self._translate(durable_cache._FETCH_STATE_DDL))
        self.conn.execute(
            "INSERT OR REPLACE INTO fmp_statement_fetch_state "
            "(table_name, symbol, segment, requested, returned, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))",
            (table, symbol, ",".join(periods), requested, returned, fetched_at),
        )
        self.conn.commit()

    def age_fetches(self, fetched_at: str) -> None:
        """Move every recorded fetch (and row stamp) back to ``fetched_at``."""
        self.conn.execute(
            "UPDATE fmp_statement_fetch_state SET fetched_at = ?", (fetched_at,)
        )
        self.conn.commit()

    def transaction(self, steps: list[tuple[str, list[tuple]]]) -> None:
        """Stand-in for ``database.run_in_transaction``: all steps or none."""
        try:
            for sql, params_list in steps:
                self.statements.append(sql)
                if params_list:
                    self.conn.executemany(self._translate(sql), params_list)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise


@pytest.fixture
def mysqlish_seam():
    """A fresh in-memory SQLite double for ``execute_query`` / ``execute_many``.

    Accepts the MySQL dialect the provider emits (``ON DUPLICATE KEY UPDATE
    c = VALUES(c)``, ``INSERT IGNORE``, ``ALTER TABLE .. ADD UNIQUE KEY``,
    ``information_schema.STATISTICS``, ``JSON_UNQUOTE``). No MySQL is used.
    """
    seam = MySqlishSeam()
    yield seam
    seam.conn.close()


def _load_record_guard():
    """Load ``_record_guard`` by file path (works under any rootdir/import mode).

    A relative import fails when pytest imports this conftest as a top-level
    module (no usable ``tests`` package, e.g. explicit paths from the repo root).
    """
    name = "_fmp_cached_record_guard"
    loaded = sys.modules.get(name)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parent / "_record_guard.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _record_http_fail_fast(request):
    """A ``record_http`` test replays its cassette or fails; it never goes live (#1469).

    Fails before the test body when pytest-recorder is not installed (the
    ``record_http`` fixture would be missing and the test would hit live FMP
    with the fake key) or the cassette file is absent, and blocks non-loopback
    sockets so a request that escapes vcr raises instead of reaching the
    network. ``--record http|all`` is the deliberate re-record path and is exempt.
    """
    guard = _load_record_guard()

    if request.node.get_closest_marker("record_http") is None:
        yield
        return
    if guard.is_recording(request.config.getoption("--record", default=None)):
        yield
        return
    if "record_http" not in request.fixturenames:
        pytest.fail(
            "pytest-recorder is not installed: this record_http test would hit "
            "live FMP. Install pytest-recorder, vcrpy and time-machine.",
            pytrace=False,
        )
    try:
        guard.require_cassette(Path(str(request.node.fspath)), request.node.name)
    except guard.MissingCassetteError as exc:
        pytest.fail(str(exc), pytrace=False)
    with guard.network_blocked():
        yield
