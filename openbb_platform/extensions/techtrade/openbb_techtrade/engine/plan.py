"""Plan orchestrator: ranked signals -> per-symbol ``TradePlan`` skeletons (issue #77, PRD §9.2).

The pure core behind ``obb.techtrade.plan`` (and the materializer behind ``obb.techtrade.orders``).
:func:`build_plans` runs the #75 signal chain over an explicit symbol set or a GICS segment, sources
each signal's ``(entry, atr)`` levels, and assembles one #77 :class:`TradePlan` per signal via
:func:`~openbb_techtrade.engine.orders.build_trade_plan` (so the #76 sizing, the order mapping, and
the inline :class:`Recommendation` all flow through). The result preserves the signal chain's
ranking order verbatim -- there is no second sort.

The chain is::

    signals = signal_fetcher(symbols, segment, preset=..., as_of=...)   # #75 ranked MoverSignals
    plans   = [build_trade_plan(sig, entry=e, atr=a, risk_per_trade=risk)  # #77 sizing + orders + rec
               for sig in signals
               for (e, a) in [level_fetcher(sig.symbol, as_of=sig.as_of)]]
    return plans                                                        # ranking order preserved

This module is **pure and offline-testable** via two injectable seams, mirroring #75's
``panel_fetcher`` convention:

* ``signal_fetcher`` -- the ranked-signal source, defaulting to the live #75
  :func:`~openbb_techtrade.engine.signals.build_signals`.
* ``level_fetcher`` -- sources a symbol's ``(entry, atr)`` at its **own** ``as_of`` (so the levels
  are look-ahead-free: each plan is sized as of the session its signal was computed on), defaulting
  to :func:`_default_level_fetcher` (last close + ATR(14) from the #72/#73 panel stack).

:func:`materialize_orders` is the pure helper the ``orders`` command delegates to: it re-validates a
possibly-deserialized plan (a :class:`TradePlan` or a plain ``dict``) and returns its ``orders``, an
idempotent round-trip that lets the broker-facing ``orders`` face accept either an in-memory plan or
one reloaded from JSON.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Literal

from openbb_techtrade.engine.execution import build_recommendation
from openbb_techtrade.engine.journaling import emit, plan_id_for, plan_scope
from openbb_techtrade.engine.orders import build_trade_plan
from openbb_techtrade.engine.rules import position_size
from openbb_techtrade.models import MoverSignal, Order, Recommendation, TradePlan


def _default_signal_fetcher(
    symbols: list[str] | None,
    segment: str | None,
    *,
    preset: str,
    as_of: date | str | None,
) -> list[MoverSignal]:
    """Compute ranked signals from the live #75 chain (the default ``signal_fetcher`` seam).

    Delegates to :func:`~openbb_techtrade.engine.signals.build_signals`, imported lazily so the
    unit suite (which injects an offline fake) never touches ``openbb``.

    Parameters
    ----------
    symbols : list[str] | None
        Explicit instrument symbols to score, or ``None`` to resolve from ``segment``.
    segment : str | None
        A GICS segment to resolve into its ranked top movers when ``symbols`` is ``None``.
    preset : str
        Named confluence preset (keyword-only).
    as_of : date | str | None
        Requested date, snapped to a session by the chain (keyword-only).

    Returns
    -------
    list[MoverSignal]
        The ranked signals (best first).
    """
    from openbb_techtrade.engine.signals import (  # pylint: disable=import-outside-toplevel
        build_signals,
    )

    return build_signals(symbols=symbols, segment=segment, preset=preset, as_of=as_of)


def _default_level_fetcher(
    symbol: str, *, as_of: date
) -> tuple[Decimal, float, float | None]:
    """Source a symbol's ``(entry, atr)`` from the live #72/#73 panel stack (integration-only).

    The default ``level_fetcher`` seam: fetches the symbol's OHLCV history through the #73 live
    fetcher, takes the last close as the planned ``entry`` (coerced to ``Decimal`` via
    ``Decimal(str(...))`` per the contract's Decimal discipline), and reads ``atr`` (ATR(14)) off
    the #72 indicator panel built from the same rows. ``openbb`` is reached only via the lazily
    imported #73 helpers, so the unit suite (which injects an offline fake) never touches it.

    Parameters
    ----------
    symbol : str
        The instrument symbol to source levels for.
    as_of : date
        The signal's own (already-snapped) session date; bounds the history with no look-ahead.

    Returns
    -------
    tuple[Decimal, float, float | None]
        The planned entry price (``Decimal``), ATR(14) reading (``float``) and the
        fast EMA (EMA-20) off the same panel (``None`` when unavailable).

    Raises
    ------
    ValueError
        If no OHLCV history is available, or the panel has no ATR (too short a history).
    """
    from openbb_techtrade.engine.indicators import (  # pylint: disable=import-outside-toplevel
        _default_ohlcv_fetcher,
        build_indicator_panel,
    )

    rows = _default_ohlcv_fetcher(symbol, as_of)
    if not rows:
        raise ValueError(
            f"level_fetcher found no OHLCV history for {symbol!r} as of {as_of}."
        )
    last = rows[-1]
    close = (
        last.get("close") if isinstance(last, dict) else getattr(last, "close", None)
    )
    if close is None:
        raise ValueError(f"level_fetcher found no close for {symbol!r} as of {as_of}.")
    entry = Decimal(str(close))
    panel = build_indicator_panel(symbol, as_of, rows)
    # pylint infers the pydantic dict fields as FieldInfo (false positive).
    # pylint: disable=no-member
    atr = panel.volatility.get("atr")
    if atr is None:
        raise ValueError(
            f"level_fetcher could not compute ATR for {symbol!r} as of {as_of}."
        )
    return entry, atr, panel.trend.get("ema_fast")


#: Presets whose entry is a breakout; no pullback is expected so no limit entry is offered.
_MARKET_ONLY_PRESETS = frozenset({"breakout"})
#: Matches ``build_trade_plan``'s default abstract account size used for sizing.
_ACCOUNT_SIZE = Decimal("100000")


def _with_limit_entry(
    rec: Recommendation,
    ema_fast: float | None,
    *,
    risk: float,
    preset: str,
    account_size: Decimal = _ACCOUNT_SIZE,
) -> Recommendation:
    """Return ``rec`` with the patient limit entry filled in, or unchanged if none applies.

    ``limit = max(ema_fast, entry - atr)`` for BUY plans; skipped (all limit fields stay
    ``None``) for breakout presets, non-BUY actions, a missing EMA, or when the limit does
    not sit strictly between the stop and the market entry. Shares are re-sized to the same
    risk budget at the tighter stop distance (``limit - stop``).
    """
    if preset in _MARKET_ONLY_PRESETS or rec.action != "BUY" or ema_fast is None:
        return rec
    entry, stop = rec.entry_price, rec.stop_price
    limit = max(Decimal(str(ema_fast)), entry - Decimal(str(rec.atr)))
    limit = limit.quantize(Decimal("0.01"))
    if not stop < limit < entry:
        return rec
    stop_dist = limit - stop
    shares = position_size(limit, stop, account_size=account_size, risk_per_trade=risk)
    return rec.model_copy(
        update={
            "entry_limit_price": limit,
            "limit_position_size": shares,
            "limit_risk_reward": float((rec.target_price - limit) / stop_dist),
        }
    )


def _unpack_levels(levels: tuple) -> tuple[Decimal, float, float | None]:
    """Accept legacy ``(entry, atr)`` or ``(entry, atr, ema_fast)`` level tuples."""
    entry, atr, *rest = levels
    return entry, atr, (rest[0] if rest else None)


def build_plans(
    symbols: list[str] | None = None,
    segment: str | None = None,
    *,
    preset: str = "trend_follow",
    risk: float = 0.01,
    account_size: Decimal = _ACCOUNT_SIZE,
    as_of: date | str | None = None,
    signal_fetcher: Callable[..., list[MoverSignal]] | None = None,
    level_fetcher: Callable[..., tuple] | None = None,
) -> list[TradePlan]:
    """Assemble one :class:`TradePlan` per ranked signal for a symbol set or a GICS segment (PRD §9.2).

    Runs the injectable ``signal_fetcher`` (default the live #75 chain) to get the ranked signals,
    sources each signal's ``(entry, atr)`` through the injectable ``level_fetcher`` at the signal's
    own ``as_of`` (look-ahead-free), and assembles a #77 ``TradePlan`` per signal via
    :func:`~openbb_techtrade.engine.orders.build_trade_plan` (which runs the #76 sizing, maps the
    order list, and attaches an inline :class:`Recommendation`). The signal chain's ranking order is
    preserved -- there is no second sort. An empty signal set yields an empty list.

    Parameters
    ----------
    symbols : list[str] | None, optional
        Explicit instrument symbols to plan. Takes precedence over ``segment``.
    segment : str | None, optional
        A GICS segment to resolve into its ranked top movers when ``symbols`` is ``None``.
    preset : str, optional
        Named confluence preset passed to the signal chain. Defaults to ``"trend_follow"``.
    risk : float, optional
        Fraction of notional risked per trade, fed to the #76 sizing. Defaults to ``0.01``.
    account_size : Decimal, optional
        Abstract account notional the risk fraction is applied to (#1463). Defaults to the
        PRD ``100000``; an intraday session passes its own equity.
    as_of : date | str | None, optional
        Requested date, snapped to a session by the signal chain. Defaults to today when ``None``.
    signal_fetcher : Callable[..., list[MoverSignal]] | None, optional
        Ranked-signal source invoked as ``signal_fetcher(symbols, segment, preset=..., as_of=...)``;
        defaults to the live :func:`_default_signal_fetcher`. Tests inject an offline fake.
    level_fetcher : Callable[..., tuple] | None, optional
        Level source invoked as ``level_fetcher(symbol, as_of=signal.as_of)`` returning
        ``(entry, atr)`` or ``(entry, atr, ema_fast)`` (the latter enables the limit
        entry); defaults to the live :func:`_default_level_fetcher`. Tests inject a fake.

    Returns
    -------
    list[TradePlan]
        One plan per ranked signal, in signal-ranking order (empty when no signals).
    """
    fetch_signals = signal_fetcher or _default_signal_fetcher
    fetch_levels = level_fetcher or _default_level_fetcher

    signals = fetch_signals(symbols, segment, preset=preset, as_of=as_of)

    plans: list[TradePlan] = []
    for signal in signals:
        entry, atr, ema_fast = _unpack_levels(
            fetch_levels(signal.symbol, as_of=signal.as_of)
        )
        plan = build_trade_plan(
            signal,
            entry=entry,
            atr=atr,
            risk_per_trade=risk,
            account_size=account_size,
        )
        # #80 delegation seam: the #77 inline ``Recommendation`` is a self-contained stub;
        # replace it with the templated builder's narrative so the plan that flows downstream
        # carries the full ``reasoning`` / ``top_factors`` / ``caveats`` story (design Q-F).
        # ``build_recommendation`` is pure / return-only, so we attach via ``model_copy``.
        recommendation = _with_limit_entry(
            build_recommendation(plan),
            ema_fast,
            risk=risk,
            preset=preset,
            account_size=account_size,
        )
        plans.append(plan.model_copy(update={"recommendation": recommendation}))
        with plan_scope(plan_id_for(plan.segment, plan.symbol)):
            _journal_plan(signal, plan, recommendation, entry, atr, risk, preset)
    return plans


def _journal_plan(  # pylint: disable=too-many-positional-arguments  # journal fan-out takes the already-computed per-signal values
    signal: MoverSignal,
    plan: TradePlan,
    recommendation: Recommendation,
    entry: Decimal,
    atr: float,
    risk: float,
    preset: str,
) -> None:
    """Emit the per-signal journal events (no-op when journaling is off)."""
    indicators = sorted({f"{v.family}:{v.name}" for v in signal.votes})
    emit(
        "indicator_computed",
        symbol=signal.symbol,
        as_of=signal.as_of,
        indicators=indicators,
    )
    for vote in signal.votes:
        emit("vote_cast", symbol=signal.symbol, as_of=signal.as_of, vote=vote)
    emit("signal_ranked", signal=signal)
    emit(
        "plan_sized",
        symbol=plan.symbol,
        as_of=plan.as_of,
        preset=preset,
        risk=risk,
        entry=entry,
        atr=atr,
        position_size=plan.position_size,
        rule=plan.rule,
    )
    for order in plan.orders:
        emit("order_generated", symbol=plan.symbol, order=order)
    emit(
        "recommendation_built",
        symbol=plan.symbol,
        filled=False,
        recommendation=recommendation,
    )


def materialize_orders(
    plan: TradePlan | dict, *, entry_mode: Literal["market", "limit"] = "market"
) -> list[Order]:
    """Re-validate a plan (model or dict) and return its broker-ready ``orders`` (idempotent).

    The pure helper behind ``obb.techtrade.orders``: accepts either an in-memory :class:`TradePlan`
    or a deserialized ``dict`` (e.g. a plan round-tripped through JSON), coerces a ``dict`` back into
    a validated ``TradePlan`` so its ``orders`` are typed :class:`Order` models, and returns that
    order list unchanged. A flat plan carries no orders and yields ``[]``.

    Parameters
    ----------
    plan : TradePlan | dict
        The plan whose orders to materialize, as a model or a plain mapping.
    entry_mode : {"market", "limit"}, optional
        Keyword-only entry selection. ``"market"`` (default) returns the plan's orders
        unchanged. ``"limit"`` swaps the market entry for a GTC ``entry_limit`` leg at
        ``entry_limit_price`` (expiring after ``entry_limit_expiry_bars``) and re-sizes
        every leg to ``limit_position_size``; plans without a limit keep the market entry.

    Returns
    -------
    list[Order]
        The plan's order legs (``[]`` for a flat plan).
    """
    if not isinstance(plan, TradePlan):
        plan = TradePlan.model_validate(plan)
    if entry_mode == "limit":
        return _limit_entry_orders(plan)
    return plan.orders


def _limit_entry_orders(plan: TradePlan) -> list[Order]:
    """Return ``plan.orders`` with the market entry replaced by the limit entry leg."""
    rec = plan.recommendation
    if rec is None or rec.entry_limit_price is None or not plan.orders:
        return plan.orders
    qty = rec.limit_position_size or plan.position_size
    out: list[Order] = []
    for order in plan.orders:
        if order.intent == "entry":
            out.append(
                order.model_copy(
                    update={
                        "order_type": "limit",
                        "limit_price": rec.entry_limit_price,
                        "tif": "gtc",
                        "intent": "entry_limit",
                        "quantity": qty,
                        "expiry_bars": rec.entry_limit_expiry_bars,
                    }
                )
            )
        else:
            out.append(order.model_copy(update={"quantity": qty}))
    return out
