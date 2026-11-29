"""Shared test setup for portfolio_utils (#1344).

``run_position_history_warm`` now takes the per-target fmp-sync lock. Keep every
test's lock/state files under ``tmp_path`` instead of the operator's real
``%LOCALAPPDATA%\\OpenBB\\fmp-sync`` root.
"""

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_fmp_sync_state_root(monkeypatch, tmp_path):
    monkeypatch.setenv("FMP_SYNC_STATE_ROOT", str(tmp_path / "fmp-sync-state"))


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
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the test DB guard from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pytest_configure(config):  # noqa: ARG001
    """Refuse real MySQL connections from collection onward (#1405)."""
    if importlib.util.find_spec("pymysql") is None:
        return  # no MySQL client installed: nothing can connect
    _load_db_guard().install_db_guard()
