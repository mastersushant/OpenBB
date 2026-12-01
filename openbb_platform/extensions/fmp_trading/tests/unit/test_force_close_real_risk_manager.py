"""Force-close with the REAL RiskManager + PaperBroker (#1440 review round 2).

C1: the G1 flat-by-close cutoff rejected every plan, so force-close never
flattened anything once the real RiskManager was wired in. Close intents
must pass the open-risk gates, but can never add exposure. C2: repeated
failures for one symbol are deduplicated with an attempt count.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from openbb_fmp_trading.models.market_data import IntradayBar
from openbb_techtrade.execution.broker import PaperBroker
from openbb_techtrade.models import Order

_FC_TS = datetime(2026, 7, 6, 19, 55, tzinfo=timezone.utc)  # 15:55 ET
_OPEN_TS = datetime(2026, 7, 6, 15, 55, tzinfo=timezone.utc)  # 11:55 ET


class _EntryPlan(dict):
    """Mapping for the RiskManager plus attribute access for the session."""

    __getattr__ = dict.__getitem__


def _risk_manager():
    from openbb_fmp_trading.core.risk_manager import RiskManager
    from openbb_fmp_trading.models.config import RiskConfig

    return RiskManager(config=RiskConfig(), starting_equity=Decimal("100000"))


def _bound_risk_manager(book=None):
    """RiskManager with a bound position book (GX fails closed without one)."""
    rm = _risk_manager()
    held = {"MSFT": Decimal("10"), "AAPL": Decimal("-5")} if book is None else book
    rm.position_book = lambda: held
    return rm


def _session(broker=None):
    from openbb_fmp_trading.core.session import IntradaySession
    from openbb_fmp_trading.models.config import RiskConfig
    from openbb_fmp_trading.models.plan import DailyPlan

    plan = DailyPlan(
        as_of=datetime(2026, 7, 6, 13, 0, tzinfo=timezone.utc),
        trading_date=date(2026, 7, 6),
        watchlist=["MSFT", "AAPL"],
        preset="intraday_momentum",
        alerts=[],
        session_risk=RiskConfig(),
        thesis="force-close real risk manager",
        agent_backend="none",
    )
    return IntradaySession(
        plan=plan, journal=MagicMock(), risk_manager=_risk_manager(),
        broker=broker or PaperBroker(), bandwidth=MagicMock(),
    )


def _bar(symbol: str, px: str, ts: datetime) -> IntradayBar:
    p = Decimal(px)
    return IntradayBar(
        symbol=symbol, interval="5min", ts=ts, open=p,
        high=p + Decimal("1"), low=p - Decimal("1"), close=p, volume=1000,
    )


def _tick(ts: datetime):
    return SimpleNamespace(
        ts=ts,
        bars_recent={
            "MSFT": [_bar("MSFT", "430", ts - timedelta(minutes=5))],
            "AAPL": [_bar("AAPL", "212", ts - timedelta(minutes=5))],
        },
    )


def _entry(symbol: str, side: str, qty: str, px: str) -> _EntryPlan:
    order = Order(
        symbol=symbol, side=side, quantity=Decimal(qty),
        order_type="market", intent="entry",
    )
    return _EntryPlan(
        symbol=symbol, intent="OPEN", orders=[order],
        notional=Decimal(qty) * Decimal(px),
    )


def _vetoes(events) -> list:
    return [e for e in events if getattr(e, "event_type", None) == "veto"]


def test_e2e_real_risk_manager_force_close_ends_flat():
    from openbb_fmp_trading.core import tick_loop
    from openbb_fmp_trading.core.flat_by_close import WindowState, enter_flat_window

    session = _session()
    for plan in (_entry("MSFT", "buy", "10", "430"),
                 _entry("AAPL", "sell_short", "5", "212")):
        assert not _vetoes(session._process_signal(plan, _tick(_OPEN_TS)))
    assert session.open_positions() == {"MSFT": Decimal("10"), "AAPL": Decimal("-5")}

    assert enter_flat_window(_FC_TS) == WindowState.FORCE_CLOSE
    events = tick_loop._force_close_positions(session, _tick(_FC_TS))

    assert not _vetoes(events)
    assert session.open_positions() == {}
    assert session.force_close_failures == []


def test_new_entry_after_cutoff_still_rejected_by_g1():
    session = _session()
    events = session._process_signal(_entry("MSFT", "buy", "10", "430"), _tick(_FC_TS))
    vetoes = _vetoes(events)
    assert [v.payload["reason_code"] for v in vetoes] == ["G1"]
    assert session.open_positions() == {}


def _close(symbol, intent, position_qty, side, qty):
    from openbb_fmp_trading.core.risk_manager import ClosePlan

    order = Order(
        symbol=symbol, side=side, quantity=Decimal(qty),
        order_type="market", intent="exit_time",
    )
    return ClosePlan(
        symbol=symbol, intent=intent,
        position_qty=Decimal(position_qty), orders=[order],
    )


def test_close_intent_passes_g1_cutoff():
    d = _bound_risk_manager().propose_trade(
        _close("MSFT", "CLOSE_LONG", "10", "sell", "10"), _tick(_FC_TS)
    )
    assert d.verdict == "APPROVED"


def test_close_cannot_exceed_open_position():
    d = _bound_risk_manager().propose_trade(
        _close("MSFT", "CLOSE_LONG", "10", "sell", "11"), _tick(_FC_TS)
    )
    assert (d.verdict, d.reason_code) == ("REJECTED", "GX")


def test_close_side_must_reduce_position():
    rm = _bound_risk_manager()
    for plan in (
        _close("MSFT", "CLOSE_LONG", "10", "buy", "10"),  # adds to the long
        _close("AAPL", "CLOSE_SHORT", "-5", "sell_short", "5"),  # adds to short
        _close("MSFT", "CLOSE_SHORT", "10", "buy", "10"),  # intent vs book sign
    ):
        d = rm.propose_trade(plan, _tick(_FC_TS))
        assert (d.verdict, d.reason_code) == ("REJECTED", "GX"), plan


def test_bare_mapping_close_intent_is_not_exempt_and_rejected():
    d = _risk_manager().propose_trade(
        {"symbol": "MSFT", "intent": "CLOSE_LONG", "notional": Decimal("1")},
        _tick(_FC_TS),
    )
    assert (d.verdict, d.reason_code) == ("REJECTED", "G1")


def test_rejected_close_is_failure_not_done_and_retried():
    from openbb_fmp_trading.core import tick_loop

    session = _session()
    session._process_signal(_entry("MSFT", "buy", "10", "430"), _tick(_OPEN_TS))
    real_propose = session.risk_manager.propose_trade
    session.risk_manager.propose_trade = MagicMock(
        return_value=SimpleNamespace(
            verdict="REJECTED", reason_code="G1", gate="flat_by_close",
            reason="cutoff",
        )
    )
    for _ in range(3):
        tick_loop._force_close_positions(session, _tick(_FC_TS))

    assert session.open_positions() == {"MSFT": Decimal("10")}
    # C2: one entry per symbol, latest reason + attempt count.
    assert len(session.force_close_failures) == 1
    failure = session.force_close_failures[0]
    assert failure["symbol"] == "MSFT"
    assert failure["attempts"] == "3"
    assert "G1" in failure["error"]

    session.risk_manager.propose_trade = real_propose
    tick_loop._force_close_positions(session, _tick(_FC_TS))
    assert session.open_positions() == {}


def test_none_fill_is_failure_and_retried():
    from openbb_fmp_trading.core import tick_loop

    session = _session()
    session._process_signal(_entry("MSFT", "buy", "10", "430"), _tick(_OPEN_TS))
    real_broker = session.broker
    session.broker = MagicMock()
    session.broker.submit.return_value = None

    tick_loop._force_close_positions(session, _tick(_FC_TS))
    assert [f["symbol"] for f in session.force_close_failures] == ["MSFT"]

    session.broker = real_broker
    tick_loop._force_close_positions(session, _tick(_FC_TS))
    assert session.open_positions() == {}
