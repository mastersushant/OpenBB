"""Force-close must flatten on non-bar-close ticks too (#1467).

On a mid-bar tick ``tick.bars_recent`` is empty, so the real ``PaperBroker`` has
no bar to price against. The session prices the closing order from the tick's
quote, else the last price it saw. With no price at all it fails LOUDLY (a
``force_close_failures`` entry plus an ERROR log, retried next tick); it never
crashes the tick and never invents a price.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from openbb_techtrade.execution.broker import PaperBroker

from .test_force_close_position_book import _TS, _bar, _open, _session, _tick

_MID_BAR = _TS + timedelta(minutes=2)  # 15:57 ET, not a 5-min boundary


def _mid_bar_tick(ts, quotes=None):
    return SimpleNamespace(ts=ts, bars_recent={}, quotes=quotes or {})


def _fills_at(session, ts):
    return {
        c.args[0].payload["symbol"]: c.args[0].payload
        for c in session.journal.write.call_args_list
        if getattr(c.args[0], "event_type", None) == "fill" and c.args[0].ts == ts
    }


def test_mid_bar_cutoff_flattens_from_quote():
    from openbb_fmp_trading.core import tick_loop

    session = _session(PaperBroker())
    _open(session, "MSFT", "buy", "10")
    tick = _mid_bar_tick(_MID_BAR, {"MSFT": SimpleNamespace(price=Decimal("431"))})

    tick_loop._force_close_positions(session, tick)

    assert session.open_positions() == {}
    assert session.force_close_failures == []
    fill = _fills_at(session, _MID_BAR)["MSFT"]
    assert Decimal(fill["fill_price"]) == Decimal("431") * Decimal("0.9995")


def test_mid_bar_cutoff_flattens_from_last_known_price():
    from openbb_fmp_trading.core import tick_loop

    session = _session(PaperBroker())
    _open(session, "MSFT", "buy", "10")
    _open(session, "AAPL", "sell_short", "5")
    session.note_prices(_tick(_TS - timedelta(minutes=5)))  # saw bars earlier

    tick_loop._force_close_positions(session, _mid_bar_tick(_MID_BAR))

    assert session.open_positions() == {}
    assert session.force_close_failures == []
    fills = _fills_at(session, _MID_BAR)
    # Last bar close 430 for MSFT; the sell slips down 5 bps.
    assert Decimal(fills["MSFT"]["fill_price"]) == Decimal("430") * Decimal("0.9995")


def test_cutoff_exactly_on_bar_close_uses_the_bar():
    from openbb_fmp_trading.core import tick_loop

    session = _session(PaperBroker())
    _open(session, "MSFT", "buy", "10")
    tick = _tick(_TS)
    tick.bars_recent["MSFT"] = [_bar("MSFT", "440", _TS - timedelta(minutes=5))]
    tick.quotes = {"MSFT": SimpleNamespace(price=Decimal("999"))}  # must be ignored

    tick_loop._force_close_positions(session, tick)

    assert session.open_positions() == {}
    fill = _fills_at(session, _TS)["MSFT"]
    assert Decimal(fill["fill_price"]) == Decimal("440") * Decimal("0.9995")


def test_no_price_for_one_symbol_is_loud_and_does_not_block_others(caplog):
    from openbb_fmp_trading.core import tick_loop

    session = _session(PaperBroker())
    _open(session, "MSFT", "buy", "10")
    _open(session, "AAPL", "buy", "5")
    session._last_prices.clear()
    tick = _mid_bar_tick(_MID_BAR, {"MSFT": {"symbol": "MSFT", "price": 431}})

    with caplog.at_level(logging.ERROR):
        tick_loop._force_close_positions(session, tick)  # must not raise

    assert session.open_positions() == {"AAPL": Decimal("5")}
    assert [f["symbol"] for f in session.force_close_failures] == ["AAPL"]
    assert "no price available" in session.force_close_failures[0]["error"]
    assert any(r.levelno >= logging.ERROR for r in caplog.records)

    # Retried next tick; a quote then arrives and it flattens.
    tick2 = _mid_bar_tick(
        _MID_BAR + timedelta(seconds=5),
        {"AAPL": SimpleNamespace(price=Decimal("212"))},
    )
    tick_loop._force_close_positions(session, tick2)
    assert session.open_positions() == {}
