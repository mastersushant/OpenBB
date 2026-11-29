"""Consumer cutover / rollback matrix for the backend policy (#1358, HFP-P18).

Needs the Nautilus worker (module-level skip). The policy pin and validation
tests live in ``test_cutover_policy.py`` and are never skipped. Synthetic data
only; alternative policies are loaded through the real loader.
"""

# pylint: disable=protected-access,redefined-outer-name

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("openbb_nautilus_worker")

from openbb_backtest import cutover  # noqa: E402
from openbb_backtest.errors import CutoverPolicyError  # noqa: E402
from openbb_backtest.models import RunProvenance  # noqa: E402
from openbb_backtest.routers import (  # noqa: E402
    run_router as rr,
    validate_router as vr,
)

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


_config = _load_sibling("test_backend_selection")._config
_Feed = _load_sibling("test_backend_selection")._Feed
_policy = _load_sibling("test_cutover_policy")._policy


@pytest.fixture
def use_policy(monkeypatch, tmp_path):
    """Install a modified policy (through the real loader) for one test."""

    def _install(**changes):
        loaded = cutover.load_policy(_policy(tmp_path, **changes))
        monkeypatch.setattr(cutover, "active_policy", lambda: loaded)
        return loaded

    return _install


@pytest.fixture
def spies(monkeypatch):
    """Count legacy and nautilus runs; the real legacy engine runs on _Feed."""
    calls = {"legacy": 0, "nautilus": 0}
    real_legacy = rr._run_legacy

    def legacy(*args, **kwargs):
        calls["legacy"] += 1
        return real_legacy(*args, **kwargs)

    def nautilus(config, *, strategy_params, backend_source, options):
        calls["nautilus"] += 1
        result = real_legacy(
            config.model_copy(update={"backend": None}),
            engine="event",
            strategy_params=strategy_params,
            provider=None,
            feed=_Feed(),
        )
        provenance = RunProvenance(
            backend="nautilus",
            backend_source=backend_source,
            engine="nautilus",
            strategy_review="reviewed",
        )
        return result.model_copy(update={"provenance": provenance})

    from openbb_backtest.adapters.nautilus import backend

    monkeypatch.setattr(rr, "_build_feed", lambda config, provider: _Feed())
    monkeypatch.setattr(rr, "_run_legacy", legacy)
    monkeypatch.setattr(backend, "run", nautilus)
    return calls


def _run(**kw):
    config = kw.pop("config", None) or _config()
    return asyncio.run(
        rr.run(config, strategy_params={"symbols": list(config.universe)}, **kw)
    ).results


# ---- routed consumers: record, cut over, roll back -----------------------


def test_run_records_policy_selection(spies):
    result = _run()
    sel = result.provenance.selection
    assert (sel.backend, sel.source, sel.consumer) == (
        "legacy",
        "default",
        "backtest.run",
    )
    assert spies == {"legacy": 1, "nautilus": 0}


def test_qualified_capability_defaults_to_nautilus(use_policy, spies):
    use_policy(
        **{
            "backtest.run/run": {
                "default": "nautilus",
                "qualified": True,
                "evidence": ["synthetic-evidence-ref"],
            }
        }
    )
    result = _run()
    assert result.provenance.backend == "nautilus"
    assert result.provenance.selection.source == "default"
    assert spies == {"legacy": 0, "nautilus": 1}
    # Only that consumer moved: story.backtest keeps its legacy default.
    with cutover.consumer_scope("story.backtest"):
        assert _run().provenance.selection.backend == "legacy"
    assert spies == {"legacy": 1, "nautilus": 1}


def test_rollback_refuses_nautilus_and_never_runs_legacy_instead(use_policy, spies):
    use_policy(**{"backtest.run/run": {"rollback": True}})
    with pytest.raises(CutoverPolicyError) as err:
        _run(backend="nautilus")
    assert err.value.reason == "capability_rolled_back"
    assert spies == {"legacy": 0, "nautilus": 0}
    result = _run()
    assert result.provenance.selection.rollback is True
    assert result.provenance.backend == "legacy"
    assert spies == {"legacy": 1, "nautilus": 0}


def test_rollback_is_per_capability(use_policy, spies):
    use_policy(**{"backtest.run/run": {"rollback": True}})
    with cutover.consumer_scope("story.backtest"):
        result = _run(backend="nautilus")
    assert result.provenance.backend == "nautilus"
    assert result.provenance.selection.consumer == "story.backtest"


def test_techtrade_consumer_cannot_reach_nautilus_validate(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("nautilus validate must not run")

    monkeypatch.setattr(vr, "_validate_nautilus", boom)
    monkeypatch.setattr(vr, "_engine_for", boom)
    config = _config(backend="nautilus")
    with cutover.consumer_scope("techtrade.validate_plan"):
        with pytest.raises(CutoverPolicyError) as err:
            asyncio.run(vr.validate(config))
    assert err.value.reason == "capability_unavailable"


def test_rolled_back_tearsheet_refuses_before_any_engine(use_policy, monkeypatch):
    use_policy(**{"backtest.tearsheet/tearsheet": {"rollback": True}})

    def boom(*args, **kwargs):
        raise AssertionError("no engine may run")

    monkeypatch.setattr(vr, "_tearsheet_nautilus", boom)
    monkeypatch.setattr(vr, "_engine_for", boom)
    with pytest.raises(CutoverPolicyError) as err:
        asyncio.run(vr.tearsheet(_config(backend="nautilus")))
    assert err.value.reason == "capability_rolled_back"


def test_rolled_back_entry_with_qualified_nautilus_default(use_policy, spies):
    """Only rollback=true on a cut-over entry: that consumer goes legacy."""
    qualified = {
        "default": "nautilus",
        "qualified": True,
        "evidence": ["synthetic-evidence-ref"],
    }
    use_policy(
        **{
            "backtest.run/run": {**qualified, "rollback": True},
            "story.backtest/run": qualified,
        }
    )
    result = _run()
    assert result.provenance.backend == "legacy"
    assert result.provenance.selection.rollback is True
    assert spies == {"legacy": 1, "nautilus": 0}
    with pytest.raises(CutoverPolicyError) as err:
        _run(backend="nautilus")
    assert err.value.reason == "capability_rolled_back"
    assert spies == {"legacy": 1, "nautilus": 0}
    with cutover.consumer_scope("story.backtest"):
        other = _run()
    assert other.provenance.backend == "nautilus"
    assert spies == {"legacy": 1, "nautilus": 1}
