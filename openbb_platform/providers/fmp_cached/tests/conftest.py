"""Pytest configuration for FMP Cached provider tests."""

import asyncio
import re
import sqlite3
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


def pytest_collection_modifyitems(config, items):
    """Modify test collection to add markers automatically."""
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
    """Set up test database once for the entire test session."""
    import os

    from openbb_fmp_cached.utils.database import init_database

    # Force test database
    os.environ["FMP_CACHE_TEST_MODE"] = "true"
    os.environ["MYSQL_DATABASE"] = "openbb_fmp_cache_test"

    # Initialize database and tables
    init_database()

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
