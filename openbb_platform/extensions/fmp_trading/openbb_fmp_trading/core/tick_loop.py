"""Pure-function tick loop iterator: ``(session, tick_ts) -> list[JournalEvent]``.

Stateless w.r.t. the session between ticks — the session's mutable state
changes only through ``IntradaySession.emit()`` side effects. Rationale:
makes the whole loop replay-safe per PRD §11 golden-test contract.

P2.4 scope: full signal wiring. Bar-close detection triggers TechTrade
signals (``openbb_techtrade.engine``, in process, scoring the session's
closed 5-min bars; #1463) → TechTrade plan assembly → ``session._process_signal``
(chokepoint) → RiskManager → PaperBroker. Every quant op delegates to
TechTrade. NO signal math reimplemented here (G3 / NG2).

Data-fetch seams (bd-9nd.9 refactor): ``run_tick`` accepts an optional
``provider: DataProvider`` parameter. When omitted, a module-level
``LiveDataProvider`` is used — that provider delegates back to the
module-level ``_fetch_*`` / ``_is_signal_bar_close`` helpers below, so
existing test-monkeypatch of those helpers keeps working. Replay passes
a ``StubbedDataProvider`` that reads recorded events instead of hitting
FMP — no more module-global monkey-patching under a threading lock.

The five ``_fetch_*`` / ``_run_*`` / ``_build_*`` helpers stay
module-level (not methods) so tests that predate bd-9nd.9 continue to
work: any ``monkeypatch.setattr(tick_loop, "_fetch_batch_quote", ...)``
call will be picked up by ``LiveDataProvider`` because it dispatches
through the module attribute at call time.
"""

# Lazy ``obb`` imports are the deliberate monkeypatch seams described above, and
# the session's ``_process_signal`` is the broker chokepoint this loop drives.
# pylint: disable=import-outside-toplevel,protected-access

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from openbb_fmp_trading.core.brackets import ENTRY_INTENTS, LEG_ORDER
from openbb_fmp_trading.core.data_provider import (
    DEFAULT_LIVE_PROVIDER,
    DataProvider,
)
from openbb_fmp_trading.core.sector_lookup import session_sector_resolver
from openbb_fmp_trading.models.journal_events import SignalEvent, TickEvent


def run_tick(
    session: Any,
    tick_ts: datetime,
    provider: DataProvider | None = None,
) -> list[Any]:
    """Execute one tick: poll quotes, journal a TickEvent, dispatch signals if
    this tick lands on a bar close, return every emitted event.

    Bar-close discipline: we only run signals when the current tick coincides
    with a signal-bar close boundary (default 5-min). Non-close ticks keep
    the poll loop cheap — one batch-quote fetch and one TickEvent, nothing more.

    Args:
        session: The :class:`IntradaySession` driving the tick.
        tick_ts: Current tick's tz-aware timestamp.
        provider: Optional :class:`DataProvider` for data fetches. Defaults
            to the module-level ``LiveDataProvider`` (which delegates to
            ``obb.fmp_trading.*``). Replay passes ``StubbedDataProvider``.
    """
    if provider is None:
        provider = DEFAULT_LIVE_PROVIDER

    events: list[Any] = []
    quotes = provider.fetch_batch_quote(session.plan.watchlist, provider="fmp_cached")
    tick = _build_tick_data(session, tick_ts, quotes, provider)
    if hasattr(session, "note_prices"):
        session.note_prices(tick)  # last known price for mid-bar force-close (#1467)
    tick_event = TickEvent(
        ts=tick_ts,
        session_id=session.session_id,
        payload={
            "watchlist_size": len(session.plan.watchlist),
            "quotes_fetched": len(quotes),
            # bd-9nd.12: carry the actual quote content so replay's
            # StubbedDataProvider can feed real recorded quotes back to
            # techtrade.signals, enabling full signal-cascade determinism
            # (not just control-flow). Structured as list[dict] to match
            # what fetch_batch_quote returns. Storage cost: ~50-100 B per
            # symbol; at 30-symbol watchlist + 5-min ticks that's ~10 KB
            # per tick × ~7800 ticks/day = ~78 MB/day — acceptable.
            "quotes": list(quotes),
        },
    )
    events.append(tick_event)
    session.emit(tick_event)

    # Flat-by-close discipline runs BEFORE the signal cascade. During the
    # FORCE_CLOSE window, we synthesize exit plans for every open position
    # and route them through _process_signal (the chokepoint) so the same
    # RiskManager + journal path applies — no bypass.
    from openbb_fmp_trading.core.flat_by_close import WindowState, enter_flat_window

    # Armed bracket exits (#1465) are tried on every newly closed bar first:
    # a resting stop / target touched inside that bar filled before anything
    # this tick decides. Mid-bar ticks carry no bars, so this is a no-op there.
    events.extend(_evaluate_brackets(session, tick))

    window = enter_flat_window(tick_ts)
    if window == WindowState.FORCE_CLOSE:
        events.extend(_force_close_positions(session, tick))

    # Signal cascade only runs on bar-close ticks. This is the "OODA" step:
    # observe the closed bar, decide via techtrade, act through the
    # RiskManager-guarded chokepoint. The NO_NEW_OPENS + FORCE_CLOSE
    # windows do NOT short-circuit here — the RiskManager's G1 gate is
    # what rejects new opens, so any techtrade signal fires normally and
    # gets vetoed downstream (that veto is the audit trail we want).
    if provider.is_signal_bar_close(tick_ts, session.plan.preset):
        signals = _run_techtrade_signals(session.plan, tick)
        for sig in signals:
            signal_event = SignalEvent(
                ts=tick_ts,
                session_id=session.session_id,
                payload={
                    "symbol": getattr(sig, "symbol", None),
                    "score": _to_float_or_none(getattr(sig, "score", None)),
                    "direction": getattr(sig, "direction", None),
                },
            )
            events.append(signal_event)
            session.emit(signal_event)
            account_size, risk = _sizing_inputs(session)
            plan = _build_techtrade_plan(
                sig,
                tick,
                account_size=account_size,
                risk=risk,
                sector_lookup=session_sector_resolver(session),
            )
            if plan is None:  # flat signal / no orders / too little history
                continue
            # _process_signal handles RiskManager + broker.submit + journal
            # of veto/order/fill events. Its return value extends this list.
            events.extend(session._process_signal(plan, tick))

    return events


# ---------------------------------------------------------------------------
# Module-level seams — kept for test-monkeypatch backward compat.
# LiveDataProvider (in data_provider.py) delegates to these at call time,
# so any monkeypatch here is transparently picked up.
# ---------------------------------------------------------------------------


def _fetch_batch_quote(symbols: list[str], provider: str) -> list[dict[str, Any]]:
    """Fetch batched quotes for the watchlist via fmp_trading.quote_batch.

    bd-9nd.12 round 2 (silent-failure hunter P0): use ``mode="json"`` so
    Decimal fields become strings and datetime fields become ISO strings
    HERE, at the emit boundary. Without ``mode="json"``, quotes carry
    Python-native Decimal/datetime, which ``event.model_dump_json()``
    coerces to strings at journal-write time — but ``json.loads`` at
    replay-read time gives strings back with no coercion (the payload
    field is typed ``dict[str, Any]``). Result: live-run quotes have
    ``Decimal("430.15")`` while replayed quotes have ``"430.15"``.
    Any techtrade consumer doing arithmetic on ``q["price"]`` would
    silently TypeError or, worse, do string-concat.

    Fix: normalize at the FETCH boundary so live and replayed quotes
    are structurally identical. Downstream consumers who need arithmetic
    now MUST parse to Decimal themselves — but they do so uniformly,
    not conditionally on whether the run is live or replayed.
    """
    from openbb import obb

    result = obb.fmp_trading.quote_batch(symbols=symbols, short=True, provider=provider)
    # mode="json" → Decimal/datetime → str/ISO. Idempotent through the
    # journal write/read cycle: live quotes == replayed quotes exactly.
    return [r.model_dump(mode="json") for r in result.results]


def _fetch_recent_bars(symbols: list[str]) -> dict[str, list[Any]]:
    """Fetch the last N 5-min bars per symbol (window sized by indicator lookback).

    Routes through ``obb.fmp_cached.equity_intraday_historical`` and maps rows to
    ``IntradayBar`` in exchange session time (#1462).
    """
    from openbb_fmp_trading.core import live_data

    return dict(live_data.fetch_recent_bars(symbols))


def _fetch_session_status(exchange: str) -> Any:
    """Fetch the live session status (is_market_open, next_close, etc.).

    Uses the same ``exchange_calendars`` source as the agent ``session_status``
    tool (#1462).
    """
    from openbb_fmp_trading.core import live_data

    return live_data.session_status(exchange)


def _run_techtrade_signals(plan: Any, tick: Any) -> list[Any]:
    """Score the session's closed 5-min bars with the TechTrade engine (#1463).

    In-process call into ``openbb_techtrade.engine``: the router
    ``obb.techtrade.signals`` fetches its own daily history and takes no
    bars. Each symbol's panel is built by TechTrade's
    ``build_indicator_panel`` from the bars in ``tick.bars_recent`` that
    closed by ``tick.ts``, with the PRD default indicator config (no
    daily-tuned overrides), then scored by ``build_signals`` under the
    session preset. No math here (G3 / NG2). Symbols with no closed bar are
    skipped.
    """
    from openbb_techtrade.engine.indicators import (
        DEFAULT_CONFIG,
        build_indicator_panel,
    )
    from openbb_techtrade.engine.signals import build_signals

    closed = {
        symbol: _closed_bars(tick.bars_recent.get(symbol) or [], tick.ts)
        for symbol in plan.watchlist
    }
    symbols = [symbol for symbol in plan.watchlist if closed[symbol]]
    if not symbols:
        return []

    def panel_fetcher(symbol: str, *, as_of: date) -> Any:
        return build_indicator_panel(
            symbol, as_of, closed[symbol], config=DEFAULT_CONFIG
        )

    return list(
        build_signals(
            symbols=symbols,
            preset=_techtrade_preset(plan.preset),
            as_of=_session_date(tick.ts),
            panel_fetcher=panel_fetcher,
        )
    )


def _sizing_inputs(session: Any) -> tuple[Decimal, float]:
    """Return ``(account_size, risk_per_trade)`` for sizing this session's plans.

    The account size is the risk manager's equity, the same base the G6 / G7
    notional caps use, so sizing and caps agree. The risk fraction is the
    session's ``RiskConfig.risk_per_trade``.
    """
    manager = session.risk_manager
    return Decimal(str(manager.starting_equity)), float(manager.config.risk_per_trade)


def _build_techtrade_plan(
    signal: Any,
    tick: Any,
    *,
    account_size: Decimal = Decimal("100000"),
    risk: float = 0.01,
    sector_lookup: Callable[[str], str | None] | None = None,
) -> Any:
    """Build an opening plan for ``signal`` with TechTrade's plan assembly (#1463).

    ``account_size`` and ``risk`` size the plan (session equity and risk
    fraction); the defaults are TechTrade's own. ``sector_lookup`` resolves the
    symbol's GICS sector for the G5 gate (#1464); without one, or when it
    returns ``None``, the plan carries no sector and G5 skips it.

    Runs ``openbb_techtrade.engine.plan.build_plans`` for this one signal,
    with levels (last closed close, ATR, fast EMA) read off a TechTrade
    panel of the session's closed bars, then ``materialize_orders``. Returns
    an :class:`OpenPlan` for the chokepoint, or ``None`` for a flat signal,
    a plan with no orders, or too little history for the levels.
    """
    import logging

    from openbb_techtrade.engine.indicators import (
        DEFAULT_CONFIG,
        build_indicator_panel,
    )
    from openbb_techtrade.engine.plan import build_plans, materialize_orders

    from openbb_fmp_trading.core.risk_manager import OpenPlan

    if signal.direction == "flat":
        return None
    bars = _closed_bars(tick.bars_recent.get(signal.symbol) or [], tick.ts)

    def level_fetcher(symbol: str, *, as_of: date) -> tuple:
        if not bars:
            raise ValueError(f"no closed bars for {symbol!r}")
        panel = build_indicator_panel(symbol, as_of, bars, config=DEFAULT_CONFIG)
        # pylint infers the pydantic dict fields as FieldInfo.
        # pylint: disable=no-member
        atr = panel.volatility.get("atr")
        if atr is None:
            raise ValueError(f"too few closed bars for ATR on {symbol!r}")
        return bars[-1].close, atr, panel.trend.get("ema_fast")

    try:
        trade_plan = build_plans(
            symbols=[signal.symbol],
            risk=risk,
            account_size=account_size,
            signal_fetcher=lambda *_args, **_kwargs: [signal],
            level_fetcher=level_fetcher,
        )[0]
    except ValueError as exc:
        logging.getLogger(__name__).warning(
            "no plan for %s at %s: %s", signal.symbol, tick.ts, exc
        )
        return None
    # Only the entry leg is submitted with the plan. The exit legs (stop,
    # target, time) ride along as ``exit_orders`` and the session arms them as
    # a bracket once the entry fills (#1465): submitted with the entry, the
    # paper broker would fill them on the entry bar. ``exit_signal`` has no
    # price trigger and is not armed (TechTrade's ``simulate`` skips it too).
    legs = materialize_orders(trade_plan)
    orders = [order for order in legs if order.intent in ENTRY_INTENTS]
    if not orders:
        return None
    return OpenPlan(
        symbol=trade_plan.symbol,
        intent="OPEN_LONG" if signal.direction == "long" else "OPEN_SHORT",
        notional=trade_plan.recommendation.entry_price * trade_plan.position_size,
        orders=orders,
        sector=sector_lookup(trade_plan.symbol) if sector_lookup else None,
        trade_plan=trade_plan,
        exit_orders=[order for order in legs if order.intent in LEG_ORDER],
        time_stop_bars=trade_plan.recommendation.time_stop_bars,
    )


#: Session presets with no TechTrade preset of the same name. Design Q5:
#: run ``trend_follow`` on 5-min bars until 5-min-tuned presets exist.
TECHTRADE_PRESET_ALIASES = {"intraday_momentum": "trend_follow"}
#: Signal-bar length; a bar starting at ``ts`` has closed once ``ts + 5min``.
SIGNAL_BAR = timedelta(minutes=5)


def _techtrade_preset(preset: str) -> str:
    """Map a session preset to the TechTrade preset it runs."""
    return TECHTRADE_PRESET_ALIASES.get(preset, preset)


def _closed_bars(bars: list[Any], tick_ts: datetime) -> list[Any]:
    """Return the bars that closed by ``tick_ts`` (no look-ahead into a forming bar)."""
    return [candle for candle in bars if candle.ts + SIGNAL_BAR <= tick_ts]


def _session_date(tick_ts: datetime) -> date:
    """Exchange-local trading date of a tick."""
    from openbb_fmp_trading.core.live_data import to_exchange_time

    return to_exchange_time(tick_ts).date()


def _build_tick_data(
    session: Any,
    tick_ts: datetime,
    quotes: list[dict[str, Any]],
    provider: DataProvider,
) -> Any:
    """Assemble the TickData bundle handed to signals + RiskManager.

    Fetches recent bars + session status only when we're on a bar close —
    tests that stub ``is_signal_bar_close`` to False (via the provider)
    skip the extra I/O. Kept as a helper so P2.5 can inject flat-by-close
    state without editing every call site of run_tick.

    Data-fetch delegation: takes the DataProvider so bar / session-status
    fetches route through the same seam the top-level quote fetch does.
    """
    from openbb_fmp_trading.models.session_state import TickData

    if provider.is_signal_bar_close(tick_ts, session.plan.preset):
        bars_recent = provider.fetch_recent_bars(session.plan.watchlist)
        session_status = provider.fetch_session_status(exchange="NASDAQ")
    else:
        bars_recent = {}
        session_status = None
    return TickData(
        ts=tick_ts,
        quotes={q["symbol"]: q for q in quotes if "symbol" in q},
        bars_recent=bars_recent,
        session_status=session_status,
    )


def _is_signal_bar_close(
    tick_ts: datetime, preset: str  # pylint: disable=unused-argument
) -> bool:
    """Return True when tick_ts lands on a 5-min bar close (default preset cadence).

    Presets may override this in the future (e.g. 1-min for scalping,
    15-min for slower confluence). Keeping the preset arg in the signature
    now so future callers don't need to be edited.

    Kept as a module-level helper so ``LiveDataProvider`` and any
    pre-bd-9nd.9 test monkeypatch have a single stable target.
    """
    return tick_ts.minute % 5 == 0 and tick_ts.second == 0


def _to_float_or_none(v: Any) -> float | None:
    """Coerce a possibly-Decimal score to float for JSON payloads; None-safe."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _evaluate_brackets(session: Any, tick: Any) -> list[Any]:
    """Hand each symbol's closed bars to the session's bracket step (#1465).

    Only bars that closed by ``tick.ts`` are passed (a forming bar's range is
    not final). Nothing is decided here: each due leg goes through
    ``_process_signal`` and the broker decides whether it fills.
    """
    if not hasattr(session, "evaluate_brackets"):
        return []
    closed = {
        symbol: _closed_bars(list(bars or []), tick.ts)
        for symbol, bars in (getattr(tick, "bars_recent", None) or {}).items()
    }
    return list(session.evaluate_brackets(tick, closed))


def _open_positions(session: Any) -> list[tuple[Any, Any]]:
    """Return ``(symbol, signed_qty)`` pairs to flatten.

    A stateful broker that reports positions is authoritative. The techtrade
    ``PaperBroker`` is stateless by design (``positions()`` is always ``[]``),
    so when the broker reports nothing the session's own fill-derived book is
    used instead.
    """
    broker: Any = getattr(session, "broker", None)
    reported = list(broker.positions() or []) if hasattr(broker, "positions") else []
    if reported:
        return [(getattr(p, "symbol", None), getattr(p, "qty", None)) for p in reported]
    if hasattr(session, "open_positions"):
        return list(session.open_positions().items())
    return []


def _force_close_positions(session: Any, tick: Any) -> list[Any]:
    """Route every open position through _process_signal as a synthetic exit.

    Called during the FORCE_CLOSE window (P4). We do NOT bypass
    _process_signal: even end-of-day flatten operations go through the
    RiskManager (which approves exits regardless of gates that block opens).

    Position source: see :func:`_open_positions` (signed qty: positive=long,
    negative=short). Each becomes a one-order plan holding a REAL techtrade
    ``Order``: a market ``sell`` for a long, a market ``buy_to_cover`` for a
    short, for the full open quantity.

    Duplicate-order guard (security-review HIGH #2): once a force-close for
    ``(symbol, session-date)`` went through the chokepoint, later ticks skip
    it, so the 5-second FORCE_CLOSE cadence cannot stack duplicate exits.

    Partial-failure isolation (security-review MEDIUM #3): each symbol is
    attempted independently. A failure is logged at ERROR and recorded in
    ``session.force_close_failures`` (surfaced in the SessionEndEvent); the
    symbol is retried on the next tick. A RiskManager veto or a missing
    fill counts as a failure too: the symbol is only marked done once every
    closing order filled. Failures are kept one entry per symbol (latest
    error plus an ``attempts`` count), not one per tick.
    """
    import logging  # pylint: disable=import-outside-toplevel

    from openbb_techtrade.models import (  # pylint: disable=import-outside-toplevel
        Order,
    )

    from openbb_fmp_trading.core.risk_manager import (  # pylint: disable=import-outside-toplevel
        ClosePlan,
    )

    logger = logging.getLogger(__name__)

    events: list[Any] = []
    if hasattr(session, "cancel_brackets"):
        # Flat-by-close owns the exit now: cancel every armed bracket first so
        # no stop / target can fill after (and against) the flattening order.
        session.cancel_brackets()
    if not hasattr(session, "_forceclose_done"):
        session._forceclose_done = set()  # pylint: disable=protected-access
    session_date = tick.ts.date() if hasattr(tick, "ts") else None

    for symbol, qty in _open_positions(session):
        if not symbol or qty is None or qty == 0:
            continue
        dedup_key = (symbol, session_date)
        if dedup_key in session._forceclose_done:  # pylint: disable=protected-access
            continue

        exit_intent = "CLOSE_LONG" if qty > 0 else "CLOSE_SHORT"
        try:
            position_qty = Decimal(str(qty))
            exit_order = Order(
                symbol=symbol,
                side="sell" if qty > 0 else "buy_to_cover",
                quantity=abs(position_qty),
                order_type="market",
                intent="exit_time",
            )
            exit_plan = ClosePlan(
                symbol=symbol,
                intent=exit_intent,
                position_qty=position_qty,
                orders=[exit_order],
            )
            result = session._process_signal(  # pylint: disable=protected-access
                exit_plan, tick
            )
            events.extend(result)
            problem = _close_result_problem(result, len(exit_plan.orders))
            if problem is not None:
                raise RuntimeError(problem)
            session._forceclose_done.add(dedup_key)  # pylint: disable=protected-access
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # End of day: never propagate, but never fail silently either.
            logger.error(
                "FORCE-CLOSE FAILED for symbol=%s qty=%s: %s; position left open",
                symbol,
                qty,
                exc,
                exc_info=True,
            )
            _record_force_close_failure(session, symbol, qty, tick, exc)
    return events


def _close_result_problem(events: list[Any], n_orders: int) -> str | None:
    """Return why a force-close attempt did not fully fill, or None."""
    for event in events:
        if getattr(event, "event_type", None) == "veto":
            payload = getattr(event, "payload", None) or {}
            return (
                f"rejected by {payload.get('reason_code')} "
                f"({payload.get('gate')}): {payload.get('reason')}"
            )
    fills = sum(1 for e in events if getattr(e, "event_type", None) == "fill")
    if fills < n_orders:
        return f"only {fills} of {n_orders} closing orders filled"
    return None


def _record_force_close_failure(
    session: Any, symbol: Any, qty: Any, tick: Any, exc: Exception
) -> None:
    """Keep one failure entry per symbol: latest error plus attempt count."""
    failures = getattr(session, "force_close_failures", None)
    if not isinstance(failures, list):
        return
    entry = {
        "symbol": str(symbol),
        "qty": str(qty),
        "ts": str(getattr(tick, "ts", "")),
        "error": f"{type(exc).__name__}: {exc}",
        "attempts": "1",
    }
    for existing in failures:
        if existing.get("symbol") == entry["symbol"]:
            entry["attempts"] = str(int(existing.get("attempts", "1")) + 1)
            existing.update(entry)
            return
    failures.append(entry)
