"""G5 trips in a live session: the session keeps the sector ledger (#1464).

Real RiskManager + real PaperBroker + synthetic bars; no network. The ledger
``RiskManager.open_positions_by_sector`` counts OPEN POSITIONS per sector (the
unit G5 compares with ``max_positions_per_sector``), not notional.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

from openbb_fmp_trading.core import tick_loop
from openbb_fmp_trading.core.risk_manager import ClosePlan, RiskManager
from openbb_fmp_trading.core.session import IntradaySession
from openbb_fmp_trading.models import RiskConfig
from openbb_techtrade.execution.broker import PaperBroker
from openbb_techtrade.models import Order

from tests.unit import test_techtrade_seams_gh1463 as seams
from tests.unit.test_techtrade_seams_gh1463 import (  # noqa: F401
    _bars,
    _offline,
    _tick,
)

TECH, ENERGY = "Information Technology", "Energy"
SECTORS = {"T1": TECH, "T2": TECH, "T3": TECH, "E1": ENERGY}
SYMBOLS = list(SECTORS)


def _session():
    # Loosen G6/G7 so only the sector cap (G5) can veto these synthetic plans.
    config = RiskConfig(
        max_position_size_pct_equity=1000.0, max_notional_pct_equity=10000.0
    )
    rm = RiskManager(config=config, starting_equity=Decimal("100000"))
    session = IntradaySession(
        plan=seams._daily_plan(SYMBOLS),
        journal=MagicMock(),
        risk_manager=rm,
        broker=PaperBroker(),
        bandwidth=MagicMock(),
    )
    return session, rm, _tick({s: _bars(s, 0.05) for s in SYMBOLS})


def _open(session, tick, symbol):
    sig = seams.TestPlanSeam._signal(symbol, 0.05, tick)
    plan = tick_loop._build_techtrade_plan(sig, tick, sector_lookup=SECTORS.get)
    assert plan is not None and plan.sector == SECTORS[symbol]
    return plan, session._process_signal(plan, tick)


def _close(session, tick, symbol):
    qty = session.open_positions()[symbol]
    plan = ClosePlan(
        symbol=symbol,
        intent="CLOSE_LONG",
        position_qty=qty,
        orders=[
            Order(
                symbol=symbol,
                side="sell",
                quantity=qty,
                order_type="market",
                intent="exit_signal",
            )
        ],
    )
    return session._process_signal(plan, tick)


def _vetoes(events):
    return [e.payload["reason_code"] for e in events if e.event_type == "veto"]


def _fills(events):
    return [e for e in events if e.event_type == "fill"]


def test_cap_trips_after_n_entries_and_other_sector_passes():
    session, rm, tick = _session()
    assert rm.config.max_positions_per_sector == 2

    for sym in ("T1", "T2"):
        _, events = _open(session, tick, sym)
        assert _fills(events) and not _vetoes(events)
    assert rm.open_positions_by_sector == {TECH: 2}

    _, events = _open(session, tick, "T3")
    assert _vetoes(events) == ["G5"]
    assert "T3" not in session.open_positions()
    assert rm.open_positions_by_sector == {TECH: 2}

    _, events = _open(session, tick, "E1")
    assert _fills(events) and not _vetoes(events)
    assert rm.open_positions_by_sector == {TECH: 2, ENERGY: 1}


def test_close_frees_sector_capacity_and_empty_sector_is_removed():
    session, rm, tick = _session()
    _open(session, tick, "T1")
    _open(session, tick, "T2")

    assert _fills(_close(session, tick, "T1"))
    assert rm.open_positions_by_sector == {TECH: 1}

    _, events = _open(session, tick, "T3")
    assert _fills(events) and not _vetoes(events)
    assert rm.open_positions_by_sector == {TECH: 2}

    _open(session, tick, "E1")
    assert rm.open_positions_by_sector == {TECH: 2, ENERGY: 1}
    _close(session, tick, "E1")
    assert ENERGY not in rm.open_positions_by_sector


def test_force_close_clears_the_ledger():
    session, rm, tick = _session()
    for sym in ("T1", "T2", "E1"):
        _open(session, tick, sym)
    assert rm.open_positions_by_sector == {TECH: 2, ENERGY: 1}

    tick_loop._force_close_positions(session, tick)

    assert session.open_positions() == {}
    assert rm.open_positions_by_sector == {}
