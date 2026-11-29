"""Shared fixtures for openbb_fmp_cached_mcp tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# Import the fmp_cached provider from this checkout, not whichever checkout the
# shared venv's editable install points at (its prune allowlist is under test).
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
