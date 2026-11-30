"""Legacy numbers are bit-identical to origin/portfolio's code (#1357, D6).

``fixtures/legacy_golden_1357.json`` was captured by running
``legacy_scenarios_1357.capture`` against origin/portfolio (f7ce26ccc), before
#1357 routed sweep / validate / tearsheet / reconcile to the nautilus backend.
The legacy default must reproduce every float exactly (``float.hex``) and
carry no experiment summary.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

def _load_sibling(name: str):
    """Load a sibling test module by path (no ``tests`` package; see #74)."""
    path = Path(__file__).with_name(f"{name}.py")
    key = f"_backtest_unit_{name}"
    mod = sys.modules.get(key)
    if mod is None:
        spec = importlib.util.spec_from_file_location(key, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        spec.loader.exec_module(mod)
    return mod


scenarios = _load_sibling("legacy_scenarios_1357")

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "legacy_golden_1357.json").read_text("utf-8")
)
KEYS = sorted(k for k in GOLDEN if not k.startswith("_"))


@pytest.fixture(scope="module", name="captured")
def captured_fixture():
    return scenarios.capture()


def test_golden_was_captured_from_origin_portfolio():
    assert GOLDEN["_source"].startswith("origin/portfolio")
    assert KEYS == [
        "reconcile",
        "sweep",
        "tearsheet_auto",
        "tearsheet_event",
        "validate_cpcv",
        "validate_wfo",
    ]


@pytest.mark.parametrize("key", KEYS)
def test_legacy_numbers_unchanged(captured, key):
    got = dict(captured[key])
    want = dict(GOLDEN[key])
    # Fields added by #1357 are additive; legacy leaves them at their defaults.
    for extra, default in (
        ("experiment", None),
        ("dsr_undefined_reason", None),
        ("diagnostic_only", False),
        ("modeled_differences", []),
    ):
        if extra in got and extra not in want:
            assert got.pop(extra) == default, extra
    # #1358 records the policy-selected backend on every result (additive).
    selection = got.pop("backend_selection")
    assert selection["backend"] == "legacy"
    assert selection["source"] == "default"
    assert got == want
