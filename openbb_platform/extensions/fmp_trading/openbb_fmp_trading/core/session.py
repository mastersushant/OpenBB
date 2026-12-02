"""IntradaySession — market-hours state machine (PRD §8.2, P2.3).

Owns the tick clock, watchlist quote polling cadence, and the session-scoped
journal. Does NOT own signal math (delegated to techtrade — wired in P2.4)
or agent turns (Phase 3).

Chokepoint invariant: every call to ``broker.submit()`` funnels through
``_process_signal()`` → ``RiskManager.propose_trade()``. That single-caller
guarantee is what P7's architecture test (``test_broker_chokepoint.py``)
enforces mechanically — without it the risk gates could be bypassed by
any future contributor who calls ``broker.submit()`` from a new site.

Journal-event style: we use the typed subclasses from
``openbb_fmp_trading.models.journal_events`` (SessionStartEvent, TickEvent,
SessionEndEvent, ...) rather than the generic ``JournalEvent(event_type="x")``
pattern from the plan doc. The subclasses fix event_type at class level so
typos surface at import time; both patterns emit the same wire format.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from openbb_fmp_trading.models.journal_events import (
    FillEvent,
    OrderEvent,
    SessionEndEvent,
    SessionStartEvent,
    VetoEvent,
)
from openbb_fmp_trading.models.plan import DailyPlan


def _utc_now_stamp() -> str:
    """Session-id timestamp helper (kept as a module-level fn for test patching)."""
    return datetime.now(timezone.utc).strftime("s%Y%m%d%H%M%S")


def _order_ref(order, fill) -> str | None:
    """Return the identifier tying an order to its fill.

    techtrade ``Order`` carries no ref; the paper broker stamps each ``Fill``
    with ``order_ref = f"{symbol}:{intent}"``. Prefer the fill's value, else
    derive the same key from the order so unfilled orders journal one too.
    """
    ref = getattr(fill, "order_ref", None) or getattr(order, "ref", None)
    if ref:
        return str(ref)
    symbol = getattr(order, "symbol", None)
    intent = getattr(order, "intent", None)
    return f"{symbol}:{intent}" if symbol and intent else None


#: Fill sides that add to the position; `sell` / `sell_short` subtract.
_LONG_SIDES = frozenset({"buy", "buy_to_cover"})
_SHORT_SIDES = frozenset({"sell", "sell_short"})


@dataclass
class IntradaySession:  # pylint: disable=too-many-instance-attributes
    """Market-hours state machine — see module docstring for chokepoint contract."""

    plan: DailyPlan
    journal: Any  # openbb_core_journal.JournalWriter (J4 / P1.4)
    risk_manager: Any  # RiskManager (Phase 1 P1.2)
    broker: Any  # BrokerInterface — PaperBroker in v1 (P2.4)
    bandwidth: Any  # BandwidthMeter (Phase 1 P1.3)
    session_id: str = field(default_factory=_utc_now_stamp)
    _ticks_processed: int = 0
    _flat_window_open: bool = False
    # Signed position book (+long / -short) derived from the fills this
    # session received. techtrade `PaperBroker` is stateless by design
    # (`positions()` is always `[]`), so the session, as the sole
    # `broker.submit()` caller, is the one place that sees every fill.
    _positions: dict[str, Decimal] = field(default_factory=dict)
    #: Force-close attempts that raised; surfaced in the SessionEndEvent.
    force_close_failures: list[dict[str, str]] = field(default_factory=list)
    #: Last known price per symbol (latest quote, else latest bar close), kept
    #: so a tick with no bars (mid-bar) can still price a closing order (#1467).
    _last_prices: dict[str, Decimal] = field(default_factory=dict)
    #: GICS sector per symbol, learned from the plans that opened them, so a
    #: close (which carries no sector) still decrements the right one (#1464).
    _symbol_sectors: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Emit SessionStartEvent as soon as the session is constructed.

        Doing this in __post_init__ (rather than a separate .start() call)
        means the journal has a session_start marker for every IntradaySession
        that ever existed — including ones that crash before their first
        tick. That guarantee is what makes the P7 golden-test replay work.
        """
        # GX close_reduces_only checks closes against this session's own book.
        self.risk_manager.position_book = self.open_positions
        self.journal.write(
            SessionStartEvent(
                ts=datetime.now(timezone.utc),
                session_id=self.session_id,
                payload={
                    # Wire-protocol key stays `date` (external contract for
                    # journal consumers). Python attribute is
                    # `plan.trading_date` (renamed from `date` because the
                    # field name shadowed the imported `datetime.date` under
                    # `from __future__ import annotations`; see #744).
                    "date": str(self.plan.trading_date),
                    "watchlist": list(self.plan.watchlist),
                    "preset": self.plan.preset,
                    "agent_backend": self.plan.agent_backend,
                },
            )
        )

    def emit(self, event: Any) -> None:
        """Single journal-write funnel. Every tick-loop event lands here.

        Kept trivial on purpose: any accounting (rate limiting, sampling,
        redaction) can be added here later without touching the tick loop.
        """
        self.journal.write(event)
        self._ticks_processed += 1

    def close(self, flat_at_close: bool) -> None:
        """Emit SessionEndEvent. Called by the session runner at market close
        or on abnormal shutdown.
        """
        self.journal.write(
            SessionEndEvent(
                ts=datetime.now(timezone.utc),
                session_id=self.session_id,
                payload={
                    "flat_at_close": flat_at_close,
                    "total_ticks": self._ticks_processed,
                    "open_positions": {
                        sym: str(qty) for sym, qty in self.open_positions().items()
                    },
                    "force_close_failures": list(self.force_close_failures),
                },
            )
        )

    def note_prices(self, tick: Any) -> None:
        """Remember the latest known price per symbol from ``tick`` (#1467).

        Bar closes are recorded first and quotes override them, so the stored
        value is the freshest observation. Never raises on odd shapes.
        """
        for symbol, bars in (getattr(tick, "bars_recent", None) or {}).items():
            price = _to_decimal(getattr(bars[-1], "close", None)) if bars else None
            if price is not None:
                self._last_prices[symbol] = price
        for symbol, quote in (getattr(tick, "quotes", None) or {}).items():
            raw = (
                quote.get("price")
                if isinstance(quote, dict)
                else getattr(quote, "price", None)
            )
            price = _to_decimal(raw)
            if price is not None:
                self._last_prices[symbol] = price

    def _fallback_bar(self, symbol: str, tick: Any) -> dict[str, Any]:
        """Synthesize a flat one-price bar when the tick carries no bars (#1467).

        Price: this tick's quote, else the last known price. With neither, raise
        loudly: a closing order must never be silently dropped or guessed. The
        force-close path records the error in ``force_close_failures`` and
        retries next tick.
        """
        self.note_prices(tick)
        price = self._last_prices.get(symbol)
        if price is None:
            raise RuntimeError(
                f"no price available for {symbol} (no bars, quote or earlier "
                "price seen this session); cannot price the order"
            )
        return {
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "timestamp": tick.ts,
        }

    def open_positions(self) -> dict[str, Decimal]:
        """Return the non-flat signed positions (+long / -short) from booked fills."""
        return {sym: qty for sym, qty in self._positions.items() if qty != 0}

    def _book_fill(self, fill: Any) -> None:
        """Apply a broker fill to the session's signed position book.

        Only fills with a known side and a numeric quantity are booked, so a
        malformed fill can never corrupt the book with a guessed sign.
        """
        side = getattr(fill, "side", None)
        symbol = getattr(fill, "symbol", None)
        raw_qty = getattr(fill, "quantity", None)
        if not isinstance(symbol, str) or side not in _LONG_SIDES | _SHORT_SIDES:
            return
        if not isinstance(raw_qty, (Decimal, int, float, str)):
            return
        try:
            qty = Decimal(str(raw_qty))
        except InvalidOperation:
            return
        signed = qty if side in _LONG_SIDES else -qty
        self._positions[symbol] = self._positions.get(symbol, Decimal(0)) + signed

    def _note_sector(self, plan: Any) -> None:
        """Remember the plan's sector for its symbol (else the session resolver's).

        Only a resolver the session already holds is consulted (never created
        here), so no profile fetch is triggered at fill time.
        """
        symbol = _plan_field(plan, "symbol")
        if not isinstance(symbol, str) or symbol in self._symbol_sectors:
            return
        sector = _plan_field(plan, "sector")
        if not isinstance(sector, str):
            resolver = vars(self).get("_sector_resolver")
            sector = resolver(symbol) if callable(resolver) else None
        if isinstance(sector, str) and sector:
            self._symbol_sectors[symbol] = sector

    def _sync_sector_ledger(self) -> None:
        """Rebuild ``RiskManager.open_positions_by_sector`` from the book (#1464).

        Units are G5's own: the NUMBER of open positions (symbols with a
        non-flat book entry) per sector, compared with
        ``max_positions_per_sector``; not notional. Rebuilt from the book after
        every fill, so entries add, closes (signal or force-close) subtract and
        a sector with no open symbols is dropped. Symbols with no known sector
        are not counted (G5 skips them).
        """
        ledger = getattr(self.risk_manager, "open_positions_by_sector", None)
        if not isinstance(ledger, dict):
            return
        counts: dict[str, int] = {}
        for symbol in self.open_positions():
            sector = self._symbol_sectors.get(symbol)
            if sector:
                counts[sector] = counts.get(sector, 0) + 1
        ledger.clear()
        ledger.update(counts)

    def _process_signal(self, plan: Any, tick: Any) -> list[Any]:
        """Run one plan through risk and the broker (the ONLY ``broker.submit()`` caller).

        Chokepoint contract (PRD §8.6 / P7): every proposed order funnels
        through ``RiskManager.propose_trade()`` here — no other path submits.
        Enforced by ``tests/architecture/test_broker_chokepoint.py`` which
        greps for ``broker.submit(`` and asserts this method is the sole
        call site. Adding a second call site anywhere in the codebase must
        break that architecture test — that's the whole point.

        Flow per tick with an approved plan:
          1. RiskManager evaluates 8 gates → TradeDecision(APPROVED|REJECTED)
          2. If REJECTED: emit one VetoEvent with reason_code (G1..G8), return.
             No broker call. No further events.
          3. If APPROVED: emit one PlanEvent (informational — no PlanEvent
             typed subclass yet, use OrderEvent for each order below).
          4. For each order in plan.orders: broker.submit(order, bar=tick's
             latest bar for the symbol) → emit OrderEvent, then FillEvent
             iff the broker returned a fill.

        Bar selection: uses the last element of
        ``tick.bars_recent[plan.symbol]`` — the tick's most-recent 5-min bar
        for the traded symbol. This is what PaperBroker uses for the
        next-bar-open fill simulation (see techtrade #78 / P2.6 golden test).

        Args:
            plan:  A TradePlan-like object with ``.symbol``, ``.intent``, and
                   ``.orders`` (each order has ``.symbol``, ``.qty``,
                   ``.intent``). We don't type this strictly here so the
                   session stays decoupled from ``openbb_techtrade`` schema
                   churn — the chokepoint invariant is what matters.
            tick:  A TickData-like object with ``.ts`` and
                   ``.bars_recent[symbol]``.

        Returns:
            The list of emitted events in wire order (also emitted through
            ``self.emit()`` so the journal has them). Returning the list
            makes wiring tests trivial — they can assert on shape without
            introspecting the journal mock.
        """
        events: list[Any] = []
        decision = self.risk_manager.propose_trade(plan, tick)
        if decision.verdict == "REJECTED":
            veto = VetoEvent(
                ts=tick.ts,
                session_id=self.session_id,
                payload={
                    "reason_code": decision.reason_code,
                    "gate": decision.gate,
                    "reason": decision.reason,
                    "plan_symbol": getattr(plan, "symbol", None),
                    "plan_intent": getattr(plan, "intent", None),
                },
            )
            events.append(veto)
            self.emit(veto)
            return events

        # APPROVED path: submit every order in the plan through the broker.
        # No PlanEvent subclass — we emit one OrderEvent per order which
        # gives higher-fidelity attribution than a single plan-level event.
        self._note_sector(plan)
        bars_for_symbol = tick.bars_recent.get(plan.symbol) or []
        latest_bar = bars_for_symbol[-1] if bars_for_symbol else None
        if latest_bar is None and plan.orders:
            # Non-bar-close tick (no bars): price from quote / last known (#1467).
            latest_bar = self._fallback_bar(plan.symbol, tick)

        for order in plan.orders:
            fill = self.broker.submit(order, bar=latest_bar)
            order_ref = _order_ref(order, fill)
            order_event = OrderEvent(
                ts=tick.ts,
                session_id=self.session_id,
                payload={
                    "order_ref": order_ref,
                    "symbol": getattr(order, "symbol", None),
                    "side": getattr(order, "side", None),
                    "qty": str(getattr(order, "qty", getattr(order, "quantity", ""))),
                    "intent": getattr(order, "intent", None),
                },
            )
            events.append(order_event)
            self.emit(order_event)
            if fill is not None:
                self._book_fill(fill)
                self._sync_sector_ledger()
                fill_event = FillEvent(
                    ts=tick.ts,
                    session_id=self.session_id,
                    payload={
                        "order_ref": order_ref,
                        # symbol/side are additive (#147): the PositionLedger
                        # needs them and real fills carry both.
                        "symbol": getattr(fill, "symbol", None)
                        or getattr(order, "symbol", None),
                        "side": getattr(fill, "side", None)
                        or getattr(order, "side", None),
                        "fill_price": str(getattr(fill, "price", "")),
                        "fill_qty": str(
                            getattr(fill, "qty", getattr(fill, "quantity", ""))
                        ),
                        "commission": str(getattr(fill, "commission", "")),
                    },
                )
                events.append(fill_event)
                self.emit(fill_event)
        return events


def _plan_field(plan: Any, name: str) -> Any:
    """Read ``name`` from a plan that may be a Mapping or an attribute object."""
    try:
        if isinstance(plan, Mapping):
            return plan.get(name)
        return getattr(plan, name, None)
    except (KeyError, AttributeError):
        return None


def _to_decimal(value: Any) -> Decimal | None:
    """Coerce a price to a positive Decimal, or None when unusable."""
    if value is None:
        return None
    try:
        out = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return out if out.is_finite() and out > 0 else None
