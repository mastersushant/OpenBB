"""Bracket / OCO exits for TechTrade plans (#1465).

Driven end to end with the REAL ``PaperBroker`` and the REAL ``RiskManager``
on synthetic 5-minute bars. The protective legs (``exit_stop`` /
``exit_target`` / ``exit_time``) are armed only once the entry has filled,
are first evaluated on the bar AFTER the entry bar, and the first leg to fill
cancels its siblings. The net position never goes past zero.

Tie rule (one bar touches both stop and target): the stop fills. This is
TechTrade's ``simulate`` conservative stop-wins tie-break; the design doc
(``2026-07-06-fmp-day-trading-automation-design.md``) says nothing else.

Gap-through: the fill price is whatever ``PaperBroker.submit`` decides for
that bar. Today PaperBroker fills a triggered stop at its stop level and a
target at its limit level, also when the bar opened through the level.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from openbb_fmp_trading.core import tick_loop
from openbb_fmp_trading.core.risk_manager import ClosePlan, OpenPlan
from openbb_fmp_trading.models.market_data import IntradayBar
from openbb_techtrade.execution.broker import PaperBroker
from openbb_techtrade.models import Order

#: 10:00 ET on Monday 2026-07-06; the entry bar starts here.
T0 = datetime(2026, 7, 6, 14, 0, tzinfo=timezone.utc)
BAR = timedelta(minutes=5)
QTY = Decimal("10")


@dataclass
class _SpyBroker(PaperBroker):
    """The real PaperBroker, recording cancels and the order of broker calls."""

    cancelled: list[str] = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def submit(self, order, bar):  # pylint: disable=disallowed-name
        self.calls.append(("submit", order.intent))
        return super().submit(order, bar=bar)

    def cancel(self, order_ref: str) -> None:
        self.cancelled.append(order_ref)
        self.calls.append(("cancel", order_ref))
        super().cancel(order_ref)


def _daily_plan():
    from openbb_fmp_trading.models.config import RiskConfig
    from openbb_fmp_trading.models.plan import DailyPlan

    return DailyPlan(
        as_of=datetime(2026, 7, 6, 13, 0, tzinfo=timezone.utc),
        trading_date=date(2026, 7, 6),
        watchlist=["MSFT"],
        preset="intraday_momentum",
        alerts=[],
        session_risk=RiskConfig(),
        thesis="bracket exits",
        agent_backend="none",
    )


def _session(broker=None):
    from openbb_fmp_trading.core.risk_manager import RiskManager
    from openbb_fmp_trading.core.session import IntradaySession
    from openbb_fmp_trading.models.config import RiskConfig

    return IntradaySession(
        plan=_daily_plan(),
        journal=MagicMock(),
        risk_manager=RiskManager(
            config=RiskConfig(), starting_equity=Decimal("100000")
        ),
        broker=broker or _SpyBroker(slippage_bps=Decimal("0")),
        bandwidth=MagicMock(),
    )


def _bar(i: int, o: str, h: str, low: str, c: str) -> IntradayBar:
    """The i-th 5-min bar after T0 (i=0 is the entry bar)."""
    return IntradayBar(
        symbol="MSFT",
        interval="5min",
        ts=T0 + i * BAR,
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(low),
        close=Decimal(c),
        volume=1000,
    )


def _tick(ts, bars):
    return SimpleNamespace(ts=ts, bars_recent={"MSFT": list(bars)}, quotes={})


def _leg(side, intent, **kw):
    order_type = {"exit_stop": "stop", "exit_target": "limit"}.get(intent, "market")
    return Order(
        symbol="MSFT",
        side=side,
        quantity=QTY,
        order_type=order_type,
        intent=intent,
        tif="gtc",
        **kw,
    )


def _open_plan(direction="long", entry=None, time_stop_bars=None):
    long = direction == "long"
    exit_side = "sell" if long else "buy_to_cover"
    entry = entry or Order(
        symbol="MSFT",
        side="buy" if long else "sell_short",
        quantity=QTY,
        order_type="market",
        intent="entry",
    )
    exits = [
        _leg(exit_side, "exit_stop", stop_price=Decimal("95" if long else "105")),
        _leg(exit_side, "exit_target", limit_price=Decimal("110" if long else "90")),
    ]
    if time_stop_bars is not None:
        exits.append(_leg(exit_side, "exit_time"))
    return OpenPlan(
        symbol="MSFT",
        intent="OPEN_LONG" if long else "OPEN_SHORT",
        notional=Decimal("1000"),
        orders=[entry],
        exit_orders=exits,
        time_stop_bars=time_stop_bars,
    )


#: The entry bar: opens at 100 and also trades through both levels, so a
#: same-bar exit would fill at once if the legs were live with the entry.
ENTRY_BAR = _bar(0, "100", "120", "80", "100")


def _enter(session, plan=None):
    """Submit the entry on the bar-close tick after ENTRY_BAR."""
    return session._process_signal(plan or _open_plan(), _tick(T0 + BAR, [ENTRY_BAR]))


def _step(session, *bars):
    """Run the bracket step on the tick that closes the last of ``bars``."""
    tick = _tick(bars[-1].ts + BAR, [ENTRY_BAR, *bars])
    events = tick_loop._evaluate_brackets(session, tick)
    _assert_never_past_zero(session)
    return events


def _fills(events):
    return [e.payload for e in events if getattr(e, "event_type", None) == "fill"]


def _orders(events):
    return [e.payload for e in events if getattr(e, "event_type", None) == "order"]


_SIGN = {"long": 1, "short": -1}


def _assert_never_past_zero(session, direction="long"):
    held = session.open_positions().get("MSFT", Decimal(0))
    assert held * _SIGN[direction] >= 0, f"position crossed zero: {held}"


# ---------------------------------------------------------------- arming


def test_brackets_armed_only_after_entry_fill_and_not_on_entry_bar():
    session = _session()
    events = _enter(session)

    assert [o["intent"] for o in _orders(events)] == ["entry"]
    assert len(_fills(events)) == 1
    assert session.open_positions() == {"MSFT": QTY}
    bracket = session.brackets()["MSFT"]
    assert sorted(bracket.legs) == ["exit_stop", "exit_target"]
    assert all(leg.quantity == QTY for leg in bracket.legs.values())

    # The entry bar touched both levels, but it is not evaluated for exits.
    tick = _tick(T0 + BAR, [ENTRY_BAR])
    assert tick_loop._evaluate_brackets(session, tick) == []
    assert session.open_positions() == {"MSFT": QTY}


def test_unfilled_entry_arms_nothing():
    session = _session()
    resting = Order(
        symbol="MSFT",
        side="buy",
        quantity=QTY,
        order_type="limit",
        limit_price=Decimal("50"),  # never touched
        intent="entry_limit",
    )
    events = _enter(session, _open_plan(entry=resting))

    assert _fills(events) == []
    assert session.brackets() == {}
    # A later bar through the stop must not sell a position that never existed.
    events = _step(session, _bar(1, "96", "97", "90", "91"))
    assert _fills(events) == []
    assert session.open_positions() == {}


def test_vetoed_entry_arms_nothing():
    session = _session()
    session.risk_manager.open_positions_by_symbol["MSFT"] = QTY  # G8 rejects

    events = _enter(session)

    assert [e.event_type for e in events] == ["veto"]
    assert session.brackets() == {}
    assert _fills(_step(session, _bar(1, "96", "97", "90", "91"))) == []
    assert session.open_positions() == {}


# ---------------------------------------------------------------- exits


def test_stop_hit_fills_at_stop_and_cancels_target():
    broker = _SpyBroker(slippage_bps=Decimal("0"))
    session = _session(broker)
    _enter(session)

    quiet = _step(session, _bar(1, "100", "104", "97", "101"))
    assert quiet == [], "an untouched bracket journals nothing"

    events = _step(
        session, _bar(1, "100", "104", "97", "101"), _bar(2, "98", "99", "94", "95")
    )

    fills = _fills(events)
    assert [(f["side"], f["fill_qty"], f["fill_price"]) for f in fills] == [
        ("sell", "10", "95")
    ]
    assert [o["intent"] for o in _orders(events)] == ["exit_stop"]
    assert session.open_positions() == {}
    assert session.brackets() == {}
    assert broker.cancelled == ["MSFT:exit_target"]

    # The cancelled target never fills later, so the book never goes short.
    later = _step(
        session,
        _bar(1, "100", "104", "97", "101"),
        _bar(2, "98", "99", "94", "95"),
        _bar(3, "105", "125", "104", "120"),
    )
    assert _fills(later) == []
    assert session.open_positions() == {}


def test_target_hit_fills_at_limit_and_cancels_stop():
    broker = _SpyBroker(slippage_bps=Decimal("0"))
    session = _session(broker)
    _enter(session)

    events = _step(session, _bar(1, "104", "111", "103", "109"))

    assert [(f["side"], f["fill_price"]) for f in _fills(events)] == [("sell", "110")]
    assert [o["intent"] for o in _orders(events)] == ["exit_target"]
    assert session.open_positions() == {}
    assert broker.cancelled == ["MSFT:exit_stop"]


def test_stop_and_target_in_same_bar_stop_wins():
    session = _session()
    _enter(session)

    events = _step(session, _bar(1, "100", "115", "90", "100"))

    assert [(f["side"], f["fill_price"]) for f in _fills(events)] == [("sell", "95")]
    assert session.open_positions() == {}


@pytest.mark.parametrize(
    ("bar", "intent"),
    [
        (_bar(1, "90", "91", "88", "89"), "exit_stop"),  # gaps down through 95
        (_bar(1, "115", "118", "114", "116"), "exit_target"),  # gaps up through 110
    ],
)
def test_gap_through_fills_once_at_the_broker_price(bar, intent):
    session = _session()
    _enter(session)
    leg = session.brackets()["MSFT"].legs[intent]
    expected = PaperBroker(slippage_bps=Decimal("0")).submit(leg, bar=bar)

    events = _step(session, bar)

    fills = _fills(events)
    assert len(fills) == 1
    assert Decimal(fills[0]["fill_price"]) == expected.price
    assert [o["intent"] for o in _orders(events)] == [intent]
    assert session.open_positions() == {}


def test_slippage_is_applied_by_the_broker():
    session = _session(_SpyBroker())  # default 5 bps
    _enter(session)

    fills = _fills(_step(session, _bar(1, "98", "99", "94", "95")))

    assert Decimal(fills[0]["fill_price"]) == Decimal("95") * Decimal("0.9995")


def test_time_exit_fills_at_open_of_last_window_bar():
    session = _session()
    _enter(session, _open_plan(time_stop_bars=3))  # entry bar is bar 1
    quiet = _bar(1, "101", "103", "99", "102")

    assert _fills(_step(session, quiet)) == []  # bar 2 of 3
    events = _step(session, quiet, _bar(2, "102.50", "104", "101", "103"))

    assert [(f["side"], f["fill_price"]) for f in _fills(events)] == [
        ("sell", "102.50")
    ]
    assert [o["intent"] for o in _orders(events)] == ["exit_time"]
    assert session.open_positions() == {}
    assert session.brackets() == {}


def test_stop_beats_time_exit_on_the_last_window_bar():
    session = _session()
    _enter(session, _open_plan(time_stop_bars=2))

    events = _step(session, _bar(1, "97", "98", "94", "95"))

    assert [o["intent"] for o in _orders(events)] == ["exit_stop"]
    assert session.open_positions() == {}


def test_catch_up_bars_stop_at_first_exit():
    session = _session()
    _enter(session)

    events = _step(
        session,
        _bar(1, "104", "111", "103", "109"),  # target
        _bar(2, "98", "99", "90", "91"),  # would hit the stop
    )

    assert [o["intent"] for o in _orders(events)] == ["exit_target"]
    assert session.open_positions() == {}


def test_short_bracket_mirrors_long():
    session = _session()
    _enter(session, _open_plan("short"))
    assert session.open_positions() == {"MSFT": -QTY}

    events = _step(session, _bar(1, "103", "106", "102", "105"))

    assert [(f["side"], f["fill_price"]) for f in _fills(events)] == [
        ("buy_to_cover", "105")
    ]
    assert session.open_positions() == {}
    _assert_never_past_zero(session, "short")


# ---------------------------------------------------------------- overshoot


def _partial_close(session, qty):
    order = Order(
        symbol="MSFT",
        side="sell",
        quantity=Decimal(qty),
        order_type="market",
        intent="exit_signal",
    )
    plan = ClosePlan(
        symbol="MSFT", intent="CLOSE_LONG", position_qty=QTY, orders=[order]
    )
    session._process_signal(
        plan, _tick(T0 + 2 * BAR, [_bar(1, "101", "102", "100", "101")])
    )


def test_exit_never_closes_more_than_the_open_position():
    session = _session()
    _enter(session)
    _partial_close(session, "4")
    assert session.open_positions() == {"MSFT": Decimal("6")}

    events = _step(session, _bar(1, "98", "99", "94", "95"))

    assert [f["fill_qty"] for f in _fills(events)] == ["6"]
    assert session.open_positions() == {}


def test_position_closed_elsewhere_drops_the_bracket():
    session = _session()
    _enter(session)
    _partial_close(session, "10")

    assert session.brackets() == {}
    assert _fills(_step(session, _bar(1, "98", "99", "94", "95"))) == []
    assert session.open_positions() == {}


# ---------------------------------------------------------------- force-close


def test_force_close_cancels_bracket_then_flattens():
    broker = _SpyBroker(slippage_bps=Decimal("0"))
    session = _session(broker)
    _enter(session)
    fc_ts = datetime(2026, 7, 6, 19, 57, tzinfo=timezone.utc)  # 15:57 ET mid-bar
    tick = SimpleNamespace(
        ts=fc_ts, bars_recent={}, quotes={"MSFT": {"symbol": "MSFT", "price": 101}}
    )

    events = tick_loop._force_close_positions(session, tick)

    # Cancel first, then flatten: no leg can be live while the close fills.
    assert broker.calls[-3:] == [
        ("cancel", "MSFT:exit_stop"),
        ("cancel", "MSFT:exit_target"),
        ("submit", "exit_time"),
    ]
    assert sorted(broker.cancelled) == ["MSFT:exit_stop", "MSFT:exit_target"]
    assert [o["intent"] for o in _orders(events)] == ["exit_time"]
    assert session.brackets() == {}
    assert session.open_positions() == {}

    # A later bar through the old stop sells nothing: the book stays flat.
    assert _fills(_step(session, _bar(1, "98", "99", "90", "91"))) == []
    assert session.open_positions() == {}


def test_run_tick_evaluates_brackets_before_signals(monkeypatch):
    """Wiring: a bar-close tick runs the bracket step (stub data, no network)."""
    session = _session()
    _enter(session)
    bars = [ENTRY_BAR, _bar(1, "98", "99", "94", "95")]
    provider = SimpleNamespace(
        fetch_batch_quote=lambda symbols, provider: [],
        is_signal_bar_close=lambda ts, preset: True,
        fetch_recent_bars=lambda symbols: {"MSFT": bars},
        fetch_session_status=lambda exchange: None,
    )
    monkeypatch.setattr(tick_loop, "_run_techtrade_signals", lambda plan, tick: [])

    events = tick_loop.run_tick(session, T0 + 2 * BAR, provider=provider)

    assert [o["intent"] for o in _orders(events)] == ["exit_stop"]
    assert session.open_positions() == {}


def test_techtrade_plan_carries_its_exit_legs():
    from openbb_fmp_trading.core.brackets import LEG_ORDER

    from .test_techtrade_seams_gh1463 import (
        TestPlanSeam,
        _bars,
        _tick as seam_tick,
    )

    tick = seam_tick({"UP": _bars("UP", 0.05)})
    sig = TestPlanSeam._signal("UP", 0.05, tick)

    plan = tick_loop._build_techtrade_plan(sig, tick)

    assert [o.intent for o in plan.orders] == ["entry"]
    intents = [o.intent for o in plan.exit_orders]
    assert intents and set(intents) <= set(LEG_ORDER)
    assert {"exit_stop", "exit_target"} <= set(intents)
    assert all(o.side == "sell" for o in plan.exit_orders)
    assert plan.time_stop_bars == plan.trade_plan.recommendation.time_stop_bars


# ------------------------------------------- re-entry on a held symbol (G8)


def _assert_bracket_intact(session):
    bracket = session.brackets()["MSFT"]
    assert sorted(bracket.legs) == ["exit_stop", "exit_target"]
    assert all(leg.quantity == QTY for leg in bracket.legs.values())
    return bracket


def _later_tick():
    return _tick(T0 + 2 * BAR, [ENTRY_BAR, _bar(1, "100", "101", "99", "100")])


def test_second_long_on_held_symbol_is_vetoed_and_bracket_intact():
    session = _session()
    _enter(session)
    assert session.risk_manager.open_positions_by_symbol == {"MSFT": QTY}
    before = _assert_bracket_intact(session)

    events = session._process_signal(_open_plan(), _later_tick())

    assert [e.event_type for e in events] == ["veto"]
    assert events[0].payload["reason_code"] == "G8"
    assert session.open_positions() == {"MSFT": QTY}
    assert _assert_bracket_intact(session) is before
    # The original stop still protects the whole position.
    fills = _fills(_step(session, _bar(1, "98", "99", "94", "95")))
    assert [(f["side"], f["fill_qty"]) for f in fills] == [("sell", "10")]
    assert session.open_positions() == {}
    assert session.risk_manager.open_positions_by_symbol == {}


def test_short_signal_on_held_long_is_vetoed_and_bracket_intact():
    session = _session()
    _enter(session)

    events = session._process_signal(_open_plan("short"), _later_tick())

    assert [e.event_type for e in events] == ["veto"]
    assert events[0].payload["reason_code"] == "G8"
    assert session.open_positions() == {"MSFT": QTY}
    _assert_bracket_intact(session)


def test_entry_fill_on_held_symbol_does_not_rearm_bracket():
    """Defence in depth: even if G8 let it through, the bracket is kept."""
    session = _session()
    _enter(session)
    before = _assert_bracket_intact(session)
    session.risk_manager.open_positions_by_symbol.clear()  # simulate a G8 miss

    session._process_signal(_open_plan(), _later_tick())

    assert session.open_positions() == {"MSFT": 2 * QTY}
    assert session.brackets()["MSFT"] is before


def test_symbol_ledger_cleared_when_position_closes():
    session = _session()
    _enter(session)
    _partial_close(session, "4")
    assert session.risk_manager.open_positions_by_symbol == {"MSFT": Decimal("6")}
    _partial_close(session, "6")
    assert session.risk_manager.open_positions_by_symbol == {}


# ------------------------------------------------ stop-out cooldown (#1480)


def _stop_out(session):
    _enter(session)
    bar1 = _bar(1, "98", "99", "94", "95")
    tick = _tick(bar1.ts + BAR, [ENTRY_BAR, bar1])
    events = tick_loop._evaluate_brackets(session, tick)
    assert [o["intent"] for o in _orders(events)] == ["exit_stop"]
    assert session.open_positions() == {}
    return tick


def _reenter(session, ts):
    bars = [_bar(9, "100", "101", "99", "100")]
    return session._process_signal(_open_plan(), _tick(ts, bars))


def test_stop_out_starts_cooldown_in_tick_time():
    session = _session()
    tick = _stop_out(session)
    minutes = session.risk_manager.config.cooldown_after_stopout_min
    assert session.risk_manager.state.cooldowns == {
        "MSFT": tick.ts + timedelta(minutes=minutes)
    }


def test_reentry_inside_cooldown_vetoed_and_after_window_allowed():
    session = _session()
    tick = _stop_out(session)
    minutes = session.risk_manager.config.cooldown_after_stopout_min

    inside = _reenter(session, tick.ts + timedelta(minutes=minutes - 1))
    assert [e.event_type for e in inside] == ["veto"]
    assert inside[0].payload["reason_code"] == "G4"
    assert session.open_positions() == {}

    after = _reenter(session, tick.ts + timedelta(minutes=minutes))
    assert [e.event_type for e in after][-1] == "fill"
    assert session.open_positions() == {"MSFT": QTY}


def test_target_exit_does_not_start_cooldown():
    session = _session()
    _enter(session)
    bar1 = _bar(1, "105", "112", "104", "111")
    tick_loop._evaluate_brackets(session, _tick(bar1.ts + BAR, [ENTRY_BAR, bar1]))
    assert session.open_positions() == {}
    assert session.risk_manager.state.cooldowns == {}
