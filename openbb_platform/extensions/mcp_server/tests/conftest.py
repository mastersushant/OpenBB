"""Shared test setup for openbb_mcp_server (#1405)."""

import importlib.util
import sys
from pathlib import Path

import pytest

# Use this checkout's fmp_cached provider (it carries the DB test guard), not
# whichever checkout the shared venv's editable install points at.
_PROVIDER = Path(__file__).resolve().parents[3] / "providers" / "fmp_cached"
if _PROVIDER.is_dir() and str(_PROVIDER) not in sys.path:
    sys.path.insert(0, str(_PROVIDER))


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
