"""#157 part B: replaying a scan journal reproduces the scan's TradePlan list exactly."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from openbb_techtrade.engine import plan_router
from openbb_techtrade.engine.journaling import journal_context
from openbb_techtrade.engine.replay import replay_plans, resolve_replay_path
from openbb_techtrade.engine.scan import _rank_key
from openbb_techtrade.engine.seams import inject_seams

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
from test_journal_events import _bars, _candidates, _levels, _signals  # noqa: E402


def _scan():
    with inject_seams(
        candidate_fetcher=_candidates,
        signal_fetcher=_signals,
        level_fetcher=_levels,
        bars=_bars(),
    ):
        return plan_router.scan(as_of="2024-01-12").results


def _dump(plans):
    return [p.model_dump(mode="json") for p in plans]


def test_replay_equals_scan(tmp_path):
    base = tmp_path / "journals"
    with journal_context("scan.ndjson", base_dir=base):
        scanned = _scan()
    replayed = sorted(replay_plans("scan.ndjson", base_dir=base), key=_rank_key)
    assert scanned and scanned[0].simulated_fills
    assert replayed == scanned
    assert _dump(replayed) == _dump(scanned)


def test_replay_command_and_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    with journal_context("c.jsonl"):
        scanned = _scan()
    assert sorted(plan_router.replay("c.jsonl").results, key=_rank_key) == scanned
    for bad in ("../c.jsonl", "c.txt", "missing.ndjson", str(tmp_path / "c.jsonl")):
        with pytest.raises((ValueError, FileNotFoundError)):
            plan_router.replay(bad)


def test_replay_rejects_symlink_escape(tmp_path):
    base = tmp_path / "journals"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.ndjson").write_text("")
    try:
        (base / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError):
        resolve_replay_path("link/x.ndjson", base)
