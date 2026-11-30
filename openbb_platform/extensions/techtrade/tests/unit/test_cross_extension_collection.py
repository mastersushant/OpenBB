"""Regression for #74: sibling extensions' test trees must collect in one session.

Historically ``techtrade/tests/__init__.py`` and ``backtest/tests/__init__.py`` both
made a ``tests.unit`` package, so a combined run died with
``ModuleNotFoundError: No module named 'tests.unit'`` / ``ImportError: cannot import
name ... from 'tests.unit'`` (and fmp_trading + portfolio_intel collided on
``tests.unit.conftest``). Collection is checked in a subprocess so a failure is
reported here instead of aborting the outer session.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_EXT = Path(__file__).resolve().parents[3]
_REPO = _EXT.parents[1]

_TARGETS = [
    "techtrade/tests/unit/test_models.py",
    "backtest/tests/unit/test_cutover.py",
    "backtest/tests/unit/test_legacy_golden_1357.py",
    "fmp_trading/tests/unit/test_agent_cost_caps.py",
    "portfolio_intel/tests/unit/test_xray.py",
]


def test_sibling_extension_unit_suites_collect_together():
    paths = [str(_EXT / t) for t in _TARGETS]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_EXT / e) for e in ("techtrade", "backtest", "fmp_trading", "portfolio_intel")]
        + [str(_REPO / "openbb_platform" / "core"), env.get("PYTHONPATH", "")]
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", "not integration", *paths],
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=env,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-3000:]
    assert "error" not in proc.stdout.splitlines()[-1].lower(), out[-3000:]
