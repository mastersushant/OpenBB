"""Shared test setup for portfolio_utils (#1344).

``run_position_history_warm`` now takes the per-target fmp-sync lock. Keep every
test's lock/state files under ``tmp_path`` instead of the operator's real
``%LOCALAPPDATA%\\OpenBB\\fmp-sync`` root.
"""

import pytest


@pytest.fixture(autouse=True)
def _isolated_fmp_sync_state_root(monkeypatch, tmp_path):
    monkeypatch.setenv("FMP_SYNC_STATE_ROOT", str(tmp_path / "fmp-sync-state"))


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
