"""#142 review fixes: locking (F3), edge triggers (F4), loud unbound sink (F1)."""

from __future__ import annotations

import logging
import threading
from datetime import timedelta
from decimal import Decimal

from openbb_fmp_trading.core.alert_manager import AlertManager
from openbb_fmp_trading.models.alert import (
    PercentChangeSpec,
    PriceThresholdSpec,
    VolumeSpikeSpec,
)

from tests.unit.test_alert_manager import NOW, _quote, _tick, _volume_tick


def _t(i, price="179", symbol="AAPL"):
    return _tick(NOW + timedelta(seconds=i), {symbol: _quote(symbol, price)})


def _pct_tick(i, pct):
    return _tick(NOW + timedelta(seconds=i), {"TSLA": _quote("TSLA", 200, pct)})


# ---- F3 thread safety ----------------------------------------------------


def test_delete_during_evaluate_leaves_no_stale_state():
    mgr = AlertManager(journal_write=lambda e: None)
    a = mgr.create(PriceThresholdSpec(symbol="AAPL", crosses="up", price=Decimal(1)))
    b = mgr.create(PriceThresholdSpec(symbol="AAPL", crosses="up", price=Decimal(50)))
    mgr.evaluate(_t(0, "0.5"))  # prime sides below
    mgr.agent_notify = lambda ev: mgr.delete(b.id)  # deletes b mid-evaluate
    events = mgr.evaluate(_t(1, "100"))  # a fires, sink deletes b
    assert a.id in [e.alert_id for e in events]
    assert b.id not in mgr._last_side
    assert b.id not in mgr._active_cond
    assert b.id not in {x.id for x in mgr.list()}


def test_concurrent_create_delete_evaluate_smoke():
    mgr = AlertManager(journal_write=lambda e: None)
    errors: list[BaseException] = []

    def worker(n):
        try:
            for i in range(60):
                al = mgr.create(
                    PriceThresholdSpec(
                        symbol="AAPL", crosses="up", price=Decimal(100 + n)
                    )
                )
                mgr.evaluate(_t(i, "50" if i % 2 else "200"))
                mgr.list()
                mgr.history()
                mgr.delete(al.id)
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors
    assert mgr.list() == [] and mgr._last_side == {}


# ---- F4 edge triggering --------------------------------------------------


def test_percent_change_edge_triggered_and_rearms():
    mgr = AlertManager(journal_write=lambda e: None)
    mgr.create(PercentChangeSpec(symbol="TSLA", threshold_pct=1.0, window="session"))
    counts = [
        len(mgr.evaluate(_pct_tick(i, p)))
        for i, p in enumerate([0.5, 1.5, 2.0, -3.0, 0.2, 1.1])
    ]
    assert counts == [0, 1, 0, 0, 0, 1]


def test_volume_spike_edge_triggered_and_rearms():
    mgr = AlertManager(journal_write=lambda e: None)
    mgr.create(VolumeSpikeSpec(symbol="NVDA", ratio_vs_avg=2.0, avg_window=3))
    seq = [
        [100, 100, 100, 500],  # ratio 5.0 -> fire
        [100, 100, 500, 600],  # ratio 2.57, still true -> no refire
        [100, 500, 600, 100],  # false -> re-arm
        [500, 600, 100, 900],  # ratio 2.25 -> fire again
    ]
    counts = [len(mgr.evaluate(_volume_tick(v))) for v in seq]
    assert counts == [1, 0, 0, 1]


# ---- F1 loud unbound sink ------------------------------------------------


def _cross(mgr):
    mgr.create(PriceThresholdSpec(symbol="AAPL", crosses="up", price=Decimal(180)))
    mgr.evaluate(_t(0, "179"))
    return mgr.evaluate(_t(1, "181"))


def test_unbound_journal_warns_once_and_records_skip(caplog):
    mgr = AlertManager()
    with caplog.at_level(logging.WARNING):
        events = _cross(mgr)
        mgr.evaluate(_t(2, "170"))
        mgr.evaluate(_t(3, "181"))
    warns = [r for r in caplog.records if "journal_write" in r.getMessage()]
    assert len(events) == 1 and len(warns) == 1
    assert mgr.history()[0].context["delivery"] == "journal_skipped"


def test_bind_sinks_delivers_and_no_skip_marker():
    got: list = []
    notified: list = []
    mgr = AlertManager()
    mgr.bind_sinks(got.append, notified.append)
    _cross(mgr)
    assert len(got) == 1 and len(notified) == 1
    assert "delivery" not in mgr.history()[0].context


def test_sink_runs_outside_lock_other_thread_can_take_it():
    mgr = AlertManager(journal_write=lambda e: None)
    mgr.create(PriceThresholdSpec(symbol="AAPL", crosses="up", price=Decimal(1)))
    mgr.evaluate(_t(0, "0.5"))
    in_sink = threading.Event()
    other_done = threading.Event()
    got: list[bool] = []

    def sink(ev):
        in_sink.set()
        # another thread needs the manager lock while this sink is running
        t = threading.Thread(target=lambda: (mgr.list(), other_done.set()))
        t.daemon = True
        t.start()
        got.append(other_done.wait(timeout=2))  # sink errors are swallowed

    mgr.agent_notify = sink
    done = []
    worker = threading.Thread(target=lambda: done.append(mgr.evaluate(_t(1, "100"))))
    worker.daemon = True
    worker.start()
    worker.join(timeout=5)
    assert in_sink.is_set()
    assert got == [True], "manager lock held during sink"
    assert done and len(done[0]) == 1


def test_sink_can_create_and_delete_without_deadlock():
    mgr = AlertManager(journal_write=lambda e: None)
    a = mgr.create(PriceThresholdSpec(symbol="AAPL", crosses="up", price=Decimal(1)))
    mgr.evaluate(_t(0, "0.5"))
    mgr.agent_notify = lambda ev: (
        mgr.delete(a.id),
        mgr.create(PriceThresholdSpec(symbol="AAPL", crosses="up", price=Decimal(9))),
    )
    mgr.evaluate(_t(1, "100"))
    assert a.id not in mgr._last_side
    assert a.id not in {x.id for x in mgr.list()}
    assert len(mgr.list()) == 1
