"""#147: TickSummary, AlertLog and PositionLedger sheets (paper/demo data only)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal

import pytest

pytest.importorskip("openpyxl")
pytest.importorskip("openbb_techtrade")

from openbb_fmp_trading.models.journal_events import (  # noqa: E402
    AlertFiredEvent,
    FillEvent,
    TickEvent,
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


def _tick(minute: int, mode: str = "normal") -> TickEvent:
    return TickEvent(
        ts=_ts(minute),
        session_id="s",
        payload={"watchlist_size": 10, "quotes_fetched": 10, "mode": mode},
    )


def _fill(minute: int, side: str, qty: str, price: str) -> FillEvent:
    return FillEvent(
        ts=_ts(minute),
        session_id="s",
        payload={
            # Exact keys of IntradaySession._process_signal's FillEvent.
            "order_ref": None,
            "symbol": "DEMO",
            "side": side,
            "fill_price": price,
            "fill_qty": qty,
            "commission": "0",
        },
    )


def _build(tmp_path, events):
    from openpyxl import load_workbook

    out = tmp_path / "end_of_day.xlsx"
    build_workbook(
        "s", events, SessionMetrics(realized_pnl=Decimal("0")), out
    )
    return load_workbook(out)


def _write_alerts(tmp_path, *, active=True):
    state = tmp_path / "state"
    state.mkdir()
    (state / "alerts.json").write_text(
        json.dumps(
            [
                {
                    "id": "a-1",
                    "spec": {
                        "kind": "price_threshold",
                        "symbol": "DEMO",
                        "crosses": "up",
                        "price": "100",
                    },
                    "created_at": "2026-07-13T13:00:00Z",
                    "is_active": active,
                    "fired_count": 2,
                    "session_id": None,
                }
            ]
        ),
        encoding="utf-8",
    )


def test_tick_summary_sheet(tmp_path):
    wb = _build(tmp_path, [_tick(0), _tick(5, "conservation"), _tick(10)])
    ws = wb["TickSummary"]
    assert [c.value for c in ws[1]] == [
        "ts", "watchlist_size", "quotes_fetched", "mode",
    ]
    assert ws.max_row == 4
    assert ws[3][3].value == "conservation"
    assert ws[2][1].value == 10 and ws[2][2].value == 10


def test_alert_log_reads_store_and_journal(tmp_path):
    _write_alerts(tmp_path)
    fired = AlertFiredEvent(
        ts=_ts(3),
        session_id="s",
        payload={"alert_id": "a-1", "symbol": "DEMO", "condition": "price 101 crossed above 100"},
    )
    ws = _build(tmp_path, [fired])["AlertLog"]
    assert [c.value for c in ws[1]] == [
        "ts", "alert_id", "symbol", "condition", "status", "fired_count",
    ]
    assert ws.max_row == 3
    assert ws[2][4].value == "fired"
    assert ws[3][1].value == "a-1"
    assert ws[3][3].value == "price crosses up 100"
    assert ws[3][4].value == "active"
    assert ws[3][5].value == 2


def test_position_ledger_running_position(tmp_path):
    events = [
        _fill(1, "buy", "100", "10"),
        _fill(2, "buy", "100", "20"),
        _fill(3, "sell", "150", "30"),
    ]
    ws = _build(tmp_path, events)["PositionLedger"]
    assert [c.value for c in ws[1]] == [
        "ts", "symbol", "side", "qty", "fill_price", "position_qty", "avg_cost",
        "commission",
    ]
    assert ws.max_row == 4
    assert [ws[r][5].value for r in (2, 3, 4)] == ["100", "200", "50"]
    assert [ws[r][6].value for r in (2, 3, 4)] == ["10", "15", "15"]


def test_empty_sheets_warn_loudly(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        wb = _build(tmp_path, [])
    msgs = " ".join(r.getMessage() for r in caplog.records)
    for sheet in ("TickSummary", "AlertLog", "PositionLedger"):
        assert f"{sheet} sheet is empty" in msgs
        assert wb[sheet].max_row == 1


def test_corrupt_alert_store_warns(tmp_path, caplog):
    state = tmp_path / "state"
    state.mkdir()
    (state / "alerts.json").write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _build(tmp_path, [])
    assert any("cannot read alerts store" in r.getMessage() for r in caplog.records)
