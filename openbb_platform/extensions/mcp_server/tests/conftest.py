"""Shared test setup for openbb_mcp_server (#1405)."""

import sys
from pathlib import Path

import pytest

# Use this checkout's fmp_cached provider (it carries the DB test guard), not
# whichever checkout the shared venv's editable install points at.
_PROVIDER = Path(__file__).resolve().parents[3] / "providers" / "fmp_cached"
if _PROVIDER.is_dir() and str(_PROVIDER) not in sys.path:
    sys.path.insert(0, str(_PROVIDER))


@pytest.fixture(scope="session", autouse=True)
def _no_real_mysql():
    """Refuse real MySQL connections unless FMP_CACHED_TESTS_ALLOW_REAL_DB=1 (#1405)."""
    try:
        from openbb_fmp_cached.testing import install_db_guard  # noqa: PLC0415
    except ImportError:  # provider not installed: nothing can reach its DB
        yield
        return
    restore = install_db_guard()
    yield
    restore()
