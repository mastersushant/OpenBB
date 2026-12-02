"""Pytest config: make ``openbb_backtest`` importable from source pre-install.

Until the extension is installed editable, add the package root to ``sys.path``
so unit tests run against the source tree.
"""

import os
import re
import sys

_PKG_ROOT = os.path.dirname(__file__)
if _PKG_ROOT not in sys.path:
    sys.path.insert(0, _PKG_ROOT)

# Make the examples directory importable for tests (e.g. top50_intraday_drift).
_EXAMPLES_DIR = os.path.join(_PKG_ROOT, "examples")
if _EXAMPLES_DIR not in sys.path:
    sys.path.insert(0, _EXAMPLES_DIR)


def pytest_configure(config):
    """Register the backtest test taxonomy markers (design 12, section 1)."""
    for line in (
        "integration: full-run tests over a small frozen/synthetic bundle (no network).",
        "golden: regression-locks an output against a committed golden fixture.",
        "benchmark: NFR throughput benchmarks; excluded unless selected with -m benchmark.",
    ):
        config.addinivalue_line("markers", line)


def _benchmarks_selected(config) -> bool:
    """Return True when the run explicitly opts in to the ``benchmark`` tier."""
    if os.environ.get("BACKTEST_RUN_BENCHMARKS") == "1":
        return True
    expr = config.getoption("markexpr", default="") or ""
    return re.search(r"(?<!not )benchmark", expr) is not None


def pytest_collection_modifyitems(config, items):
    """Deselect ``benchmark`` tests unless the run asks for them."""
    if _benchmarks_selected(config):
        return
    dropped = [i for i in items if i.get_closest_marker("benchmark") is not None]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = [i for i in items if i not in dropped]
