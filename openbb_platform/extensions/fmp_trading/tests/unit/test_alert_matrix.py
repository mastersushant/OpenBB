"""Alert evaluation matrix + NG7 invariants (#144).

Extends tests/unit/test_alert_manager.py (basic cases) with a parametrized
kind x condition x edge matrix. Helpers are reused from that module.
"""

from __future__ import annotations

import inspect
import logging
from datetime import timedelta
from decimal import Decimal

import pytest
from openbb_fmp_trading.core.alert_manager import AlertManager
from openbb_fmp_trading.models.alert import (
    AlertEvent,
    PercentChangeSpec,
    PriceThresholdSpec,
    VolumeSpikeSpec,
)
from openbb_fmp_trading.models.session_state import JournalEvent

from tests.unit.test_alert_manager import NOW, _quote, _tick, _volume_tick

PRICE_CASES = [
    # id, crosses, threshold, price sequence, expected fire count
    ("up-cross", "up", "180", ["179", "181"], 1),
    ("up-no-cross-stays-below", "up", "180", ["179", "179.99"], 0),
    ("up-wrong-direction", "up", "180", ["181", "179"], 0),
    ("up-equal-then-above-from-below", "up", "180", ["179", "180", "181"], 1),
    ("up-start-equal-never-fires", "up", "180", ["180", "180"], 0),
    ("up-repeat-above-no-double", "up", "180", ["179", "181", "182", "183"], 1),
    ("up-recross-fires-again", "up", "180", ["179", "181", "179", "181"], 2),
    ("down-cross", "down", "180", ["181", "179"], 1),
    ("down-no-cross-stays-above", "down", "180", ["181", "180.01"], 0),
    ("down-wrong-direction", "down", "180", ["179", "181"], 0),
    ("down-equal-then-below-from-above", "down", "180", ["181", "180", "179"], 1),
    ("down-repeat-below-no-double", "down", "180", ["181", "179", "178", "177"], 1),
    ("down-recross-fires-again", "down", "180", ["181", "179", "181", "179"], 2),
    ("first-tick-above-never-fires", "up", "180", ["181"], 0),
]


@pytest.mark.parametrize(
    "crosses,threshold,prices,expected",
    [c[1:] for c in PRICE_CASES],
    ids=[c[0] for c in PRICE_CASES],
)
def test_price_threshold_matrix(crosses, threshold, prices, expected):
    mgr = AlertManager()
    alert = mgr.create(
        PriceThresholdSpec(symbol="AAPL", crosses=crosses, price=Decimal(threshold))
    )
    fired = []
    for i, p in enumerate(prices):
        fired += mgr.evaluate(
            _tick(NOW + timedelta(seconds=5 * i), {"AAPL": _quote("AAPL", p)})
        )
    assert len(fired) == expected
    assert len(mgr.history()) == expected
    assert mgr.list()[0].fired_count == expected
    assert all(e.alert_id == alert.id for e in fired)


PCT_CASES = [
    ("above-positive", 5.0, 6.0, 1),
    ("above-negative", 5.0, -6.0, 1),
    ("exactly-at-threshold", 5.0, 5.0, 1),
    ("exactly-at-negative-threshold", 5.0, -5.0, 1),
    ("just-below", 5.0, 4.99, 0),
    ("just-below-negative", 5.0, -4.99, 0),
    ("zero", 5.0, 0.0, 0),
]


@pytest.mark.parametrize(
    "threshold,change,expected",
    [c[1:] for c in PCT_CASES],
    ids=[c[0] for c in PCT_CASES],
)
def test_percent_change_session_matrix(threshold, change, expected):
    mgr = AlertManager()
    mgr.create(
        PercentChangeSpec(symbol="TSLA", threshold_pct=threshold, window="session")
    )
    events = mgr.evaluate(_tick(NOW, {"TSLA": _quote("TSLA", "250", change)}))
    assert len(events) == expected


@pytest.mark.parametrize("window", ["1h", "5m"])
def test_percent_change_deferred_windows_warn_once_never_fire(window, caplog):
    mgr = AlertManager()
    mgr.create(PercentChangeSpec(symbol="TSLA", threshold_pct=1.0, window=window))
    with caplog.at_level(logging.WARNING):
        for i in range(4):
            ev = mgr.evaluate(
                _tick(NOW + timedelta(seconds=i), {"TSLA": _quote("TSLA", "250", 99.0)})
            )
            assert ev == []
    warns = [r for r in caplog.records if "deferred" in r.getMessage()]
    assert len(warns) == 1
    assert mgr.history() == []


VOLUME_CASES = [
    ("exactly-at-ratio", [100_000] * 5 + [300_000], 1),
    ("above-ratio", [100_000] * 5 + [500_000], 1),
    ("just-below-ratio", [100_000] * 5 + [299_999], 0),
    ("short-history", [100_000] * 4 + [900_000], 0),
    ("zero-average-guard", [0] * 5 + [900_000], 0),
    ("only-trailing-window-counts", [10_000_000] + [100_000] * 5 + [300_000], 1),
]


@pytest.mark.parametrize(
    "vols,expected",
    [c[1:] for c in VOLUME_CASES],
    ids=[c[0] for c in VOLUME_CASES],
)
def test_volume_spike_matrix(vols, expected):
    mgr = AlertManager()
    mgr.create(VolumeSpikeSpec(symbol="NVDA", ratio_vs_avg=3.0, avg_window=5))
    assert len(mgr.evaluate(_volume_tick(vols))) == expected


def test_inactive_alert_never_evaluates():
    mgr = AlertManager()
    alert = mgr.create(
        PercentChangeSpec(symbol="TSLA", threshold_pct=1.0, window="session")
    )
    alert.is_active = False
    assert mgr.evaluate(_tick(NOW, {"TSLA": _quote("TSLA", "1", 50.0)})) == []


def test_delete_resets_side_memory_for_new_alert():
    mgr = AlertManager()
    a = mgr.create(
        PriceThresholdSpec(symbol="AAPL", crosses="up", price=Decimal("180"))
    )
    mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "179")}))
    assert mgr.delete(a.id)
    mgr.create(PriceThresholdSpec(symbol="AAPL", crosses="up", price=Decimal("180")))
    # new alert has no prior side: first observation above does not fire
    assert mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "181")})) == []


# ---- NG7 invariants ---------------------------------------------------------


def _firing_manager(journal=None, agent=None):
    mgr = AlertManager(session_id="s1", journal_write=journal, agent_notify=agent)
    mgr.create(PercentChangeSpec(symbol="TSLA", threshold_pct=1.0, window="session"))
    return mgr


def _fire(mgr, n=1):
    out = []
    for i in range(n):  # edge-triggered: re-arm with a quiet tick between breaches
        mgr.evaluate(
            _tick(NOW + timedelta(seconds=2 * i), {"TSLA": _quote("TSLA", "250", 0.0)})
        )
        out += mgr.evaluate(
            _tick(
                NOW + timedelta(seconds=2 * i + 1), {"TSLA": _quote("TSLA", "250", 5.0)}
            )
        )
    return out


class TestNG7Invariants:
    def test_journal_payload_matches_event_verbatim(self):
        journal: list[JournalEvent] = []
        (event,) = _fire(_firing_manager(journal=journal.append))
        (je,) = journal
        assert je.event_type == "alert" and je.session_id == "s1"
        assert je.ts == event.ts
        assert je.payload == {
            "alert_id": event.alert_id,
            "symbol": event.symbol,
            "condition": event.condition,
            "context": event.context,
        }

    def test_agent_receives_instance_not_dict(self):
        got: list = []
        events = _fire(_firing_manager(agent=got.append))
        assert len(got) == 1 and isinstance(got[0], AlertEvent)
        assert got[0] is events[0]

    @pytest.mark.parametrize("failing", ["journal", "agent"])
    def test_failing_sink_does_not_block_the_other(self, failing, caplog):
        seen_j, seen_a = [], []

        def boom(_):
            raise RuntimeError("sink down")

        journal = boom if failing == "journal" else seen_j.append
        agent = boom if failing == "agent" else seen_a.append
        with caplog.at_level(logging.ERROR):
            events = _fire(_firing_manager(journal=journal, agent=agent), n=2)
        assert len(events) == 2
        healthy = seen_a if failing == "journal" else seen_j
        assert len(healthy) == 2
        assert "sink failed" in caplog.text

    def test_both_failing_sinks_still_record_history(self):
        def boom(_):
            raise RuntimeError("down")

        mgr = _firing_manager(journal=boom, agent=boom)
        assert len(_fire(mgr, n=3)) == 3
        assert len(mgr.history()) == 3

    @pytest.mark.parametrize("bound", ["none", "journal", "agent", "both"])
    def test_history_matches_journal_and_agent_counts(self, bound):
        journal, agent = [], []
        mgr = _firing_manager(
            journal=journal.append if bound in ("journal", "both") else None,
            agent=agent.append if bound in ("agent", "both") else None,
        )
        _fire(mgr, n=3)
        assert len(mgr.history()) == 3
        assert len(journal) == (3 if bound in ("journal", "both") else 0)
        assert len(agent) == (3 if bound in ("agent", "both") else 0)

    def test_only_two_sink_attrs_and_no_forbidden_attrs(self):
        mgr = AlertManager()
        forbidden = ("webhook", "email", "smtp", "sms", "push", "http", "url", "slack")
        names = [n.lower() for n in dir(mgr) if not n.startswith("__")]
        assert not [n for n in names if any(f in n for f in forbidden)]
        sinks = [
            p for p in inspect.signature(AlertManager).parameters if p != "session_id"
        ]
        assert sinks == ["journal_write", "agent_notify"]
