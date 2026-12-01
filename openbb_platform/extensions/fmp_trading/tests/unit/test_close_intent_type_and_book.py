"""Close-intent exemption keyed on ClosePlan + session book (#1444)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from tests.unit.test_force_close_real_risk_manager import (
    _FC_TS,
    _close,
    _risk_manager,
    _session,
    _tick,
)


def test_dict_close_intent_is_not_exempt():
    d = _risk_manager().propose_trade(
        {"symbol": "MSFT", "intent": "CLOSE_LONG", "notional": Decimal("1")},
        _tick(_FC_TS),
    )
    assert (d.verdict, d.reason_code) == ("REJECTED", "G1")


def test_plain_object_close_intent_is_not_exempt():
    plan = SimpleNamespace(
        symbol="MSFT", intent="CLOSE_SHORT", position_qty=Decimal("-10"),
        orders=[], notional=Decimal("1"),
    )
    try:
        d = _risk_manager().propose_trade(plan, _tick(_FC_TS))
    except TypeError as exc:
        # Not a plan the gates can read: fails closed, never exempted.
        assert "not iterable" in str(exc)
        return
    assert d.verdict == "REJECTED"
    assert d.gate != "close_reduces_only"


def test_close_plan_without_bound_position_book_is_vetoed():
    rm = _risk_manager()
    assert rm.position_book is None
    d = rm.propose_trade(
        _close("MSFT", "CLOSE_LONG", "10", "sell", "10"), _tick(_FC_TS)
    )
    assert (d.verdict, d.reason_code, d.gate) == (
        "REJECTED",
        "GX",
        "close_reduces_only",
    )
    assert "no position book" in d.reason


def test_dict_with_close_intent_runs_g1_to_g8_before_cutoff():
    ts = datetime(2026, 7, 6, 15, 55, tzinfo=timezone.utc)  # 11:55 ET
    plan = {"symbol": "MSFT", "intent": "CLOSE_LONG", "notional": Decimal("10")}
    d = _risk_manager().propose_trade(plan, _tick(ts))
    assert d.gate != "close_reduces_only"


def test_close_plan_stating_more_than_book_is_rejected_by_gx():
    session = _session()
    # Session book is flat; the plan claims a 10-share long.
    d = session.risk_manager.propose_trade(
        _close("MSFT", "CLOSE_LONG", "10", "sell", "10"), _tick(_FC_TS)
    )
    assert (d.verdict, d.reason_code) == ("REJECTED", "GX")


def test_close_plan_within_book_is_approved():
    session = _session()
    session._positions["MSFT"] = Decimal("10")
    d = session.risk_manager.propose_trade(
        _close("MSFT", "CLOSE_LONG", "10", "sell", "10"), _tick(_FC_TS)
    )
    assert d.verdict == "APPROVED"


def test_close_plan_exceeding_smaller_book_is_rejected():
    session = _session()
    session._positions["MSFT"] = Decimal("4")
    d = session.risk_manager.propose_trade(
        _close("MSFT", "CLOSE_LONG", "10", "sell", "10"), _tick(_FC_TS)
    )
    assert (d.verdict, d.reason_code) == ("REJECTED", "GX")
