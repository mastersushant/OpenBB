"""Router for obb.fmp_trading.alert.* (P4.3).

Thin bindings over the process-wide ``AlertManager`` (``get_manager()``). All
commands return bare ``OBBject`` (never ``OBBject[Model]``). The evaluator is
deterministic and delivery stays within the NG7 sinks owned by the manager.
"""

# from __future__ import annotations  # removed: breaks FastAPI OBBject resolution (#824)
# pylint: disable=redefined-builtin

import math
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from openbb_core.app.model.example import APIEx
from openbb_core.app.model.obbject import OBBject
from openbb_core.app.router import Router

from openbb_fmp_trading.core.alert_manager import get_manager
from openbb_fmp_trading.models.alert import (
    AlertSpec,
    PercentChangeSpec,
    PriceThresholdSpec,
    VolumeSpikeSpec,
)
from openbb_fmp_trading.models.session_state import TickData

router = Router(prefix="/alert")


def _clean_symbol(symbol: str) -> str:
    cleaned = (symbol or "").strip()
    if not cleaned:
        raise ValueError("symbol must not be empty")
    return cleaned


def _positive_price(price: str | float | Decimal) -> Decimal:
    try:
        value = Decimal(str(price))
    except InvalidOperation as exc:
        raise ValueError(f"price is not a number: {price!r}") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError(f"price must be a positive number, got {price!r}")
    return value


def _require_positive(name: str, value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive number, got {value!r}")


def build_spec(  # pylint: disable=R0913,R0917
    kind: str,
    symbol: str,
    crosses: str | None = None,
    price: str | float | Decimal | None = None,
    threshold_pct: float | None = None,
    window: str | None = None,
    ratio_vs_avg: float | None = None,
    avg_window: int = 20,
) -> AlertSpec:
    """Build an ``AlertSpec`` from flat parameters; ValueError on bad input."""
    symbol = _clean_symbol(symbol)
    if kind == "price_threshold" and crosses and price is not None:
        return PriceThresholdSpec(
            symbol=symbol, crosses=crosses, price=_positive_price(price)
        )
    if kind == "percent_change" and threshold_pct is not None and window:
        _require_positive("threshold_pct", threshold_pct)
        return PercentChangeSpec(
            symbol=symbol, threshold_pct=threshold_pct, window=window
        )
    if kind == "volume_spike" and ratio_vs_avg is not None:
        _require_positive("ratio_vs_avg", ratio_vs_avg)
        if avg_window < 1:
            raise ValueError(f"avg_window must be >= 1, got {avg_window}")
        return VolumeSpikeSpec(
            symbol=symbol, ratio_vs_avg=ratio_vs_avg, avg_window=avg_window
        )
    raise ValueError(f"missing or invalid parameters for alert kind {kind!r}")


@router.command(
    methods=["POST"],
    examples=[
        APIEx(
            description="Alert when AAPL crosses above 180.",
            parameters={
                "kind": "price_threshold",
                "symbol": "AAPL",
                "crosses": "up",
                "price": "180",
            },
        )
    ],
)
def create(  # pylint: disable=R0913,R0917
    kind: Literal["price_threshold", "percent_change", "volume_spike"],
    symbol: str,
    crosses: Literal["up", "down"] | None = None,
    price: str | None = None,
    threshold_pct: float | None = None,
    window: Literal["session", "1h", "5m"] | None = None,
    ratio_vs_avg: float | None = None,
    avg_window: int = 20,
) -> OBBject:
    """Create an alert for the current session."""
    spec = build_spec(
        kind, symbol, crosses, price, threshold_pct, window, ratio_vs_avg, avg_window
    )
    alert = get_manager().create(spec)
    return OBBject(results=alert.model_dump(mode="json"))


@router.command(methods=["GET"], examples=[APIEx(parameters={})])
def list_alerts(active_only: bool = True) -> OBBject:
    """List registered alerts (active only by default)."""
    alerts = get_manager().list(active_only=active_only)
    return OBBject(results=[a.model_dump(mode="json") for a in alerts])


@router.command(methods=["POST"], examples=[APIEx(parameters={"alert_id": "abc"})])
def delete(alert_id: str) -> OBBject:
    """Delete an alert by id; ``deleted`` is False when the id is unknown."""
    return OBBject(results={"deleted": get_manager().delete(alert_id)})


@router.command(methods=["POST"])
def evaluate(tick: dict[str, Any]) -> OBBject:
    """Evaluate all active alerts against one tick and return fired events."""
    events = get_manager().evaluate(TickData.model_validate(tick))
    return OBBject(results=[e.model_dump(mode="json") for e in events])


@router.command(methods=["GET"], examples=[APIEx(parameters={})])
def history() -> OBBject:
    """Return every alert event fired this session, oldest first."""
    return OBBject(results=[e.model_dump(mode="json") for e in get_manager().history()])
