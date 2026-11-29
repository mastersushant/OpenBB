"""Shared test setup for openbb_mcp_server (#1405)."""

import importlib.util
from pathlib import Path

import pytest


def _load_db_guard():
    """Load the dependency-free DB guard by path (works with any sys.path)."""
    path = (
        Path(__file__).resolve().parents[3]
        / "providers"
        / "fmp_cached"
        / "openbb_fmp_cached"
        / "testing.py"
    )
    spec = importlib.util.spec_from_file_location("_fmp_cached_db_guard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session", autouse=True)
def _no_real_mysql():
    """Refuse real MySQL connections unless FMP_CACHED_TESTS_ALLOW_REAL_DB=1 (#1405)."""
    if importlib.util.find_spec("pymysql") is None:
        yield  # no MySQL client installed: nothing can connect
        return
    restore = _load_db_guard().install_db_guard()
    yield
    restore()
