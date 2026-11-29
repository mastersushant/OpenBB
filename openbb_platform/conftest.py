"""Root configuration for pytest."""

# flake8: noqa: S101
# pylint: disable=unused-argument,unused-import

import importlib.util
import os
from pathlib import Path

import pytest  # noqa: F401

ROOT_DIR = Path(__file__).parent


def _install_fmp_cached_db_guard():
    """Refuse real MySQL connections in every suite (#1405).

    Loads the dependency-free guard by file path, so it works with any
    ``sys.path`` or a stale editable install. Idempotent with the per-suite
    fixtures; only a missing pymysql skips it.
    """
    if importlib.util.find_spec("pymysql") is None:
        return
    path = ROOT_DIR / "providers" / "fmp_cached" / "openbb_fmp_cached" / "testing.py"
    spec = importlib.util.spec_from_file_location("_fmp_cached_db_guard_root", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the test DB guard from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.install_db_guard()


def pytest_configure():
    """Set environment variables for testing and guard the MySQL client."""
    os.environ["OPENBB_AUTO_BUILD"] = "true"
    _install_fmp_cached_db_guard()


def pytest_collection_modifyitems(config, items):
    """Modify test collection to ensure cleanup-dependent tests run first."""
    # Find tests that should run early (checking clean state)
    early_tests: list = []
    other_tests: list = []

    for item in items:
        # Tests that check repository state should run first
        if (
            "repository_state" in item.name.lower()
            or "extension_map" in item.name.lower()
            or "test_logging_service" in item.name.lower()
            or item.get_closest_marker("order")
        ):
            early_tests.append(item)
        else:
            other_tests.append(item)

    # Sort early tests by their order marker if present
    early_tests.sort(
        key=lambda x: (
            getattr(x.get_closest_marker("order"), "args", [999])[0]
            if x.get_closest_marker("order")
            else 999
        )
    )

    # Reorder: early tests first, then others
    items[:] = early_tests + other_tests
