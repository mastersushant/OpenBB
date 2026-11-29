"""AlertManager v1: session-scoped registry + pure evaluator + NG7 dual-sink delivery.

NG7: an ``AlertEvent`` goes to exactly two sinks. (a) ``journal_write`` receives a
``JournalEvent`` of type ``alert`` (when bound) and (b) ``agent_notify`` receives
the ``AlertEvent`` (only when bound). There is NO webhook, email, push or SMS
in v1; external delivery is v2. Enforced by
``tests/architecture/test_alert_delivery_ng7.py``.

Edge semantics: percent_change and volume_spike alerts fire on the first
observation where the condition is true and re-arm on a tick where it is
false; price_threshold alerts need a prior observation on the other side of
the line (the first tick only records the side). A tick with no quote for the
symbol leaves the alert's state unchanged. Sinks are invoked after the manager
lock is released, so a sink may call back into the manager (create/delete).

The evaluator is deterministic and never touches an LLM (P1). It runs on
completed ticks only (P3) and never mutates positions (P7).
"""

from __future__ import annotations

import builtins
import logging
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from openbb_fmp_trading.models.alert import (
    Alert,
    AlertEvent,
    AlertSpec,
    PercentChangeSpec,
    PriceThresholdSpec,
    VolumeSpikeSpec,
)
from openbb_fmp_trading.models.session_state import JournalEvent, TickData

logger = logging.getLogger(__name__)


class AlertManager:
    """Registry of alerts for one session, evaluated against ticks."""

    def __init__(
        self,
        session_id: str = "default",
        journal_write: Callable[[JournalEvent], None] | None = None,
        agent_notify: Callable[[AlertEvent], None] | None = None,
    ) -> None:
        self.session_id = session_id
        self.journal_write = journal_write
        self.agent_notify = agent_notify
        self._alerts: dict[str, Alert] = {}
        self._last_side: dict[str, str] = {}
        self._history: list[AlertEvent] = []
        self._warned_deferred: set[str] = set()
        self._active_cond: dict[str, bool] = {}
        self._warned_unbound = False
        self._lock = threading.RLock()

    def bind_sinks(
        self,
        journal_write: Callable[[JournalEvent], None],
        agent_notify: Callable[[AlertEvent], None] | None = None,
    ) -> None:
        """Bind the two NG7 sinks (thread-safe); no other delivery exists."""
        with self._lock:
            self.journal_write = journal_write
            self.agent_notify = agent_notify
            self._warned_unbound = False

    def restore(self, alert: Alert) -> None:
        """Re-register a previously persisted alert under its existing id."""
        with self._lock:
            self._alerts[alert.id] = alert

    # ---- CRUD ------------------------------------------------------------

    def create(self, spec: AlertSpec) -> Alert:
        """Register a new active alert and return it."""
        alert = Alert(
            id=str(uuid.uuid4()),
            spec=spec,
            created_at=datetime.now(timezone.utc),
            session_id=self.session_id,
        )
        with self._lock:
            self._alerts[alert.id] = alert
        return alert

    def list(self, active_only: bool = True) -> builtins.list[Alert]:
        """Return registered alerts (active only by default)."""
        with self._lock:
            return [a for a in self._alerts.values() if a.is_active or not active_only]

    def delete(self, alert_id: str) -> bool:
        """Remove an alert; False when the id is unknown."""
        with self._lock:
            self._last_side.pop(alert_id, None)
            self._active_cond.pop(alert_id, None)
            self._warned_deferred.discard(alert_id)
            return self._alerts.pop(alert_id, None) is not None

    def history(self) -> builtins.list[AlertEvent]:
        """Every event fired this session, oldest first."""
        with self._lock:
            return list(self._history)

    # ---- Evaluation ------------------------------------------------------

    def evaluate(self, tick: TickData) -> builtins.list[AlertEvent]:
        """Evaluate all active alerts against one tick and deliver fired events."""
        events: list[AlertEvent] = []
        with self._lock:
            for alert in list(self._alerts.values()):
                # a sink may have deleted this alert mid-evaluate: never
                # evaluate (or re-create state for) a missing id
                if alert.id not in self._alerts or not alert.is_active:
                    continue
                event = self._evaluate_one(alert, tick)
                if event is None:
                    continue
                alert.fired_count += 1
                events.append(event)
                self._history.append(event)
            journal_write = self.journal_write
            agent_notify = self.agent_notify
        # sinks run outside the lock so they can block or re-enter the manager
        for event in events:
            self._deliver(event, journal_write, agent_notify)
        return events

    def _edge(self, alert: Alert, condition_true: bool) -> bool:
        """Return True only on the false->true transition (first true tick fires)."""
        prior = self._active_cond.get(alert.id, False)
        self._active_cond[alert.id] = condition_true
        return condition_true and not prior

    def _evaluate_one(self, alert: Alert, tick: TickData) -> AlertEvent | None:
        spec = alert.spec
        if isinstance(spec, PriceThresholdSpec):
            return self._eval_price(alert, spec, tick)
        if isinstance(spec, PercentChangeSpec):
            return self._eval_pct(alert, spec, tick)
        if isinstance(spec, VolumeSpikeSpec):
            return self._eval_volume(alert, spec, tick)
        logger.warning("alert %s has unsupported spec kind; skipped", alert.id)
        return None

    def _eval_price(
        self, alert: Alert, spec: PriceThresholdSpec, tick: TickData
    ) -> AlertEvent | None:
        quote = tick.quotes.get(spec.symbol)
        if quote is None:
            return None
        price = Decimal(str(quote.price))
        if price == spec.price:
            return None  # touching the line is not a side change
        side = "above" if price > spec.price else "below"
        prior = self._last_side.get(alert.id)
        self._last_side[alert.id] = side
        if prior is None or prior == side:
            return None
        word = "above" if side == "above" else "below"
        if (spec.crosses == "up") != (side == "above"):
            return None
        return self._make_event(
            alert,
            tick,
            f"price {price} crossed {word} {spec.price}",
            {"price": str(price), "threshold": str(spec.price)},
        )

    def _eval_pct(
        self, alert: Alert, spec: PercentChangeSpec, tick: TickData
    ) -> AlertEvent | None:
        quote = tick.quotes.get(spec.symbol)
        if quote is None:
            return None
        if spec.window != "session":
            if alert.id not in self._warned_deferred:
                self._warned_deferred.add(alert.id)
                logger.warning(
                    "percent_change window %r deferred to Phase 5; alert %s "
                    "will never fire in v1",
                    spec.window,
                    alert.id,
                )
            return None
        if quote.change_pct is None:
            logger.warning(
                "quote for %s has no change_pct; percent_change alert %s skipped",
                spec.symbol,
                alert.id,
            )
            return None
        change_pct = float(quote.change_pct)
        if not self._edge(alert, abs(change_pct) >= spec.threshold_pct):
            return None
        return self._make_event(
            alert,
            tick,
            f"|change_pct| {change_pct:.2f}% >= threshold {spec.threshold_pct}%",
            {"change_pct": change_pct, "threshold_pct": spec.threshold_pct},
        )

    def _eval_volume(
        self, alert: Alert, spec: VolumeSpikeSpec, tick: TickData
    ) -> AlertEvent | None:
        bars = tick.bars_recent.get(spec.symbol) or []
        if len(bars) < spec.avg_window + 1:
            return None
        trailing = bars[-(spec.avg_window + 1) : -1]
        current = bars[-1]
        avg = sum(b.volume for b in trailing) / len(trailing)
        if avg <= 0:
            return None
        ratio = current.volume / avg
        if not self._edge(alert, ratio >= spec.ratio_vs_avg):
            return None
        return self._make_event(
            alert,
            tick,
            f"volume {current.volume} = {ratio:.2f}x avg({int(avg)}) "
            f">= {spec.ratio_vs_avg}x",
            {"current_volume": current.volume, "avg_volume": avg, "ratio": ratio},
        )

    @staticmethod
    def _make_event(
        alert: Alert, tick: TickData, condition: str, context: dict[str, Any]
    ) -> AlertEvent:
        return AlertEvent(
            alert_id=alert.id,
            ts=tick.ts,
            symbol=alert.spec.symbol,
            condition=condition,
            context=context,
        )

    # ---- NG7 delivery ----------------------------------------------------

    def _deliver(
        self,
        event: AlertEvent,
        journal_write: Callable[[JournalEvent], None] | None,
        agent_notify: Callable[[AlertEvent], None] | None,
    ) -> None:
        """Deliver to the two NG7 sinks. A failing sink never blocks the other."""
        if journal_write is None:
            event.context["delivery"] = "journal_skipped"
            with self._lock:
                warn = not self._warned_unbound
                self._warned_unbound = True
            if warn:
                logger.warning(
                    "alert %s fired but no journal_write sink is bound; "
                    "journal delivery skipped (call bind_sinks)",
                    event.alert_id,
                )
        else:
            try:
                journal_write(
                    JournalEvent(
                        ts=event.ts,
                        session_id=self.session_id,
                        event_type="alert",
                        payload={
                            "alert_id": event.alert_id,
                            "symbol": event.symbol,
                            "condition": event.condition,
                            "context": event.context,
                        },
                    )
                )
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception(
                    "journal_write sink failed for alert %s", event.alert_id
                )
        if agent_notify is not None:
            try:
                agent_notify(event)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception(
                    "agent_notify sink failed for alert %s", event.alert_id
                )


_STATE: dict[str, AlertManager] = {}


def get_manager() -> AlertManager:
    """Process-wide session manager (lazily created)."""
    if "manager" not in _STATE:
        _STATE["manager"] = AlertManager()
    return _STATE["manager"]


def reset_manager_for_tests() -> None:
    """Drop the process-wide manager so tests start clean."""
    _STATE.clear()


def bind_session(
    journal: Any, agent_notify: Callable[[AlertEvent], None] | None = None
) -> AlertManager:
    """Bind the process-wide manager's NG7 sinks to a session journal.

    ``journal`` is the session's ``openbb_core_journal.JournalWriter`` (anything
    with ``write(event)``). Alert events are written to it as ``alert``
    ``JournalEvent``s. This MUST be called by ``IntradaySession`` at session
    start (Phase 2 owner; not wired here) so router/CLI alerts reach the
    journal. Until bound, the manager warns loudly and tags events
    ``journal_skipped`` rather than dropping them silently.
    """
    manager = get_manager()
    manager.bind_sinks(journal.write, agent_notify)
    return manager
