"""#1428: replay edge cases (reused journal, empty journal, error position)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from openbb_techtrade.engine.replay import replay_plans

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_replay_scan_determinism import _scan_plan  # noqa: E402


def _ev(event_type, payload, session_id="s"):
    return json.dumps(
        {
            "schema_version": 1,
            "ts": "2024-01-12T00:00:00+00:00",
            "session_id": session_id,
            "event_type": event_type,
            "payload": payload,
        }
    )


def _file(tmp_path, lines):
    base = tmp_path / "home" / ".openbb_platform" / "journals"
    base.mkdir(parents=True)
    (base / "j.ndjson").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return base


def test_reused_journal_replays_last_run_only(tmp_path):
    sig = _scan_plan("Health Care").signal.model_dump(mode="json")
    pid = "Health Care:AAA"
    run = lambda sid: [  # noqa: E731
        _ev("signal_ranked", {"plan_id": pid, "signal": sig}, sid),
        _ev("scan_completed", {"plan_ids": [pid]}, sid),
    ]
    base = _file(tmp_path, run("run1") + run("run2"))
    assert replay_plans("j.ndjson", base_dir=base) == []  # no sized/rec: not built


def test_reused_journal_does_not_raise_duplicate(tmp_path):
    sig = _scan_plan("Health Care").signal.model_dump(mode="json")
    pid = "Health Care:AAA"
    lines = []
    for sid in ("run1", "run2"):
        lines.append(_ev("signal_ranked", {"plan_id": pid, "signal": sig}, sid))
    base = _file(tmp_path, lines)
    # Both runs share a plan id; the last run alone is replayed, no error.
    assert replay_plans("j.ndjson", base_dir=base) == []


def test_earlier_run_state_does_not_leak_into_last_run(tmp_path):
    sig = _scan_plan("Health Care").signal.model_dump(mode="json")
    pid = "Health Care:AAA"
    lines = [
        _ev("signal_ranked", {"plan_id": pid, "signal": sig}, "run1"),
        _ev("scan_completed", {"plan_ids": [pid, "nope:ZZZ"]}, "run1"),
        _ev("scan_completed", {"plan_ids": []}, "run2"),
    ]
    base = _file(tmp_path, lines)
    assert replay_plans("j.ndjson", base_dir=base) == []


def test_zero_signal_plan_journal_returns_empty_list(tmp_path):
    base = _file(tmp_path, [_ev("session_start", {})])
    assert replay_plans("j.ndjson", base_dir=base) == []


def test_empty_journal_has_distinct_message(tmp_path):
    base = _file(tmp_path, [""])
    with pytest.raises(ValueError) as err:
        replay_plans("j.ndjson", base_dir=base)
    assert str(err.value) == "journal contains no events"


def test_unknown_plan_error_reports_offending_event_position(tmp_path):
    sig = _scan_plan("Health Care").signal.model_dump(mode="json")
    pid = "Health Care:AAA"
    base = _file(
        tmp_path,
        [
            _ev("signal_ranked", {"plan_id": pid, "signal": sig}),
            _ev("scan_completed", {"plan_ids": [pid, "nope:ZZZ"]}),  # position 2
            _ev("session_end", {}),
            _ev("session_end", {}),
        ],
    )
    with pytest.raises(ValueError) as err:
        replay_plans("j.ndjson", base_dir=base)
    assert str(err.value) == "malformed journal event at position 2"
