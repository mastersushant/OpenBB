"""Contract tests: the tick loop's default TechTrade seams against real TechTrade (#1463).

The other tick-loop tests replace ``_run_techtrade_signals`` and
``_build_techtrade_plan`` with fakes, so a signature mismatch with TechTrade
went unnoticed (the loop called ``obb.techtrade.signals(bars=...)`` and
``obb.techtrade.plan(signal=, tick=)``, neither of which exists). These tests
call the REAL default seams with the REAL ``openbb_techtrade.engine``
functions on synthetic 5-minute bars. No network: ``openbb`` is replaced by
a module whose ``obb`` raises on any attribute, and TechTrade's own live
history fetchers are patched to fail.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from openbb_fmp_trading.core import tick_loop
from openbb_fmp_trading.models.market_data import IntradayBar
from openbb_fmp_trading.models.session_state import TickData
from openbb_techtrade.models import MoverSignal, Order

# 11:00 ET on Monday 2026-07-06 (a regular XNYS session), on a 5-min close.
TICK_TS = datetime(2026, 7, 6, 15, 0, tzinfo=timezone.utc)
N_BARS = 240


def _bars(symbol: str, slope: float, end: datetime = TICK_TS) -> list[IntradayBar]:
    """``N_BARS`` closed 5-min bars ending at ``end`` with a steady trend."""
    out = []
    for i in range(N_BARS):
        ts = end - timedelta(minutes=5 * (N_BARS - i))
        # Alternating noise whose last tick follows the trend.
        wiggle = 0.15 if (i % 2) == (slope > 0) else -0.15
        close = Decimal(str(round(100 + slope * i + wiggle, 2)))
        out.append(
            IntradayBar(
                symbol=symbol,
                interval="5min",
                ts=ts,
                open=close - Decimal("0.05"),
                high=close + Decimal("0.30"),
                low=close - Decimal("0.30"),
                close=close,
                volume=1000 + 10 * i,
            )
        )
    return out


def _forming_bar(symbol: str, close: str) -> IntradayBar:
    """Return the bar that opens at the tick: not closed yet, so never scored."""
    price = Decimal(close)
    return IntradayBar(
        symbol=symbol,
        interval="5min",
        ts=TICK_TS,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=10_000_000,
    )


def _tick(bars_by_symbol) -> TickData:
    return TickData(ts=TICK_TS, quotes={}, bars_recent=bars_by_symbol)


def _daily_plan(watchlist, preset="intraday_momentum"):
    from openbb_fmp_trading.models.config import RiskConfig
    from openbb_fmp_trading.models.plan import DailyPlan

    return DailyPlan(
        as_of=datetime(2026, 7, 6, 13, 0, tzinfo=timezone.utc),
        trading_date=date(2026, 7, 6),
        watchlist=list(watchlist),
        preset=preset,
        alerts=[],
        session_risk=RiskConfig(),
        thesis="techtrade seam contract",
        agent_backend="none",
    )


class _NoObb:
    """Any ``obb.<route>`` access fails: the seams must stay in-process."""

    def __getattr__(self, name):
        raise AssertionError(f"tick-loop TechTrade seam touched obb.{name}")


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No ``obb`` and no TechTrade live history fetch."""
    fake = types.ModuleType("openbb")
    fake.obb = _NoObb()
    monkeypatch.setitem(sys.modules, "openbb", fake)

    def _no_fetch(*_args, **_kwargs):
        raise AssertionError("TechTrade fetched its own history")

    from openbb_techtrade.engine import indicators, plan, signals

    monkeypatch.setattr(indicators, "_default_ohlcv_fetcher", _no_fetch)
    monkeypatch.setattr(signals, "_default_panel_fetcher", _no_fetch)
    monkeypatch.setattr(plan, "_default_level_fetcher", _no_fetch)


class TestSignalsSeam:
    """``_run_techtrade_signals(plan, tick)`` scores the session's own bars."""

    def test_scores_session_bars_with_real_engine(self):
        tick = _tick({"UP": _bars("UP", 0.05), "DOWN": _bars("DOWN", -0.05)})

        signals = tick_loop._run_techtrade_signals(_daily_plan(["UP", "DOWN"]), tick)

        assert all(isinstance(s, MoverSignal) for s in signals)
        by_symbol = {s.symbol: s for s in signals}
        assert set(by_symbol) == {"UP", "DOWN"}
        assert by_symbol["UP"].score > by_symbol["DOWN"].score
        assert by_symbol["UP"].direction == "long"
        assert by_symbol["DOWN"].direction == "short"
        assert by_symbol["UP"].as_of == date(2026, 7, 6)
        assert by_symbol["UP"].votes, "signal must carry vote attribution"

    def test_forming_bar_is_not_scored(self):
        closed = _bars("UP", 0.05)
        base = tick_loop._run_techtrade_signals(
            _daily_plan(["UP"]), _tick({"UP": closed})
        )
        with_forming = tick_loop._run_techtrade_signals(
            _daily_plan(["UP"]),
            _tick({"UP": [*closed, _forming_bar("UP", "40.00")]}),
        )

        assert with_forming[0].score == base[0].score

    def test_symbol_without_closed_bars_is_skipped(self):
        tick = _tick({"UP": _bars("UP", 0.05), "NEW": [_forming_bar("NEW", "5")]})

        signals = tick_loop._run_techtrade_signals(
            _daily_plan(["UP", "NEW", "MISSING"]), tick
        )

        assert [s.symbol for s in signals] == ["UP"]

    def test_techtrade_preset_passes_through(self):
        tick = _tick({"UP": _bars("UP", 0.05)})

        signals = tick_loop._run_techtrade_signals(
            _daily_plan(["UP"], preset="mean_revert"), tick
        )

        assert signals[0].symbol == "UP"

    def test_unknown_preset_fails_loudly(self):
        with pytest.raises(ValueError, match="Unknown preset"):
            tick_loop._run_techtrade_signals(
                _daily_plan(["UP"], preset="no_such_preset"),
                _tick({"UP": _bars("UP", 0.05)}),
            )


class TestPlanSeam:
    """``_build_techtrade_plan(signal, tick)`` returns a chokepoint-ready plan."""

    @staticmethod
    def _signal(symbol, slope, tick):
        signals = tick_loop._run_techtrade_signals(_daily_plan([symbol]), tick)
        assert signals[0].direction == ("long" if slope > 0 else "short")
        return signals[0]

    def test_long_plan_carries_real_orders_and_risk_fields(self):
        tick = _tick({"UP": _bars("UP", 0.05)})
        sig = self._signal("UP", 0.05, tick)

        plan = tick_loop._build_techtrade_plan(sig, tick)

        assert isinstance(plan, Mapping)
        assert plan.symbol == plan["symbol"] == "UP"
        assert plan.intent == "OPEN_LONG"
        assert plan.get("sector") is None
        assert plan.orders and all(isinstance(o, Order) for o in plan.orders)
        entry = plan.orders[0]
        assert entry.intent == "entry"
        assert entry.side == "buy"
        assert entry.symbol == "UP"
        last_close = tick.bars_recent["UP"][-1].close
        assert plan.trade_plan.recommendation.entry_price == last_close
        assert plan["notional"] == entry.quantity * last_close
        assert plan["notional"] > 0

    def test_short_plan_intent(self):
        tick = _tick({"DOWN": _bars("DOWN", -0.05)})
        sig = self._signal("DOWN", -0.05, tick)

        plan = tick_loop._build_techtrade_plan(sig, tick)

        assert plan.intent == "OPEN_SHORT"
        assert plan.orders[0].side == "sell_short"

    def test_entry_uses_last_closed_bar_not_forming_bar(self):
        closed = _bars("UP", 0.05)
        tick = _tick({"UP": [*closed, _forming_bar("UP", "40.00")]})
        sig = self._signal("UP", 0.05, tick)

        plan = tick_loop._build_techtrade_plan(sig, tick)

        assert plan.trade_plan.recommendation.entry_price == closed[-1].close

    def test_flat_signal_yields_no_plan(self):
        tick = _tick({"UP": _bars("UP", 0.05)})
        sig = self._signal("UP", 0.05, tick).model_copy(update={"direction": "flat"})

        assert tick_loop._build_techtrade_plan(sig, tick) is None

    def test_too_short_history_yields_no_plan(self):
        short = _bars("UP", 0.05)[-5:]
        tick = _tick({"UP": short})
        sig = MoverSignal(
            symbol="UP",
            segment="custom",
            as_of=date(2026, 7, 6),
            score=0.6,
            direction="long",
            votes=[],
            rank_in_segment=1,
        )

        assert tick_loop._build_techtrade_plan(sig, tick) is None

    def test_plan_passes_real_risk_manager(self):
        from openbb_fmp_trading.core.risk_manager import RiskManager
        from openbb_fmp_trading.models.config import RiskConfig

        tick = _tick({"UP": _bars("UP", 0.05)})
        plan = tick_loop._build_techtrade_plan(self._signal("UP", 0.05, tick), tick)
        rm = RiskManager(config=RiskConfig(), starting_equity=Decimal("100000000"))

        decision = rm.propose_trade(plan, tick)

        assert decision.verdict == "APPROVED", decision.reason


def _e2e_session(monkeypatch, symbol, slope):
    """Real seams + real RiskManager + real PaperBroker; stubbed market data."""
    from openbb_fmp_trading.core.risk_manager import RiskManager
    from openbb_fmp_trading.core.session import IntradaySession
    from openbb_fmp_trading.models.config import RiskConfig
    from openbb_techtrade.execution.broker import PaperBroker

    closed = _bars(symbol, slope)
    bars = {symbol: [*closed, _forming_bar(symbol, str(closed[-1].close))]}
    monkeypatch.setattr(
        tick_loop,
        "_fetch_batch_quote",
        lambda symbols, provider: [{"symbol": s, "price": "112.00"} for s in symbols],
    )
    monkeypatch.setattr(tick_loop, "_fetch_recent_bars", lambda symbols: bars)
    monkeypatch.setattr(tick_loop, "_fetch_session_status", lambda exchange: None)
    return IntradaySession(
        plan=_daily_plan([symbol]),
        journal=MagicMock(),
        # Sized on this equity and risk fraction; small enough for the G6 cap.
        risk_manager=RiskManager(
            config=RiskConfig(risk_per_trade=0.0005),
            starting_equity=Decimal("1000000"),
        ),
        broker=PaperBroker(),
        bandwidth=MagicMock(),
    )


@pytest.mark.parametrize(
    ("symbol", "slope", "direction", "sign"),
    [("UP", 0.05, "long", 1), ("DOWN", -0.05, "short", -1)],
)
def test_run_tick_end_to_end_with_real_seams(
    monkeypatch, symbol, slope, direction, sign
):
    """Bar-close tick: only the entry leg is submitted; net position is +/-qty."""
    from openbb_fmp_trading.models.journal_events import (
        FillEvent,
        OrderEvent,
        SignalEvent,
    )

    session = _e2e_session(monkeypatch, symbol, slope)

    events = tick_loop.run_tick(session, TICK_TS)

    signal_events = [e for e in events if isinstance(e, SignalEvent)]
    assert [e.payload["symbol"] for e in signal_events] == [symbol]
    assert signal_events[0].payload["direction"] == direction
    orders = [e for e in events if isinstance(e, OrderEvent)]
    # #1465: exit legs are NOT submitted with the entry (market exits fill on
    # the same bar and would leave the account net opposite the signal).
    assert [o.payload["intent"] for o in orders] == ["entry"]
    fills = [e for e in events if isinstance(e, FillEvent)]
    assert len(fills) == 1, "only the entry leg must fill against the fresh bar"
    qty = fills[0].payload["fill_qty"]
    assert session.open_positions() == {symbol: sign * Decimal(str(qty))}


def test_flat_by_close_flattens_entry_position(monkeypatch):
    """A later FORCE_CLOSE tick closes the position the entry tick opened."""
    session = _e2e_session(monkeypatch, "UP", 0.05)
    tick_loop.run_tick(session, TICK_TS)
    assert session.open_positions()["UP"] > 0

    # 15:55 ET (EDT) on the same day: a bar-close tick inside the FORCE_CLOSE
    # window (bars are only fetched on bar-close ticks, and a fill needs one).
    tick_loop.run_tick(session, datetime(2026, 7, 6, 19, 55, tzinfo=timezone.utc))

    assert session.open_positions() == {}


class TestSessionSizing:
    """Plans are sized on the session's equity and risk fraction (#1463)."""

    @staticmethod
    def _plan(tick, sig, **kwargs):
        return tick_loop._build_techtrade_plan(sig, tick, **kwargs)

    def test_shares_scale_with_session_equity(self):
        tick = _tick({"UP": _bars("UP", 0.05)})
        sig = TestPlanSeam._signal("UP", 0.05, tick)

        default = self._plan(tick, sig)
        small = self._plan(tick, sig, account_size=Decimal("50000"))
        large = self._plan(tick, sig, account_size=Decimal("400000"))

        qty = {
            name: p.trade_plan.position_size
            for name, p in (("default", default), ("small", small), ("large", large))
        }
        assert qty["default"] > 0
        assert qty["large"] > qty["default"] > qty["small"] > 0
        # Floor-division sizing: 4x equity gives ~4x shares.
        assert abs(qty["large"] - 4 * qty["default"]) <= 4
        assert large.orders[0].quantity == large.trade_plan.position_size

    def test_shares_scale_with_risk_fraction(self):
        tick = _tick({"UP": _bars("UP", 0.05)})
        sig = TestPlanSeam._signal("UP", 0.05, tick)

        base = self._plan(tick, sig, risk=0.01)
        double = self._plan(tick, sig, risk=0.02)

        assert double.trade_plan.position_size > base.trade_plan.position_size

    def test_sizing_inputs_come_from_session_risk_manager(self):
        from openbb_fmp_trading.core.risk_manager import RiskManager
        from openbb_fmp_trading.models.config import RiskConfig

        manager = RiskManager(
            config=RiskConfig(risk_per_trade=0.005),
            starting_equity=Decimal("250000"),
        )
        session = types.SimpleNamespace(risk_manager=manager)

        assert tick_loop._sizing_inputs(session) == (Decimal("250000"), 0.005)
