"""Typed journal events for techtrade scan / plan / simulate (#157 part A, PRD J5).

Ten closed event subclasses of the shared :class:`openbb_core_journal.JournalEvent`. Each fixes its
``event_type`` and validates ``payload`` against a typed pydantic payload model (closed base, typed
payload -- PRD section 3 D2), so a malformed payload fails at construction and on read.
Payloads carry the full domain objects (``MoverSignal``, ``Order``, ``Fill``, ``Recommendation``)
so a later replay can rebuild the ``TradePlan`` list without re-running the live signal chain.
``schema_version`` is the core's ``CURRENT_SCHEMA_VERSION`` (1). Serialization is NDJSON via the
core ``JournalWriter``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, ClassVar, Literal

from openbb_core_journal import JournalEvent
from pydantic import BaseModel, ConfigDict, field_validator

from openbb_techtrade.models import (
    EntryExitRule,
    Fill,
    IndicatorVote,
    MoverSignal,
    Order,
    Recommendation,
)


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MoverRankedPayload(_Payload):
    """A mover ranked within its segment."""

    segment: str
    metric: str
    as_of: date
    symbol: str
    rank: int
    pct_change: float
    volume: Decimal


class IndicatorComputedPayload(_Payload):
    """The indicator set evaluated for a symbol (``family:name`` entries)."""

    symbol: str
    as_of: date
    indicators: list[str]


class VoteCastPayload(_Payload):
    """One indicator vote feeding a symbol's composite."""

    symbol: str
    as_of: date
    vote: IndicatorVote


class SignalRankedPayload(_Payload):
    """The composite signal for a symbol (replay input)."""

    plan_id: str | None = None

    signal: MoverSignal


class PlanSizedPayload(_Payload):
    """Sizing inputs and result for a plan (replay input)."""

    plan_id: str | None = None

    symbol: str
    as_of: date
    preset: str
    risk: float
    entry: Decimal
    atr: float
    position_size: Decimal
    rule: EntryExitRule


class OrderGeneratedPayload(_Payload):
    """One order leg generated for a plan."""

    plan_id: str | None = None

    symbol: str
    order: Order


class FillSimulatedPayload(_Payload):
    """One paper fill produced by the simulator."""

    plan_id: str | None = None

    symbol: str
    fill: Fill


class RecommendationBuiltPayload(_Payload):
    """The recommendation attached to a plan; ``filled`` marks a post-fill rebuild."""

    plan_id: str | None = None

    symbol: str
    filled: bool
    recommendation: Recommendation


class ScanCompletedPayload(_Payload):
    """The final ranked selection a scan returned: its plan ids, in returned order."""

    plan_ids: list[str]


class TuneAppliedPayload(_Payload):
    """A tuned indicator configuration applied for a segment."""

    segment: str
    as_of: date
    persisted: bool
    reason: str


class TechtradeEvent(JournalEvent):
    """Base for techtrade events: validates ``payload`` against ``payload_model``."""

    payload_model: ClassVar[type[_Payload]]

    @field_validator("payload", mode="after")
    @classmethod
    def _validate_payload(cls, value: dict[str, Any]) -> dict[str, Any]:
        model = cls.payload_model.model_validate(value)
        return model.model_dump(mode="json")


class MoverRanked(TechtradeEvent):
    """``mover_ranked`` event."""

    payload_model = MoverRankedPayload
    event_type: Literal["mover_ranked"] = "mover_ranked"


class IndicatorComputed(TechtradeEvent):
    """``indicator_computed`` event."""

    payload_model = IndicatorComputedPayload
    event_type: Literal["indicator_computed"] = "indicator_computed"


class VoteCast(TechtradeEvent):
    """``vote_cast`` event."""

    payload_model = VoteCastPayload
    event_type: Literal["vote_cast"] = "vote_cast"


class SignalRanked(TechtradeEvent):
    """``signal_ranked`` event."""

    payload_model = SignalRankedPayload
    event_type: Literal["signal_ranked"] = "signal_ranked"


class PlanSized(TechtradeEvent):
    """``plan_sized`` event."""

    payload_model = PlanSizedPayload
    event_type: Literal["plan_sized"] = "plan_sized"


class OrderGenerated(TechtradeEvent):
    """``order_generated`` event."""

    payload_model = OrderGeneratedPayload
    event_type: Literal["order_generated"] = "order_generated"


class FillSimulated(TechtradeEvent):
    """``fill_simulated`` event."""

    payload_model = FillSimulatedPayload
    event_type: Literal["fill_simulated"] = "fill_simulated"


class RecommendationBuilt(TechtradeEvent):
    """``recommendation_built`` event."""

    payload_model = RecommendationBuiltPayload
    event_type: Literal["recommendation_built"] = "recommendation_built"


class ScanCompleted(TechtradeEvent):
    """``scan_completed`` event."""

    payload_model = ScanCompletedPayload
    event_type: Literal["scan_completed"] = "scan_completed"


class TuneApplied(TechtradeEvent):
    """``tune_applied`` event."""

    payload_model = TuneAppliedPayload
    event_type: Literal["tune_applied"] = "tune_applied"


EVENT_TYPES: dict[str, type[TechtradeEvent]] = {
    "mover_ranked": MoverRanked,
    "indicator_computed": IndicatorComputed,
    "vote_cast": VoteCast,
    "signal_ranked": SignalRanked,
    "plan_sized": PlanSized,
    "order_generated": OrderGenerated,
    "fill_simulated": FillSimulated,
    "recommendation_built": RecommendationBuilt,
    "scan_completed": ScanCompleted,
    "tune_applied": TuneApplied,
}
