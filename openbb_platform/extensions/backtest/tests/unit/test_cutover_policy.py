"""Reviewed cutover policy: pin, validation and loading (#1358, HFP-P18).

Synthetic data only and deliberately independent of the Nautilus worker, so
these tests are never skipped. The packaged policy is pinned by sha256: a
cutover or a rollback is a reviewed change to ``cutover_policy.json`` that must
also update ``POLICY_SHA256`` here. Alternative policies are written to
``tmp_path`` and loaded through the real loader.
"""

# pylint: disable=protected-access

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from openbb_backtest import cutover, settings
from openbb_backtest.errors import CutoverPolicyError

POLICY_SHA256 = "c3bdf14335aa32893edcef5260815672f03844bfd959fb5c371cbad03961ac3a"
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
            {"default": "nautilus", "qualified": True, "evidence": ["x"]},
            None,
        ),
        ({"surprise": 1}, "Extra inputs"),
    ],
)
def test_invalid_policy_fails_closed(tmp_path, change, needle):
    path = _policy(tmp_path, **{"backtest.run/run": change})
    if needle is None:
        # qualified + evidence + opt_in is a valid cut-over entry.
        policy, _ = cutover.load_policy(path)
        assert policy.entry("backtest.run", "run").default == "nautilus"
        return
    with pytest.raises(CutoverPolicyError) as err:
        cutover.load_policy(path)
    assert err.value.reason == "policy_invalid"
    assert needle in str(err.value)


def test_default_nautilus_still_needs_opt_in(tmp_path):
    path = _policy(
        tmp_path,
        **{
            "techtrade.tune/validate": {
                "default": "nautilus",
                "qualified": True,
                "evidence": ["x"],
            }
        },
    )
    with pytest.raises(CutoverPolicyError, match="nautilus unavailable"):
        cutover.load_policy(path)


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


def test_rollback_alone_on_a_qualified_default_is_valid_and_isolated(
    tmp_path, monkeypatch
):
    """Setting only rollback=true (as documented) must not invalidate the file."""
    path = _policy(
        tmp_path,
        **{
            "backtest.run/run": {
                "default": "nautilus",
                "qualified": True,
                "evidence": ["synthetic-evidence-ref"],
                "rollback": True,
            }
        },
    )
    loaded = cutover.load_policy(path)
    monkeypatch.setattr(cutover, "active_policy", lambda: loaded)
    sel = cutover.decide("backtest.run", "run", None, "default")
    assert (sel.backend, sel.rollback) == ("legacy", True)
    with pytest.raises(CutoverPolicyError) as err:
        cutover.decide("backtest.run", "run", "nautilus", "config")
    assert err.value.reason == "capability_rolled_back"
    for consumer, capability in ENTRIES:
        if (consumer, capability) != ("backtest.run", "run"):
            other = cutover.decide(consumer, capability, None, "default")
            assert (other.backend, other.rollback) == ("legacy", False)


def test_unreadable_policy_error_leaks_no_directory(tmp_path):
    missing = tmp_path / "nested" / "absent_policy.json"
    with pytest.raises(CutoverPolicyError) as err:
        cutover.load_policy(missing)
    text = str(err.value)
    assert err.value.reason == "policy_invalid"
    assert "absent_policy.json" in text
    assert str(tmp_path) not in text
    assert "nested" not in text
    assert "/" not in text and "\\" not in text


def test_active_policy_rereads_an_edited_file(tmp_path, monkeypatch):
    """A rollback edit takes effect on the next decision, no restart."""
    path = _policy(tmp_path)
    monkeypatch.setattr(cutover, "POLICY_PATH", path)
    first = cutover.decide("backtest.run", "run", None, "default")
    assert first.rollback is False
    path.write_text(
        _policy(tmp_path, **{"backtest.run/run": {"rollback": True}}).read_text("utf-8")
        + "\n",
        "utf-8",
    )
    second = cutover.decide("backtest.run", "run", None, "default")
    assert second.rollback is True
    assert second.policy_sha256 != first.policy_sha256
    assert cutover.active_policy()[1] == second.policy_sha256
    with pytest.raises(CutoverPolicyError) as err:
        cutover.decide("backtest.run", "run", "nautilus", "config")
    assert err.value.reason == "capability_rolled_back"


def test_active_policy_uses_cache_while_file_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(cutover, "POLICY_PATH", _policy(tmp_path))
    assert cutover.active_policy()[0] is cutover.active_policy()[0]


_PAPER_ROOTS = (
    "techtrade/openbb_techtrade/execution",
    "techtrade/openbb_techtrade/engine",
    "portfolio_intel/openbb_portfolio_intel/paper",
    "portfolio_intel/openbb_portfolio_intel/routers/paper_alerts_router.py",
)
_FORBIDDEN = (
    "openbb_backtest.adapters.nautilus",
    "openbb_backtest.cutover",
    "openbb_nautilus_worker",
)


def _imported_names(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def test_no_paper_code_path_imports_the_nautilus_adapter_or_cutover():
    """Keeps the declarative ``story.paper.*`` ``unavailable`` entries truthful."""
    root = Path(__file__).resolve().parents[3]
    files: list[Path] = []
    for rel in _PAPER_ROOTS:
        target = root / rel
        files.extend([target] if target.is_file() else sorted(target.rglob("*.py")))
    adapters = root / "mcp_server/openbb_mcp_server/story_adapters"
    files.extend(sorted(adapters.glob("paper*.py")))
    assert len(files) > 5, "paper modules not found; update the scan roots"
    offenders = [
        f"{file.name}: {name}"
        for file in files
        for name in _imported_names(ast.parse(file.read_text("utf-8")))
        if name.startswith(_FORBIDDEN)
    ]
    assert not offenders, offenders
