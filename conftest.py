"""Repo-root pytest hook (#1405): refuse real MySQL connections in every suite.

``openbb_platform/conftest.py`` already installs the guard for suites under
``openbb_platform/``; this covers the rest (``Analysis/tests`` and friends) by
reusing the same by-path loader. Installing twice is harmless.
"""

import importlib.util
from pathlib import Path


def pytest_configure(config):  # noqa: ARG001
    """Install the MySQL test guard."""
    path = Path(__file__).resolve().parent / "openbb_platform" / "conftest.py"
    spec = importlib.util.spec_from_file_location(
        "_openbb_platform_root_conftest", path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._install_fmp_cached_db_guard()  # noqa: SLF001
