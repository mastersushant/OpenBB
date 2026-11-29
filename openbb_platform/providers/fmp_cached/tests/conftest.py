"""Pytest configuration for FMP Cached provider tests."""

import asyncio
import os
import importlib.util
import sys
from pathlib import Path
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
