"""Shared fixtures for openbb_fmp_cached_mcp tests."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

# Import the fmp_cached provider from this checkout, not whichever checkout the
# shared venv's editable install points at (its prune allowlist is under test).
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


HOSTED = Path(__file__).parent / "fixtures" / "hosted"
SNAPSHOT = "2026-11-24"


def load_hosted(name: str):
    return json.loads((HOSTED / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def hosted_inventory() -> dict:
    return load_hosted(f"inventory-{SNAPSHOT}.json")


@pytest.fixture(scope="session")
def hosted_paths() -> dict:
    return load_hosted(f"paths-{SNAPSHOT}.json")


@pytest.fixture(scope="session")
def hosted_errors() -> list[dict]:
    return load_hosted(f"errors-{SNAPSHOT}.json")["cases"]


def pytest_addoption(parser):
    """CLAUDE.md FMP-tier rule: plan-limited live tests need --run-plan-limited."""
    parser.addoption(
        "--run-plan-limited",
        action="store_true",
        default=False,
        help="run live tests for endpoints our FMP plan may not cover",
    )


def pytest_collection_modifyitems(config, items):
    """Skip ``plan_limited`` tests unless --run-plan-limited is given."""
    if config.getoption("--run-plan-limited"):
        return
    skip = pytest.mark.skip(reason="plan_limited: run with --run-plan-limited")
    for item in items:
        if "plan_limited" in item.keywords:
            item.add_marker(skip)
