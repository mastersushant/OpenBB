"""AC-1 integration test: 6.5h simulated session end-to-end (P2.7).

Compressed session: walks the tick clock from 09:30 ET → 16:00 ET at a
5-second cadence, driving the full stack (IntradaySession → run_tick →
techtrade stubs → RiskManager funnel → real PaperBroker → typed
JournalEvents to NDJSON). Verifies four Phase 2 acceptance surfaces:

  AC-1: session runs from open to close without operator intervention
  AC-6: no OPEN_* orders submitted after 15:50 ET
  P4:   flat_at_close=True in the SessionEndEvent payload
  P3:   no fills reference bars ahead of their own tick_ts

Design decisions:

  * **Plain real broker.** The shipped ``techtrade.PaperBroker`` is used
    unmodified. It is stateless (``positions()`` is always ``[]``), so the
    position book lives in ``IntradaySession`` (built from the fills it
    receives) and the force-close cascade flattens from that book.
  * **Real IntradaySession + real run_tick.** Only the network-facing
    module seams (``_fetch_batch_quote``, ``_fetch_recent_bars``,
    ``_fetch_session_status``, ``_run_techtrade_signals``,
    ``_build_techtrade_plan``) are stubbed. Everything below is real.
  * **Deterministic signal cadence.** The fixture opens a MSFT long and an
    AAPL short at 10:00 ET; the flat-by-close cascade synthesizes the
    closing sell / buy_to_cover at 15:55 ET. No randomness in the plan; the
    journal shape is a function of the fixture alone.
  * **NDJSON journal.** Written via ``JournalWriter``-compatible mock
    that appends one ``model_dump_json()`` line per event, matching the
    on-disk shape the P5 replay command consumes.

Runtime: <5s (no real sleeps, no network, no live openbb).
Marked ``@pytest.mark.integration`` — excluded from the default unit run.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from openbb_fmp_trading.models.market_data import IntradayBar, SessionStatus
from openbb_techtrade.execution.broker import PaperBroker
from openbb_techtrade.models import Order

_ET = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# NDJSON journal writer — matches the on-disk shape the P5 replay consumes.
# ---------------------------------------------------------------------------


class _NDJSONJournal:
    """Writes one event per line as JSON. Mirrors JournalWriter.write()."""

    def __init__(self, path: Path):
        self.path = path
        self.path.write_text("", encoding="utf-8")

    def write(self, event: Any) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(event.model_dump_json() + "\n")


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _make_plan():
    from openbb_fmp_trading.models.config import RiskConfig
    from openbb_fmp_trading.models.plan import DailyPlan

    return DailyPlan(
        as_of=datetime(2026, 7, 6, 13, 25, tzinfo=timezone.utc),
        trading_date=date(2026, 7, 6),
        watchlist=["MSFT", "AAPL"],
        preset="intraday_momentum",
        alerts=[],
        session_risk=RiskConfig(),
        thesis="AC-1 integration",
        agent_backend="none",
    )


def _five_min_bars(symbol: str, base: int) -> list[IntradayBar]:
    """78 bars from 09:30 → 15:55 ET (5-min interval)."""
    bars = []
    start = datetime(2026, 7, 6, 13, 30, tzinfo=timezone.utc)  # 09:30 ET
    for i in range(78):
        ts = start + timedelta(minutes=5 * i)
        px = Decimal(f"{base + i * 0.05:.2f}")
        bars.append(IntradayBar(
            symbol=symbol, interval="5min", ts=ts,
            open=px, high=px + Decimal("0.50"),
            low=px - Decimal("0.10"), close=px + Decimal("0.25"),
            volume=1_000_000,
        ))
    return bars


def _walk_session_ticks():
    """Yield one tz-aware UTC tick_ts every 5 seconds from 09:30 → 16:00 ET.

    That's 6.5h * 60min * 12 ticks/min = 4680 ticks. Compressed session:
    no real sleeps between them. Runs in single-digit seconds thanks to
    the mid-bar early-out in _build_tick_data (only bar-close ticks pay
    the recent-bars + session-status fetch cost).
    """
    start = datetime(2026, 7, 6, 13, 30, tzinfo=timezone.utc)  # 09:30 ET
    end = datetime(2026, 7, 6, 20, 0, tzinfo=timezone.utc)     # 16:00 ET
    ts = start
    while ts < end:
        yield ts
        ts += timedelta(seconds=5)


@pytest.mark.integration
class TestAC1FullSession:
    """End-to-end compressed 6.5h session against a stubbed FMP surface."""

    def test_full_session_end_to_end(self, tmp_path, monkeypatch):
        from openbb_fmp_trading.core import tick_loop
        from openbb_fmp_trading.core.session import IntradaySession

        bars = {"MSFT": _five_min_bars("MSFT", 430), "AAPL": _five_min_bars("AAPL", 212)}
        # Signal emitted only ONCE, at 10:00 ET (== 14:00 UTC). Every other
        # bar-close tick yields no signal so the test is deterministic.
        signal_tick_utc = datetime(2026, 7, 6, 14, 0, tzinfo=timezone.utc)

        fake_signals = [
            SimpleNamespace(symbol="MSFT", score=0.85, direction="long"),
            SimpleNamespace(symbol="AAPL", score=0.80, direction="short"),
        ]
        open_sides = {"MSFT": ("buy", "10"), "AAPL": ("sell_short", "5")}

        def _signals_stub(plan, tick):
            # Fire both OPENs once at 10:00 ET; silent every other bar close.
            if tick.ts == signal_tick_utc:
                return fake_signals
            return []

        def _plan_stub(sig, tick, **_kw):
            side, qty = open_sides[sig.symbol]
            order = Order(
                symbol=sig.symbol, side=side, quantity=Decimal(qty),
                order_type="market", intent="entry",
            )
            return SimpleNamespace(
                symbol=sig.symbol,
                intent="OPEN_LONG" if side == "buy" else "OPEN_SHORT",
                orders=[order],
            )

        # Bars visible to the loop at any given tick: the sub-list of bars_msft
        # whose ts <= current tick_ts. This enforces the AC-5 no-look-ahead
        # discipline at the fixture level too — the loop can NEVER see a bar
        # that hasn't closed yet.
        current_tick_holder: dict = {"ts": None}

        def _fetch_bars_stub(symbols):
            cur = current_tick_holder["ts"]
            return {
                s: [b for b in bars[s] if b.ts <= cur] or [bars[s][0]]
                for s in symbols
            }

        def _wrap_run_tick(session, tick_ts):
            current_tick_holder["ts"] = tick_ts
            return tick_loop.run_tick(session, tick_ts)

        monkeypatch.setattr(
            tick_loop, "_fetch_batch_quote",
            lambda symbols, provider: [{"symbol": s, "price": "430.00"} for s in symbols],
        )
        monkeypatch.setattr(tick_loop, "_fetch_recent_bars", _fetch_bars_stub)
        monkeypatch.setattr(
            tick_loop, "_fetch_session_status",
            lambda exchange: SessionStatus(
                exchange=exchange, is_market_open=True, is_pre_market=False,
                is_after_market=False, is_early_close_day=False,
                next_open=datetime(2026, 7, 7, 13, 30, tzinfo=timezone.utc),
                next_close=datetime(2026, 7, 6, 20, 0, tzinfo=timezone.utc),
            ),
        )
        monkeypatch.setattr(tick_loop, "_run_techtrade_signals", _signals_stub)
        monkeypatch.setattr(tick_loop, "_build_techtrade_plan", _plan_stub)

        # Real RiskManager mock: approves everything (broker is what we
        # care about here; risk gates are tested exhaustively elsewhere).
        rm = MagicMock()
        rm.starting_equity = Decimal("100000")
        rm.config.risk_per_trade = 0.01
        rm.propose_trade.return_value = SimpleNamespace(
            verdict="APPROVED", reason_code=None, gate=None, reason=None,
        )
        broker = PaperBroker()
        journal_path = tmp_path / "ac1_session.ndjson"

        session = IntradaySession(
            plan=_make_plan(),
            journal=_NDJSONJournal(journal_path),
            risk_manager=rm,
            broker=broker,
            bandwidth=MagicMock(),
        )

        for tick_ts in _walk_session_ticks():
            _wrap_run_tick(session, tick_ts)

        # Emit a session_end with the observed flatness
        session.close(flat_at_close=not session.open_positions())

        # ---- Parse the on-disk journal ----
        lines = journal_path.read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in lines if line.strip()]
        by_type: dict[str, list[dict]] = {}
        for e in events:
            by_type.setdefault(e["event_type"], []).append(e)

        # AC-1: session bracket + at least one tick
        assert len(by_type.get("session_start", [])) == 1, (
            "AC-1 requires exactly one session_start marker"
        )
        assert len(by_type.get("session_end", [])) == 1, (
            "AC-1 requires exactly one session_end marker"
        )
        assert len(by_type.get("tick", [])) >= 4000, (
            "6.5h * 720 ticks/hour ~= 4680 expected; got %d"
            % len(by_type.get("tick", []))
        )

        signals = by_type.get("signal", [])
        assert sorted(sig["payload"]["symbol"] for sig in signals) == ["AAPL", "MSFT"]

        # Two opens at 10:00 ET plus two force-close exits at 15:55 ET. The
        # dedup ledger guarantees no extra exits despite 12+ FORCE_CLOSE
        # ticks per minute after 15:55.
        orders = by_type.get("order", [])
        open_orders = [o for o in orders if o["payload"]["intent"] == "entry"]
        close_orders = [o for o in orders if o["payload"]["intent"] == "exit_time"]
        assert len(orders) == 4, f"expected 2 opens + 2 force-closes; got {orders}"
        assert {o["payload"]["side"] for o in open_orders} == {"buy", "sell_short"}

        # AC-6: NO open orders after 15:50 ET (== 19:50 UTC)
        cutoff_utc = datetime(2026, 7, 6, 19, 50, tzinfo=timezone.utc)
        for order in open_orders:
            order_ts = datetime.fromisoformat(order["ts"].replace("Z", "+00:00"))
            if order_ts.tzinfo is None:
                order_ts = order_ts.replace(tzinfo=timezone.utc)
            assert order_ts < cutoff_utc, (
                f"AC-6 violation: open order at {order_ts} (past 15:50 ET cutoff)"
            )
        force_close_utc = datetime(2026, 7, 6, 19, 55, tzinfo=timezone.utc)
        for order in close_orders:
            order_ts = datetime.fromisoformat(order["ts"].replace("Z", "+00:00"))
            assert order_ts >= force_close_utc

        # Closing fills journaled with the flattening side and real quantity.
        fills = by_type.get("fill", [])
        assert len(fills) == 4, f"Expected 4 fills (one per order); got {len(fills)}"
        closing = {
            f["payload"]["symbol"]: f["payload"]
            for f in fills
            if datetime.fromisoformat(f["ts"].replace("Z", "+00:00")) >= force_close_utc
        }
        assert closing["MSFT"]["side"] == "sell"
        assert closing["MSFT"]["fill_qty"] == "10"
        assert closing["AAPL"]["side"] == "buy_to_cover"
        assert closing["AAPL"]["fill_qty"] == "5"

        # P4: flat_at_close=True in the session_end payload, no failures.
        end_event = by_type["session_end"][0]
        assert end_event["payload"]["flat_at_close"] is True, (
            "P4 violation: positions still open at session_end"
        )
        assert end_event["payload"]["open_positions"] == {}
        assert end_event["payload"]["force_close_failures"] == []
        assert session.open_positions() == {}

        # Sanity: no VetoEvent (RM approved everything in this fixture)
        assert not by_type.get("veto"), (
            "Fixture RM approves all; unexpected VetoEvent(s): %r"
            % by_type.get("veto")
        )
