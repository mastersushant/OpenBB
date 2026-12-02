"""RiskManager — 8-gate trade admission (PRD §8).

Every proposed trade funnels through :meth:`RiskManager.propose_trade`. No
path bypasses it — the chokepoint CI test (§8.6) lands in Phase 2 alongside
IntradaySession. This module ships the gate logic + tests only.

Gate order (PRD §8.2) matters — first REJECT wins, short-circuits the rest:
    G1 flat_by_close           — no new opens after cutoff (default 15:50 ET)
    G2 max_open_positions      — already at max concurrent open positions
    G3 day_dd_pct_breach       — day drawdown exceeds day_dd_pct
    G4 per_symbol_cooldown     — symbol in cooldown after a stopout
    G5 sector_cap              — sector at max_positions_per_sector
    G6 max_position_size       — single position exceeds equity-pct limit
    G7 total_notional_cap      — total notional exceeds equity-pct cap
    G8 duplicate_position      — already long the symbol; block additional

Every REJECTED TradeDecision carries reason_code ∈ {G1..G8} and gate name
so journal filters can attribute exactly which rule fired. Every proposed
plan is echoed back on the TradeDecision.plan field for audit trail.

Close intents (#1440): G1..G8 all guard OPENING risk (their docstrings: "no
new opens", "concurrent open positions", "prevents deepening the hole",
"cooldown after a stopout", "sector cap", "position size", "total notional",
"blocking additional long"). A position-reducing close (intent CLOSE_LONG /
CLOSE_SHORT, see :class:`ClosePlan`) therefore skips them and runs only
    GX close_reduces_only     — every order must reduce the stated open
                                position (correct side, total qty <= |position|)
so a close can never add or flip exposure.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from decimal import Decimal
from typing import Any

import exchange_calendars as xcals

from openbb_fmp_trading.models import RiskConfig, RiskState, TickData, TradeDecision

# Phase 2 replaces this alias with openbb_techtrade.models.TradePlan once the
# tick loop wires techtrade signals -> RiskManager. Staying loose here keeps
# P1.3 free of a techtrade dep; propose_trade() only reads plan["symbol"],
# plan["notional"], and plan.get("sector") — a Mapping is enough.
TradePlan = Mapping[str, Any]

#: Plan intents that only reduce an existing position.
CLOSE_INTENTS = frozenset({"CLOSE_LONG", "CLOSE_SHORT"})
_CLOSE_SIDE = {"CLOSE_LONG": "sell", "CLOSE_SHORT": "buy_to_cover"}


class _PlanMapping(Mapping[str, Any]):
    """Read-only Mapping view over a plan dataclass's ``_KEYS`` fields.

    The Mapping is what :meth:`RiskManager.propose_trade` reads; the same
    fields as attributes are what ``IntradaySession._process_signal`` reads.
    """

    _KEYS: tuple[str, ...] = ()

    def __getitem__(self, key: str) -> Any:
        """Return a plan field by key."""
        if key not in self._KEYS:
            raise KeyError(key)
        return getattr(self, key)

    def __iter__(self) -> Iterator[str]:
        """Iterate over plan field names."""
        return iter(self._KEYS)

    def __len__(self) -> int:
        """Return the number of plan fields."""
        return len(self._KEYS)


@dataclass(frozen=True, eq=False)
class ClosePlan(_PlanMapping):
    """A position-reducing exit plan (force-close / flatten).

    ``position_qty`` is the signed open position being closed (positive
    long, negative short); the GX guard checks every order against it.
    """

    symbol: str
    intent: str
    position_qty: Decimal
    orders: list[Any]

    _KEYS = ("symbol", "intent", "position_qty", "orders")


@dataclass(frozen=True, eq=False)
class OpenPlan(_PlanMapping):
    """A position-opening plan built from a TechTrade ``TradePlan`` (#1463).

    ``notional`` is entry price times shares, for the G6 / G7 caps.
    ``sector`` is ``None`` until the session resolves one (G5 then skips).
    ``trade_plan`` keeps the full TechTrade plan for audit; it is an
    attribute only, not a Mapping key. ``exit_orders`` holds the plan's
    protective legs (``exit_stop`` / ``exit_target`` / ``exit_time``) and
    ``time_stop_bars`` its holding window: the session arms them as a bracket
    once the entry fills (#1465). Neither is submitted with the entry, nor a
    Mapping key.
    """

    symbol: str
    intent: str
    notional: Decimal
    orders: list[Any]
    sector: str | None = None
    trade_plan: Any = None
    exit_orders: list[Any] = field(default_factory=list)
    time_stop_bars: int | None = None

    _KEYS = ("symbol", "intent", "notional", "sector", "orders")


def _plan_intent(plan: Any) -> Any:
    """Return the close intent only for a genuine :class:`ClosePlan` (#1444).

    A dict or plain object carrying CLOSE_LONG / CLOSE_SHORT is not a close
    plan and gets no exemption: it runs G1..G8 like any opening plan.
    """
    if isinstance(plan, ClosePlan):
        return plan.intent
    return None


@dataclass
class RiskManager:
    """Single source of truth on trade admission. Session-scoped."""

    config: RiskConfig
    starting_equity: Decimal
    exchange: str = "NASDAQ"
    state: RiskState = field(
        default_factory=lambda: RiskState(
            ts=datetime.now(timezone.utc),
            gates_active=["G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8"],
            gates_tripped_today=[],
            cooldowns={},
            flat_by_close_window_open=False,
            day_dd_pct=0.0,
            open_position_count=0,
            max_open_positions=5,
        )
    )
    # Session-scoped ledgers (mutated by IntradaySession callbacks in P2):
    open_positions_by_symbol: dict[str, Decimal] = field(default_factory=dict)
    open_positions_by_sector: dict[str, int] = field(default_factory=dict)
    total_notional: Decimal = Decimal("0")
    day_pnl: Decimal = Decimal("0")
    #: The owning session's signed position book (+long / -short). When
    #: bound (``IntradaySession`` does it), GX checks closes against it
    #: rather than the ``position_qty`` the plan states (#1444).
    position_book: Callable[[], Mapping[str, Decimal]] | None = None

    def propose_trade(self, plan: TradePlan, tick: TickData) -> TradeDecision:
        """Run gates G1..G8 in order; return first REJECT or an APPROVED decision.

        The gate order matches PRD §8.2 exactly. Do NOT reorder without
        updating the PRD — the order encodes safety priorities (flat-by-close
        beats everything; day-DD before per-symbol; etc.).

        Close intents (:data:`CLOSE_INTENTS`) skip the open-risk gates and
        run only the GX ``close_reduces_only`` guard instead.
        """
        if _plan_intent(plan) in CLOSE_INTENTS:
            gates: tuple[Any, ...] = (self._gx_close_reduces_only,)
        else:
            gates = (
                self._g1,
                self._g2,
                self._g3,
                self._g4,
                self._g5,
                self._g6,
                self._g7,
                self._g8,
            )
        for gate in gates:
            decision = gate(plan, tick)
            if decision is not None:
                # Deduplicate reason_code additions — a gate can fire many times
                # a day but shows up once in gates_tripped_today.
                self.state.gates_tripped_today = sorted(
                    {*self.state.gates_tripped_today, decision.reason_code}
                )
                return decision
        return TradeDecision(verdict="APPROVED", plan=dict(plan))

    # Every gate shares the ``(plan, tick)`` signature so propose_trade can
    # loop over them; most read only the plan.
    # pylint: disable=unused-argument

    # ------------------------------------------------------------------ GX
    def _gx_close_reduces_only(
        self, plan: TradePlan, tick: TickData
    ) -> TradeDecision | None:
        """close_reduces_only — a close may only shrink the stated position.

        Rejects unless the plan states a non-zero signed ``position_qty``
        whose sign matches the intent, and every order is on that symbol,
        on the reducing side, with positive quantity summing to at most
        ``|position_qty|``. This keeps the open-risk gate exemption from
        ever adding or flipping exposure.
        """
        if self.position_book is None:
            problem: str | None = "no position book bound; cannot verify position"
        else:
            held = self.position_book().get(str(plan.get("symbol")), Decimal(0))
            problem = _close_problem(plan, held)
        if problem is None:
            return None
        return TradeDecision(
            verdict="REJECTED",
            reason=f"close intent would not reduce the position: {problem}",
            reason_code="GX",
            gate="close_reduces_only",
            plan=dict(plan),
        )

    # ------------------------------------------------------------------ G1
    def _g1(self, plan: TradePlan, tick: TickData) -> TradeDecision | None:
        """flat_by_close — no new opens after config.flat_by_close_time_et ET."""
        # pylint infers pydantic fields as FieldInfo (false positive).
        cutoff_h, cutoff_m = map(
            int,
            self.config.flat_by_close_time_et.split(":"),  # pylint: disable=no-member
        )
        cal = xcals.get_calendar(self.exchange)
        now_local = tick.ts.astimezone(cal.tz)
        if now_local.time() >= time(cutoff_h, cutoff_m):
            self.state.flat_by_close_window_open = True
            return TradeDecision(
                verdict="REJECTED",
                reason=(
                    f"in flat-by-close window; no new opens after "
                    f"{self.config.flat_by_close_time_et} ET"
                ),
                reason_code="G1",
                gate="flat_by_close",
                plan=dict(plan),
            )
        return None

    # ------------------------------------------------------------------ G2
    def _g2(self, plan: TradePlan, tick: TickData) -> TradeDecision | None:
        """max_open_positions — hard cap on concurrent open positions."""
        if self.state.open_position_count >= self.config.max_open_positions:
            return TradeDecision(
                verdict="REJECTED",
                reason=(
                    f"already at max_open_positions="
                    f"{self.config.max_open_positions}"
                ),
                reason_code="G2",
                gate="max_open_positions",
                plan=dict(plan),
            )
        return None

    # ------------------------------------------------------------------ G3
    def _g3(self, plan: TradePlan, tick: TickData) -> TradeDecision | None:
        """day_dd_pct_breach — session drawdown exceeds config.day_dd_pct.

        Note: existing positions are NOT force-closed by this gate. G3 only
        prevents deepening the hole — existing stops still work naturally.
        """
        if self.state.day_dd_pct <= self.config.day_dd_pct:
            return TradeDecision(
                verdict="REJECTED",
                reason=(
                    f"day drawdown {self.state.day_dd_pct:.2f}% "
                    f"exceeds day_dd_pct={self.config.day_dd_pct}%"
                ),
                reason_code="G3",
                gate="day_dd_pct_breach",
                plan=dict(plan),
            )
        return None

    # ------------------------------------------------------------------ G4
    def _g4(self, plan: TradePlan, tick: TickData) -> TradeDecision | None:
        """per_symbol_cooldown — symbol in G4 cooldown after a prior stopout."""
        symbol = plan["symbol"]
        # pylint infers pydantic fields as FieldInfo (false positive).
        until = self.state.cooldowns.get(symbol)  # pylint: disable=no-member
        if until is not None and tick.ts < until:
            # Ceiling-division to minutes so "14min 30s" reports as 15min, not 14.
            mins = int((until - tick.ts).total_seconds() // 60) + 1
            return TradeDecision(
                verdict="REJECTED",
                reason=f"symbol {symbol} in {mins}min cooldown after stopout",
                reason_code="G4",
                gate="per_symbol_cooldown",
                plan=dict(plan),
            )
        return None

    # ------------------------------------------------------------------ G5
    def _g5(self, plan: TradePlan, tick: TickData) -> TradeDecision | None:
        """sector_cap — sector at max_positions_per_sector.

        Skipped when plan carries no sector (e.g. crypto or ETF). Downstream
        IntradaySession populates plan["sector"] via cached equity.profile.
        """
        sector = plan.get("sector")
        if sector is None:
            return None
        current = self.open_positions_by_sector.get(sector, 0)
        cap = self.config.max_positions_per_sector
        if current >= cap:
            return TradeDecision(
                verdict="REJECTED",
                reason=f"sector {sector} at cap {current}/{cap} positions",
                reason_code="G5",
                gate="sector_cap",
                plan=dict(plan),
            )
        return None

    # ------------------------------------------------------------------ G6
    def _g6(self, plan: TradePlan, tick: TickData) -> TradeDecision | None:
        """max_position_size — single-position notional cap as % of equity."""
        notional = Decimal(str(plan["notional"]))
        limit = (
            self.starting_equity
            * Decimal(str(self.config.max_position_size_pct_equity))
            / Decimal("100")
        )
        if notional > limit:
            return TradeDecision(
                verdict="REJECTED",
                reason=f"position size {notional} exceeds max_position_size={limit}",
                reason_code="G6",
                gate="max_position_size",
                plan=dict(plan),
            )
        return None

    # ------------------------------------------------------------------ G7
    def _g7(self, plan: TradePlan, tick: TickData) -> TradeDecision | None:
        """total_notional_cap — sum(open_notional) + this trade <= equity-pct cap."""
        notional = Decimal(str(plan["notional"]))
        cap = (
            self.starting_equity
            * Decimal(str(self.config.max_notional_pct_equity))
            / Decimal("100")
        )
        if (self.total_notional + notional) > cap:
            return TradeDecision(
                verdict="REJECTED",
                reason=(
                    f"total notional {self.total_notional + notional} "
                    f"exceeds max_notional={cap}"
                ),
                reason_code="G7",
                gate="total_notional_cap",
                plan=dict(plan),
            )
        return None

    # ------------------------------------------------------------------ G8
    def _g8(self, plan: TradePlan, tick: TickData) -> TradeDecision | None:
        """duplicate_position — no additional trades on a symbol already long.

        Hard rule (not configurable) — v1 doesn't support pyramid entries.
        """
        symbol = plan["symbol"]
        if symbol in self.open_positions_by_symbol:
            return TradeDecision(
                verdict="REJECTED",
                reason=f"already long {symbol}; blocking additional long",
                reason_code="G8",
                gate="duplicate_position",
                plan=dict(plan),
            )
        return None


def _close_problem(plan: TradePlan, stated_position: Any) -> str | None:
    """Return why a close plan could add exposure, or None when it is safe."""
    intent = plan.get("intent")
    try:
        position = Decimal(str(stated_position))
    except ArithmeticError:
        return "position_qty missing or not numeric"
    if not position.is_finite() or position == 0:
        return "position_qty missing or zero"
    if (intent == "CLOSE_LONG") != (position > 0):
        return f"intent {intent} does not match position {position}"
    orders = plan.get("orders") or []
    if not orders:
        return "no orders"
    total = Decimal(0)
    for order in orders:
        qty, problem = _close_order_qty(order, plan.get("symbol"), str(intent))
        if problem is not None:
            return problem
        total += qty
    if total > abs(position):
        return f"close qty {total} exceeds open position {abs(position)}"
    return None


def _close_order_qty(
    order: Any, symbol: Any, intent: str
) -> tuple[Decimal, str | None]:
    """Return one closing order's quantity, or a problem if it adds exposure."""
    if getattr(order, "symbol", None) != symbol:
        return Decimal(0), "order symbol differs from plan symbol"
    side = getattr(order, "side", None)
    if side != _CLOSE_SIDE[intent]:
        return Decimal(0), f"order side {side} for {intent}"
    try:
        qty = Decimal(str(getattr(order, "quantity", None)))
    except ArithmeticError:
        return Decimal(0), "order quantity not numeric"
    if not qty.is_finite() or qty <= 0:
        return Decimal(0), "order quantity must be positive"
    return qty, None
