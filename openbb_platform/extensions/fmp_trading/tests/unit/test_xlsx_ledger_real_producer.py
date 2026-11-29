"""#147 review fixes: PositionLedger fed by the REAL session producer.

Events come from ``IntradaySession._process_signal`` with a real techtrade
``Order`` and ``PaperBroker`` (no synthetic payload keys), plus join,
ordering, unknown-side and formula-injection coverage.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

pytest.importorskip("openpyxl")
pytest.importorskip("openbb_techtrade")

from openbb_fmp_trading.models.journal_events import (  # noqa: E402
    AlertFiredEvent,
    FillEvent,
    OrderEvent,
)
from openbb_fmp_trading.models.report import SessionMetrics  # noqa: E402
from openbb_fmp_trading.reporting.xlsx_builder import build_workbook  # noqa: E402

LOGGER = "openbb_fmp_trading.reporting.xlsx_builder"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("TECHTRADE_EXPORT_ALLOW_ABSOLUTE", "1")
    monkeypatch.setenv("OPENBB_FMP_TRADING_STATE_DIR", str(tmp_path / "state"))


def _ts(minute: int) -> datetime:
    return datetime(2026, 7, 13, 14, minute, tzinfo=timezone.utc)


class _SessionBroker:
    """Adapts techtrade's PaperBroker.submit(order, candle) to the session's
    ``submit(order, bar=...)`` call; fills and orders stay REAL objects."""

    def __init__(self, inner):
        self._inner = inner

    def submit(self, order, bar=None):
        return self._inner.submit(order, bar)


def _session():
    from openbb_fmp_trading.core.session import IntradaySession
    from openbb_fmp_trading.models.config import RiskConfig
    from openbb_fmp_trading.models.plan import DailyPlan
    from openbb_techtrade.execution.broker import PaperBroker

    plan = DailyPlan(
        as_of=datetime(2026, 7, 13, 13, 25, tzinfo=timezone.utc),
        trading_date=date(2026, 7, 13),
        watchlist=["DEMO"],
        preset="intraday_momentum",
        alerts=[],
        session_risk=RiskConfig(),
        thesis="real producer",
        agent_backend="none",
    )
    rm = MagicMock()
    rm.propose_trade.return_value = MagicMock(verdict="APPROVED")
    return IntradaySession(
        plan=plan,
        journal=MagicMock(),
        risk_manager=rm,
        broker=_SessionBroker(PaperBroker(slippage_bps=Decimal("0"))),
        bandwidth=MagicMock(),
    )


def _real_events(steps):
    """Run (minute, side, qty, open) steps through the real session."""
    from openbb_techtrade.models import Order

    session = _session()
    out = []
    for minute, side, qty, open_ in steps:
        order = Order(symbol="DEMO", side=side, quantity=Decimal(qty), intent="entry")
        bar = {"open": open_, "high": open_, "low": open_, "timestamp": _ts(minute)}
        tick = MagicMock(ts=_ts(minute), bars_recent={"DEMO": [bar]})
        plan = MagicMock(symbol="DEMO", intent="entry", orders=[order])
        out.extend(session._process_signal(plan, tick))
    return out


def _build(tmp_path, events):
    from openpyxl import load_workbook

    out = tmp_path / "eod.xlsx"
    build_workbook("s", events, SessionMetrics(realized_pnl=Decimal("0")), out)
    return load_workbook(out)


def _rows(ws):
    return [[c.value for c in r] for r in ws.iter_rows(min_row=2)]


def test_real_producer_sell_reduces_position(tmp_path):
    events = _real_events(
        [(1, "buy", "100", "10"), (2, "buy", "100", "20"), (3, "sell", "150", "30")]
    )
    rows = _rows(_build(tmp_path, events)["PositionLedger"])
    assert [r[1] for r in rows] == ["DEMO"] * 3
    assert [r[2] for r in rows] == ["buy", "buy", "sell"]
    assert [r[5] for r in rows] == ["100", "200", "50"]


def _order(minute, ref, sym, side=None):
    p = {"order_ref": ref, "symbol": sym, "qty": "10", "intent": "entry"}
    if side:
        p["side"] = side
    return OrderEvent(ts=_ts(minute), session_id="s", payload=p)


def _bare_fill(minute, ref, qty="10", price="5"):
    return FillEvent(
        ts=_ts(minute),
        session_id="s",
        payload={
            "order_ref": ref,
            "fill_price": price,
            "fill_qty": qty,
            "commission": "0",
        },
    )


def test_fill_joined_to_order_by_order_ref(tmp_path):
    events = [
        _order(1, "r1", "AAA", "buy"),
        _bare_fill(1, "r1"),
        _order(2, "r2", "AAA", "sell"),
        _bare_fill(2, "r2", qty="4"),
    ]
    rows = _rows(_build(tmp_path, events)["PositionLedger"])
    assert [(r[1], r[2], r[5]) for r in rows] == [
        ("AAA", "buy", "10"),
        ("AAA", "sell", "6"),
    ]


def test_unknown_side_is_skipped_with_warning(tmp_path, caplog):
    events = [_order(1, "r1", "AAA"), _bare_fill(1, "r1")]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        ws = _build(tmp_path, events)["PositionLedger"]
    assert ws.max_row == 1
    assert any("unknown side" in r.getMessage() for r in caplog.records)


def test_rows_sorted_by_ts_then_sequence(tmp_path):
    events = [
        _order(5, "r2", "AAA", "sell"),
        _bare_fill(5, "r2", qty="4"),
        _order(1, "r1", "AAA", "buy"),
        _bare_fill(1, "r1"),
    ]
    rows = _rows(_build(tmp_path, events)["PositionLedger"])
    assert [r[2] for r in rows] == ["buy", "sell"]
    assert rows[1][5] == "6"


def test_same_ts_keeps_journal_sequence(tmp_path):
    events = [
        _order(1, "r1", "AAA", "buy"),
        _bare_fill(1, "r1", qty="10"),
        _order(1, "r2", "AAA", "sell"),
        _bare_fill(1, "r2", qty="10"),
    ]
    rows = _rows(_build(tmp_path, events)["PositionLedger"])
    assert [r[5] for r in rows] == ["10", "0"]


def test_commission_column_and_avg_cost_excludes_fees(tmp_path):
    ev = FillEvent(
        ts=_ts(1),
        session_id="s",
        payload={
            "symbol": "AAA",
            "side": "buy",
            "fill_qty": "10",
            "fill_price": "5",
            "commission": "1.5",
        },
    )
    ws = _build(tmp_path, [ev])["PositionLedger"]
    assert [c.value for c in ws[1]][-2:] == ["avg_cost", "commission"]
    assert ws[2][6].value == "5" and ws[2][7].value == "1.5"


def test_formula_injection_neutralised(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "alerts.json").write_text(
        json.dumps(
            [
                {
                    "id": '=HYPERLINK("http://x","c")',
                    "spec": {
                        "kind": "price_threshold",
                        "symbol": "+SUM(1)",
                        "crosses": "up",
                        "price": "1",
                    },
                    "created_at": "2026-07-13T13:00:00Z",
                    "is_active": True,
                    "fired_count": 0,
                }
            ]
        ),
        encoding="utf-8",
    )
    fired = AlertFiredEvent(
        ts=_ts(3),
        session_id="s",
        payload={"alert_id": "@cmd", "symbol": "-1", "condition": "=1+1"},
    )
    ws = _build(tmp_path, [fired])["AlertLog"]
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, str):
                assert cell.data_type == "s", cell.value
                assert not cell.value.startswith(("=", "+", "-", "@")), cell.value
    assert ws[3][1].value == "'=HYPERLINK(\"http://x\",\"c\")"
