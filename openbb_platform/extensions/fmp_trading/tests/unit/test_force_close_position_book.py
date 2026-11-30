"""Force-close against the REAL techtrade PaperBroker (#1440 review F1, F2).

``PaperBroker`` is stateless (``positions()`` is always ``[]``), so the session
keeps its own position book from the fills ``_process_signal`` receives. These
tests drive the real broker end to end: open a long and a short, force-close,
and require the book to end flat with the closing fills journaled.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from openbb_fmp_trading.models.market_data import IntradayBar
from openbb_techtrade.execution.broker import PaperBroker
from openbb_techtrade.models import Order

_TS = datetime(2026, 7, 6, 19, 55, tzinfo=timezone.utc)  # 15:55 ET


def _plan():
    from openbb_fmp_trading.models.config import RiskConfig
    from openbb_fmp_trading.models.plan import DailyPlan

    return DailyPlan(
        as_of=datetime(2026, 7, 6, 13, 0, tzinfo=timezone.utc),
        trading_date=date(2026, 7, 6),
        watchlist=["MSFT", "AAPL"],
        preset="intraday_momentum",
        alerts=[],
        session_risk=RiskConfig(),
        thesis="force-close book",
        agent_backend="none",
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


def _session(broker):
    from openbb_fmp_trading.core.session import IntradaySession

    rm = MagicMock()
    rm.propose_trade.return_value = SimpleNamespace(
        verdict="APPROVED", reason_code=None, gate=None, reason=None
    )
    return IntradaySession(
        plan=_plan(), journal=MagicMock(), risk_manager=rm,
        broker=broker, bandwidth=MagicMock(),
    )


def _open(session, symbol: str, side: str, qty: str) -> None:
    order = Order(
        symbol=symbol, side=side, quantity=Decimal(qty),
        order_type="market", intent="entry",
    )
    plan = SimpleNamespace(symbol=symbol, intent="OPEN", orders=[order])
    session._process_signal(plan, _tick(_TS - timedelta(hours=4)))


def _journaled(session, event_type: str) -> list:
    return [
        c.args[0] for c in session.journal.write.call_args_list
        if getattr(c.args[0], "event_type", None) == event_type
    ]


def test_session_book_tracks_real_fills():
    session = _session(PaperBroker())
    _open(session, "MSFT", "buy", "10")
    _open(session, "AAPL", "sell_short", "5")
    assert session.open_positions() == {
        "MSFT": Decimal("10"), "AAPL": Decimal("-5"),
    }


def test_force_close_flattens_long_and_short_with_real_paper_broker():
    from openbb_fmp_trading.core import tick_loop

    session = _session(PaperBroker())
    _open(session, "MSFT", "buy", "10")
    _open(session, "AAPL", "sell_short", "5")

    tick_loop._force_close_positions(session, _tick(_TS))

    assert session.open_positions() == {}
    assert session.force_close_failures == []
    closing = {
        f.payload["symbol"]: f.payload
        for f in _journaled(session, "fill")
        if f.ts == _TS
    }
    assert closing["MSFT"]["side"] == "sell"
    assert closing["AAPL"]["side"] == "buy_to_cover"
    # F2: the journal carries the real ``Fill.quantity``.
    assert closing["MSFT"]["fill_qty"] == "10"
    assert closing["AAPL"]["fill_qty"] == "5"


def test_force_close_failure_is_loud_and_in_session_result(caplog):
    from openbb_fmp_trading.core import tick_loop

    session = _session(PaperBroker())
    _open(session, "MSFT", "buy", "10")
    session.broker = MagicMock()
    session.broker.positions.return_value = []
    session.broker.submit.side_effect = RuntimeError("broker outage")

    with caplog.at_level(logging.ERROR):
        tick_loop._force_close_positions(session, _tick(_TS))

    assert session.open_positions() == {"MSFT": Decimal("10")}
    assert [f["symbol"] for f in session.force_close_failures] == ["MSFT"]
    assert "broker outage" in session.force_close_failures[0]["error"]
    assert any(r.levelno >= logging.ERROR for r in caplog.records)

    session.close(flat_at_close=False)
    end = _journaled(session, "session_end")[0]
    assert end.payload["open_positions"] == {"MSFT": "10"}
    assert end.payload["force_close_failures"][0]["symbol"] == "MSFT"
