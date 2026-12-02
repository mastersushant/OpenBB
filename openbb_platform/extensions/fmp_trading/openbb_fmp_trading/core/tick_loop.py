"""Pure-function tick loop iterator: ``(session, tick_ts) -> list[JournalEvent]``.

Stateless w.r.t. the session between ticks — the session's mutable state
changes only through ``IntradaySession.emit()`` side effects. Rationale:
makes the whole loop replay-safe per PRD §11 golden-test contract.

P2.4 scope: full signal wiring. Bar-close detection triggers
``obb.techtrade.signals`` → ``obb.techtrade.plan`` → ``session._process_signal``
(chokepoint) → RiskManager → PaperBroker. Every quant op delegates to
``obb.techtrade.*``. NO signal math reimplemented here (G3 / NG2).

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

from datetime import datetime
from decimal import Decimal
from typing import Any

from openbb_fmp_trading.core.data_provider import (
    DEFAULT_LIVE_PROVIDER,
    DataProvider,
)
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
            plan = _build_techtrade_plan(sig, tick)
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
    """Delegate signal computation to openbb-techtrade (G3 / NG2 — no math here)."""
    from openbb import obb

    result = obb.techtrade.signals(
        symbols=plan.watchlist,
        preset=plan.preset,
        bars=tick.bars_recent,
    )
    return list(result.results)


def _build_techtrade_plan(signal: Any, tick: Any) -> Any:
    """Delegate plan construction to openbb-techtrade."""
    from openbb import obb

    result = obb.techtrade.plan(signal=signal, tick=tick)
    return result.results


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
