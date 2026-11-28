"""Consumer cutover / rollback matrix for the backend policy (#1358, HFP-P18).

Synthetic data only. The packaged policy is pinned by sha256: a cutover or a
rollback is a reviewed change to ``cutover_policy.json`` that must also update
``POLICY_SHA256`` here. Alternative policies are written to ``tmp_path`` and
loaded through the real loader (no hand-built policy objects).
"""

# pylint: disable=protected-access,redefined-outer-name

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("openbb_nautilus_worker")

from openbb_backtest import cutover, settings  # noqa: E402
from openbb_backtest.errors import CutoverPolicyError  # noqa: E402
from openbb_backtest.models import RunProvenance  # noqa: E402
from openbb_backtest.routers import (  # noqa: E402
    run_router as rr,
    validate_router as vr,
)

from .test_backend_selection import _config, _Feed  # noqa: E402

POLICY_SHA256 = "7d5337f9538867ed74984cbfa3c1d077dd3471b5c6efe5f0dba812fe0995c32b"
PACKAGED = json.loads(cutover.POLICY_PATH.read_text("utf-8"))
ENTRIES = [(e["consumer"], e["capability"]) for e in PACKAGED["entries"]]


def _policy(tmp_path: Path, **changes: dict) -> Path:
    """Packaged policy with per-``consumer/capability`` field changes."""
    doc = json.loads(json.dumps(PACKAGED))
    for entry in doc["entries"]:
        entry.update(changes.get(f"{entry['consumer']}/{entry['capability']}", {}))
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(doc), "utf-8")
    return path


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


# ---- the reviewed policy itself (T01 qualification state) -----------------


def test_packaged_policy_is_pinned_and_nothing_is_qualified_yet():
    policy, sha = cutover.active_policy()
    assert sha == POLICY_SHA256, "policy changed: review it, then update the pin"
    assert {e.default for e in policy.entries} == {"legacy"}
    assert not [e for e in policy.entries if e.qualified or e.rollback]


def test_packaged_policy_covers_the_inventory():
    assert set(ENTRIES) == {
        ("backtest.run", "run"),
        ("backtest.sweep", "sweep"),
        ("backtest.validate", "validate"),
        ("backtest.tearsheet", "tearsheet"),
        ("backtest.reconcile", "reconcile"),
        ("story.backtest", "run"),
        ("techtrade.validate_plan", "validate"),
        ("techtrade.tune", "validate"),
        ("story.paper.techtrade", "paper_fill"),
        ("story.paper.portfolio", "paper_fill"),
    }


@pytest.mark.parametrize("consumer,capability", ENTRIES)
def test_default_is_legacy_and_recorded_for_every_consumer(consumer, capability):
    sel = cutover.decide(consumer, capability, None, "default")
    assert (sel.backend, sel.source) == ("legacy", "default")
    assert (sel.consumer, sel.capability) == (consumer, capability)
    assert sel.policy_sha256 == POLICY_SHA256


@pytest.mark.parametrize(
    "consumer,capability",
    [e for e in ENTRIES if e[0].startswith(("techtrade.", "story.paper."))],
)
def test_unavailable_capabilities_refuse_nautilus(consumer, capability):
    with pytest.raises(CutoverPolicyError) as err:
        cutover.decide(consumer, capability, "nautilus", "config")
    assert err.value.reason == "capability_unavailable"


@pytest.mark.parametrize(
    "change,needle",
    [
        ({"qualified": True}, "qualified needs recorded evidence"),
        ({"default": "nautilus"}, "default nautilus needs qualified evidence"),
        (
            {
                "default": "nautilus",
                "qualified": True,
                "evidence": ["x"],
                "rollback": True,
            },
            "rolled-back capability defaults to legacy",
        ),
        ({"surprise": 1}, "Extra inputs"),
    ],
)
def test_invalid_policy_fails_closed(tmp_path, change, needle):
    path = _policy(tmp_path, **{"backtest.run/run": change})
    with pytest.raises(CutoverPolicyError) as err:
        cutover.load_policy(path)
    assert err.value.reason == "policy_invalid"
    assert needle in str(err.value)


def test_paper_capability_cannot_be_opened_to_nautilus(tmp_path):
    path = _policy(
        tmp_path, **{"story.paper.portfolio/paper_fill": {"nautilus": "opt_in"}}
    )
    with pytest.raises(CutoverPolicyError, match="separate approved scope"):
        cutover.load_policy(path)


def test_duplicate_entries_fail_closed(tmp_path):
    doc = json.loads(json.dumps(PACKAGED))
    doc["entries"].append(doc["entries"][0])
    path = tmp_path / "dup.json"
    path.write_text(json.dumps(doc), "utf-8")
    with pytest.raises(CutoverPolicyError, match="duplicate"):
        cutover.load_policy(path)


def test_unknown_consumer_fails_closed():
    with pytest.raises(CutoverPolicyError) as err:
        cutover.decide("someone.else", "run", None, "default")
    assert err.value.reason == "unknown_consumer"


def test_environment_cannot_flip_the_default(monkeypatch):
    monkeypatch.setattr(settings.DEFAULT_SETTINGS, "default_backend", "nautilus")
    with pytest.raises(CutoverPolicyError) as err:
        cutover.decide("backtest.run", "run", None, "default")
    assert err.value.reason == "unreviewed_default_override"


def test_consumer_scope_outermost_wins():
    assert cutover.current_consumer() is None
    with cutover.consumer_scope("techtrade.tune"):
        with cutover.consumer_scope("techtrade.validate_plan"):
            assert cutover.current_consumer() == "techtrade.tune"
    assert cutover.current_consumer() is None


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
