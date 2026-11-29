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
