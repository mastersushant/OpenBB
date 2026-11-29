"""Unit tests for AlertManager v1 (#142): CRUD, one fire path per spec, NG7 sinks."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from openbb_fmp_trading.core.alert_manager import (
    AlertManager,
    get_manager,
    reset_manager_for_tests,
)
from openbb_fmp_trading.models.alert import (
    Alert,
    AlertEvent,
    PercentChangeSpec,
    PriceThresholdSpec,
    VolumeSpikeSpec,
)
from openbb_fmp_trading.models.market_data import IntradayBar, Quote
from openbb_fmp_trading.models.session_state import JournalEvent, TickData

NOW = datetime(2026, 7, 6, 14, 30, tzinfo=timezone.utc)


def _quote(symbol, price, change_pct=0.0):
    return Quote(
        symbol=symbol,
        price=Decimal(str(price)),
        change=Decimal("0"),
        change_pct=change_pct,
        volume=100,
        timestamp=NOW,
    )


def _bar(symbol, ts, volume):
    return IntradayBar(
        symbol=symbol,
        interval="5min",
        ts=ts,
        open=Decimal("500"),
        high=Decimal("501"),
        low=Decimal("499"),
        close=Decimal("500"),
        volume=volume,
    )


def _tick(ts, quotes=None, bars=None):
    return TickData(ts=ts, quotes=quotes or {}, bars_recent=bars or {})


def _price_alert(mgr, crosses="up", price="180", symbol="AAPL"):
    return mgr.create(
        PriceThresholdSpec(symbol=symbol, crosses=crosses, price=Decimal(price))
    )


def _cross_up(mgr):
    mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "179")}))
    return mgr.evaluate(
        _tick(NOW + timedelta(seconds=5), {"AAPL": _quote("AAPL", "181")})
    )


# ---- CRUD -------------------------------------------------------------------


def test_create_returns_registered_alert_bound_to_session():
    mgr = AlertManager(session_id="s1")
    a = _price_alert(mgr)
    assert isinstance(a, Alert) and a.is_active and a.fired_count == 0
    assert a.session_id == "s1" and len(a.id) == 36
    assert [x.id for x in mgr.list()] == [a.id]


def test_list_active_only_filters_inactive():
    mgr = AlertManager()
    a = _price_alert(mgr)
    mgr._alerts[a.id] = a.model_copy(update={"is_active": False})
    assert mgr.list() == []
    assert len(mgr.list(active_only=False)) == 1


def test_delete_removes_and_unknown_returns_false():
    mgr = AlertManager()
    a = _price_alert(mgr)
    assert mgr.delete(a.id) is True
    assert mgr.list() == []
    assert mgr.delete(a.id) is False


# ---- Fires per spec ---------------------------------------------------------


def test_price_up_fires_once_on_cross_then_not_again():
    mgr = AlertManager()
    a = _price_alert(mgr)
    events = _cross_up(mgr)
    assert len(events) == 1 and events[0].symbol == "AAPL"
    assert events[0].alert_id == a.id
    assert mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "182")})) == []
    assert mgr.list()[0].fired_count == 1


def test_price_up_does_not_fire_on_down_cross():
    mgr = AlertManager()
    _price_alert(mgr, crosses="up")
    mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "181")}))
    assert mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "179")})) == []


def test_price_down_fires_on_cross_down():
    mgr = AlertManager()
    _price_alert(mgr, crosses="down")
    mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "181")}))
    assert len(mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "179")}))) == 1


def test_price_first_observation_never_fires():
    mgr = AlertManager()
    _price_alert(mgr)
    assert mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "999")})) == []


def test_price_touching_threshold_keeps_prior_side():
    mgr = AlertManager()
    _price_alert(mgr)
    mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "179")}))
    assert mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "180")})) == []
    assert len(mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "181")}))) == 1


def test_price_equal_to_threshold_never_fires_either_direction():
    mgr = AlertManager()
    _price_alert(mgr, crosses="down")
    mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "181")}))
    assert mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "180")})) == []
    assert len(mgr.evaluate(_tick(NOW, {"AAPL": _quote("AAPL", "179")}))) == 1


def test_price_missing_quote_is_noop():
    mgr = AlertManager()
    _price_alert(mgr)
    assert mgr.evaluate(_tick(NOW, {"MSFT": _quote("MSFT", "1")})) == []


def test_percent_change_session_fires_on_breach_either_sign():
    mgr = AlertManager()
    mgr.create(PercentChangeSpec(symbol="TSLA", threshold_pct=5.0, window="session"))
    assert len(mgr.evaluate(_tick(NOW, {"TSLA": _quote("TSLA", "210", -6.2)}))) == 1


def test_percent_change_below_threshold_does_not_fire():
    mgr = AlertManager()
    mgr.create(PercentChangeSpec(symbol="TSLA", threshold_pct=5.0, window="session"))
    assert mgr.evaluate(_tick(NOW, {"TSLA": _quote("TSLA", "210", 4.9)})) == []


def test_percent_change_deferred_window_is_loud_noop(caplog):
    mgr = AlertManager()
    mgr.create(PercentChangeSpec(symbol="TSLA", threshold_pct=1.0, window="1h"))
    with caplog.at_level(logging.WARNING):
        out = mgr.evaluate(_tick(NOW, {"TSLA": _quote("TSLA", "210", 9.0)}))
    assert out == []
    with caplog.at_level(logging.WARNING):
        mgr.evaluate(_tick(NOW, {"TSLA": _quote("TSLA", "210", 9.0)}))
    assert "deferred" in caplog.text and "1h" in caplog.text
    assert caplog.text.count("deferred") == 1, "must warn once per alert"


def test_percent_change_missing_pct_is_loud_noop(caplog):
    mgr = AlertManager()
    mgr.create(PercentChangeSpec(symbol="TSLA", threshold_pct=1.0, window="session"))
    q = Quote(symbol="TSLA", price=Decimal("210"))
    with caplog.at_level(logging.WARNING):
        assert mgr.evaluate(_tick(NOW, {"TSLA": q})) == []
    assert "change_pct" in caplog.text


def _volume_tick(vols):
    ts = NOW + timedelta(minutes=5 * len(vols))
    bars = [_bar("NVDA", NOW + timedelta(minutes=5 * i), v) for i, v in enumerate(vols)]
    return _tick(ts, {"NVDA": _quote("NVDA", "500")}, {"NVDA": bars})


def test_volume_spike_fires_when_current_exceeds_ratio():
    mgr = AlertManager()
    mgr.create(VolumeSpikeSpec(symbol="NVDA", ratio_vs_avg=3.0, avg_window=5))
    events = mgr.evaluate(_volume_tick([100_000] * 5 + [400_000]))
    assert len(events) == 1 and events[0].context["ratio"] == pytest.approx(4.0)


def test_volume_spike_below_ratio_or_short_history_does_not_fire():
    mgr = AlertManager()
    mgr.create(VolumeSpikeSpec(symbol="NVDA", ratio_vs_avg=3.0, avg_window=5))
    assert mgr.evaluate(_volume_tick([100_000] * 5 + [299_000])) == []
    assert mgr.evaluate(_volume_tick([100_000] * 3 + [900_000])) == []


# ---- NG7 sinks --------------------------------------------------------------


def test_journal_sink_receives_alert_journal_event():
    written: list = []
    mgr = AlertManager(session_id="s1", journal_write=written.append)
    a = _price_alert(mgr)
    _cross_up(mgr)
    assert len(written) == 1 and isinstance(written[0], JournalEvent)
    j = written[0]
    assert j.event_type == "alert" and j.session_id == "s1"
    assert j.payload["alert_id"] == a.id and j.payload["symbol"] == "AAPL"


def test_agent_sink_receives_event_only_when_bound():
    ctx: list = []
    mgr = AlertManager(agent_notify=ctx.append)
    _price_alert(mgr)
    _cross_up(mgr)
    assert len(ctx) == 1 and isinstance(ctx[0], AlertEvent)


def test_no_sinks_still_records_history():
    mgr = AlertManager()
    _price_alert(mgr)
    _cross_up(mgr)
    assert len(mgr.history()) == 1


def test_failing_journal_sink_does_not_block_agent_sink(caplog):
    ctx: list = []

    def boom(_):
        raise RuntimeError("disk full")

    mgr = AlertManager(journal_write=boom, agent_notify=ctx.append)
    _price_alert(mgr)
    with caplog.at_level(logging.ERROR):
        events = _cross_up(mgr)
    assert len(events) == 1 and len(ctx) == 1
    assert "journal_write" in caplog.text


def test_manager_has_no_external_delivery_attributes():
    forbidden = ("webhook", "email", "smtp", "sms", "push", "http", "url")
    attrs = [a.lower() for a in vars(AlertManager())]
    assert not [a for a in attrs if any(f in a for f in forbidden)]
    assert {"journal_write", "agent_notify"} <= set(attrs)


def test_get_manager_singleton_and_reset():
    reset_manager_for_tests()
    m = get_manager()
    assert get_manager() is m
    _price_alert(m)
    reset_manager_for_tests()
    assert get_manager() is not m and get_manager().list() == []
