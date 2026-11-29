"""#157 part B: replaying a scan journal reproduces the scan's TradePlan list exactly."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from openbb_techtrade.engine import plan_router
from openbb_techtrade.engine.journaling import emit, journal_context, plan_scope
from openbb_techtrade.engine.replay import replay_plans, resolve_replay_path
from openbb_techtrade.engine.seams import inject_seams
from openbb_techtrade.models import Fill

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
from test_journal_events import _bars, _candidates, _levels, _signals  # noqa: E402


def _scan(**kw):
    with inject_seams(
        candidate_fetcher=_candidates,
        signal_fetcher=_signals,
        level_fetcher=_levels,
        bars=_bars(),
    ):
        return plan_router.scan(as_of="2024-01-12", **kw).results


def _many_candidates(as_of=None, calendar="XNYS", needs_ohlcv=False, **kw):
    return [
        {"symbol": s, "pct_change": 0.05, "volume": 100} for s in ("AAA", "BBB", "CCC")
    ]


_SCORES = {"AAA": 0.9, "BBB": 0.0, "CCC": 0.6}


def _mixed_signals(symbols=None, segment=None, *, preset="trend_follow", as_of=None):
    out = []
    for symbol in symbols or []:
        sig = _signals([symbol], segment)[0]
        score = _SCORES[symbol]
        direction = "flat" if score == 0 else "long"
        out.append(sig.model_copy(update={"score": score, "direction": direction}))
    return out


def test_replay_equals_scan_with_flat_plan_and_limit(tmp_path):
    base = tmp_path / "journals"
    with journal_context("mixed.ndjson", base_dir=base), inject_seams(
        candidate_fetcher=_many_candidates,
        signal_fetcher=_mixed_signals,
        level_fetcher=_levels,
        bars=_bars(),
    ):
        scanned = plan_router.scan(as_of="2024-01-12", limit=1).results
    replayed = replay_plans("mixed.ndjson", base_dir=base)
    assert [p.symbol for p in scanned] == ["AAA"]
    assert replayed == scanned  # no re-sort: flat BBB and cut CCC are not returned
    assert _dump(replayed) == _dump(scanned)


def _dump(plans):
    return [p.model_dump(mode="json") for p in plans]


def test_replay_equals_scan(tmp_path):
    base = tmp_path / "journals"
    with journal_context("scan.ndjson", base_dir=base):
        scanned = _scan()
    replayed = replay_plans("scan.ndjson", base_dir=base)
    assert scanned and scanned[0].simulated_fills
    assert replayed == scanned
    assert _dump(replayed) == _dump(scanned)


def test_replay_command_and_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    with journal_context("c.jsonl"):
        scanned = _scan()
    assert plan_router.replay("c.jsonl").results == scanned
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


def test_replay_correlates_fills_by_plan_id_for_repeated_symbol(tmp_path):
    """Two plans share a symbol; only the second has a fill -- it must not attach to the first."""
    base = tmp_path / "journals"
    first = _scan_plan("Information Technology")
    second = _scan_plan("Health Care")
    with journal_context("rep.ndjson", base_dir=base):
        from openbb_techtrade.engine.plan import _journal_plan

        for plan in (first, second):
            with plan_scope(f"{plan.segment}:{plan.symbol}"):
                _journal_plan(
                    plan.signal,
                    plan,
                    plan.recommendation,
                    Decimal("121.40"),
                    1.9,
                    0.01,
                    "trend_follow",
                )
        with plan_scope("Health Care:AAA"):
            emit("fill_simulated", symbol="AAA", fill=_fill())
    replayed = replay_plans("rep.ndjson", base_dir=base)
    assert [len(p.simulated_fills) for p in replayed] == [0, 1]


def _scan_plan(segment):
    from openbb_techtrade.engine.plan import build_plans

    return build_plans(
        symbols=["AAA"], segment=segment, signal_fetcher=_signals, level_fetcher=_levels
    )[0]


def _fill():
    return Fill(
        order_ref="o1",
        timestamp=datetime(2024, 1, 16, 14, 30, tzinfo=timezone.utc),
        symbol="AAA",
        side="BUY",
        quantity=Decimal("10"),
        price=Decimal("121.5"),
        commission=Decimal("0"),
        slippage=Decimal("0"),
    )


def _journal_file(tmp_path, lines):
    base = tmp_path / "home" / ".openbb_platform" / "journals"
    base.mkdir(parents=True)
    (base / "j.ndjson").write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    return base


def test_replay_malformed_payload_raises_generic_value_error(tmp_path):
    secret = "SECRET-CONTENT-123"
    event = {
        "schema_version": 1,
        "ts": "2024-01-12T00:00:00+00:00",
        "session_id": "s",
        "event_type": "signal_ranked",
        "payload": {"plan_id": "x:y", "signal": {"symbol": secret}},
    }
    base = _journal_file(tmp_path, [json.dumps(event)])
    with pytest.raises(ValueError) as err:
        replay_plans("j.ndjson", base_dir=base)
    msg = str(err.value)
    assert msg == "malformed journal event at position 1"
    assert secret not in msg and str(tmp_path) not in msg


def test_replay_schema_version_error_is_generic(tmp_path):
    event = {
        "schema_version": 999,
        "ts": "2024-01-12T00:00:00+00:00",
        "session_id": "s",
        "event_type": "x",
        "payload": {},
    }
    base = _journal_file(tmp_path, [json.dumps(event)])
    with pytest.raises(ValueError) as err:
        replay_plans("j.ndjson", base_dir=base)
    assert str(err.value) == "unsupported journal schema version"
    assert str(tmp_path) not in str(err.value)


def test_replay_path_errors_are_generic(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for bad in ("../c.jsonl", "c.txt", str(tmp_path / "c.jsonl")):
        with pytest.raises(ValueError) as err:
            plan_router.replay(bad)
        assert str(err.value) == "invalid journal path"
    with pytest.raises(FileNotFoundError) as err:
        plan_router.replay("missing.ndjson")
    assert str(err.value) == "journal not found"
    for exc in (err.value,):
        assert str(tmp_path) not in str(exc)


def _ev(event_type, payload):
    return json.dumps(
        {
            "schema_version": 1,
            "ts": "2024-01-12T00:00:00+00:00",
            "session_id": "s",
            "event_type": event_type,
            "payload": payload,
        }
    )


def test_replay_journal_without_plan_ids_raises_predates_error(tmp_path):
    """F-A: a pre-plan-id journal must not replay silently as []."""
    base = _journal_file(tmp_path, [_ev("plan_sized", {"symbol": "AAA"})])
    with pytest.raises(ValueError) as err:
        replay_plans("j.ndjson", base_dir=base)
    assert str(err.value) == (
        "journal predates replay support; re-run the scan with journaling"
    )


def test_replay_inconsistent_scan_selection_or_duplicate_plan_id(tmp_path):
    """F-B: unknown ids in scan_completed and repeated plan_ids are errors."""
    plan = _scan_plan("Health Care")
    sig = plan.signal.model_dump(mode="json")
    pid = "Health Care:AAA"
    unknown = _journal_file(
        tmp_path / "a",
        [
            _ev("signal_ranked", {"plan_id": pid, "signal": sig}),
            _ev("scan_completed", {"plan_ids": [pid, "nope:ZZZ"]}),
        ],
    )
    with pytest.raises(ValueError, match="malformed journal event at position"):
        replay_plans("j.ndjson", base_dir=unknown)
    dup = _journal_file(
        tmp_path / "b",
        [
            _ev("signal_ranked", {"plan_id": pid, "signal": sig}),
            _ev("signal_ranked", {"plan_id": pid, "signal": sig}),
            _ev("scan_completed", {"plan_ids": [pid]}),
        ],
    )
    with pytest.raises(ValueError, match="malformed journal event at position"):
        replay_plans("j.ndjson", base_dir=dup)


def test_replay_non_object_json_line_never_raises_attribute_error(tmp_path):
    """F-D: a valid JSON line that is not an object is a malformed line, not a crash."""
    base = _journal_file(tmp_path, ["[1, 2]", "42"])
    with pytest.raises(ValueError):
        replay_plans("j.ndjson", base_dir=base)
