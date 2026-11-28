"""Risk attribution, catalysts and x-ray evidence story tools (#1348, HFP-P10).

Routes under ``/api/v1/story/analytics`` (included by
:func:`~openbb_mcp_server.story_adapters.analytics.compose_story_analytics_app`):

- ``POST /risk_contribution``: parametric VaR and its Euler split per holding,
  over caller-supplied daily return series (the "pre-computed returns"
  contract of ``risk_router.metrics``).
- ``POST /catalysts``: earnings, dividend and split calendar for the held
  symbols, over an explicit ``as_of`` window so a run is reproducible.
- ``POST /xray_evidence``: a pure merge of the four x-ray stage outputs into
  per-section as-of, coverage and a closed limitation vocabulary.

The math is the existing engines' (``analytics.risk`` and
``analytics.events_smartmoney``); nothing is reimplemented. Missing data is
never filled: a holding without a series, or with a series of another date, is
listed with a ``null`` contribution and a limitation code; covered weights are
not renormalized. Provider data comes through one seam, ``_calendar_rows``.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Annotated, Any, Literal, get_args

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, status
from openbb_core.app.service.auth_service import AuthService
from openbb_portfolio_intel.analytics.events_smartmoney import (
    EventType,
    merge_event_calendars,
)
from openbb_portfolio_intel.analytics.risk import (
    component_var,
    portfolio_volatility,
)
from openbb_portfolio_intel.routers import events_router
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

__all__ = ["LIMITATION_CODES", "build_router"]

MAX_BASKET = 200
MAX_OBSERVATIONS = 2600
MAX_ROWS = 5000
LimitationCode = Literal[
    "missing_constituents",
    "opaque_position",
    "mismatched_as_of",
    "as_of_unknown",
    "provider_data_absent",
    "missing_returns",
]
LIMITATION_CODES: tuple[str, ...] = get_args(LimitationCode)
SectionName = Literal["lookthrough", "concentration", "risk_attribution", "catalysts"]
CatalystKind = Literal["earnings", "dividend", "splits"]
_KINDS: list[CatalystKind] = ["earnings", "dividend", "splits"]
# Each calendar's event-date field in the standard provider models.
_DATE_FIELD = {
    "earnings": "report_date",
    "dividend": "ex_dividend_date",
    "splits": "date",
}
_EVENT_TYPE = {
    "earnings": EventType.EARNINGS,
    "dividend": EventType.DIVIDEND,
    "splits": EventType.SPLIT,
}
_SYMBOL = Annotated[
    str, Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9.\-^=]+$")
]


def _json_safe(value: Any) -> Any:
    """Replace NaN or infinity with text, so the 422 response stays valid JSON."""
    if isinstance(value, float) and not math.isfinite(value):
        return f"non-finite number ({value})"
    return value


_RETURN = Annotated[float, BeforeValidator(_json_safe), Field(allow_inf_nan=False)]
_NUMBER = Annotated[float, BeforeValidator(_json_safe), Field(allow_inf_nan=False)]


def _calendar_rows(kind: str, start: date, end: date) -> list[dict[str, Any]]:
    """Return one calendar's rows as ``{"symbol", "date"}`` from ``fmp_cached``."""
    response = events_router._fetch_calendar(  # pylint: disable=protected-access
        kind, start_date=start, end_date=end, provider="fmp_cached"
    )
    field = _DATE_FIELD[kind]
    rows = []
    for row in events_router._extract_rows(  # pylint: disable=protected-access
        response
    ):
        when = getattr(row, field, None)
        # Some provider models parse their date into a datetime.
        rows.append(
            {
                "symbol": getattr(row, "symbol", None),
                "date": when.date() if isinstance(when, datetime) else when,
            }
        )
    return rows


# --- Requests -------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HoldingWeight(_Strict):
    """One holding and its face weight as a fraction of the book."""

    symbol: _SYMBOL
    weight: Annotated[
        float, BeforeValidator(_json_safe), Field(ge=0, allow_inf_nan=False)
    ]


class ReturnSeries(_Strict):
    """One holding's daily returns, ending on ``as_of``."""

    symbol: _SYMBOL
    as_of: date
    values: list[_RETURN] = Field(min_length=2, max_length=MAX_OBSERVATIONS)


class RiskContributionRequest(_Strict):
    """Face weights plus each holding's pre-computed return series."""

    as_of: date
    weights: list[HoldingWeight] = Field(min_length=1, max_length=MAX_BASKET)
    returns: list[ReturnSeries] = Field(default_factory=list, max_length=MAX_BASKET)
    confidence: Annotated[
        float, BeforeValidator(_json_safe), Field(gt=0, lt=1, allow_inf_nan=False)
    ] = 0.95

    @model_validator(mode="after")
    def _distinct(self):
        for name, symbols in (
            ("weights", [p.symbol for p in self.weights]),
            ("returns", [s.symbol for s in self.returns]),
        ):
            if len(set(symbols)) != len(symbols):
                raise ValueError(f"{name} repeat a symbol")
        return self


class CatalystRequest(_Strict):
    """Held symbols and an explicit window start."""

    as_of: date
    symbols: list[_SYMBOL] = Field(min_length=1, max_length=MAX_BASKET)
    days_ahead: int = Field(30, ge=1, le=90)
    kinds: list[CatalystKind] = Field(
        default_factory=lambda: list(_KINDS), min_length=1, max_length=len(_KINDS)
    )


# --- Responses (also the evidence inputs) ----------------------------------


class RiskRow(BaseModel):
    """One holding's share of parametric VaR, or why it has none."""

    symbol: str
    weight: float
    series_as_of: date | None
    component_var: float | None
    share: float | None
    excluded: LimitationCode | None


class RiskContributionResponse(BaseModel):
    """Covered-portfolio VaR and its Euler split; excluded names stay listed."""

    as_of: date
    confidence: float
    total_weight: float
    covered_weight: float
    portfolio_volatility: float | None
    value_at_risk: float | None
    contributions: list[RiskRow]


class CatalystEvent(BaseModel):
    """One held symbol's calendar event."""

    symbol: str
    date: date
    event_type: str


class CatalystFeed(BaseModel):
    """Whether one calendar was read, and how many rows it returned."""

    kind: CatalystKind
    status: Literal["read", "absent"]
    rows: int


class CatalystResponse(BaseModel):
    """Chronological events for the held symbols, and per-feed status."""

    as_of: date
    window_start: date
    window_end: date
    events: list[CatalystEvent]
    feeds: list[CatalystFeed]
    coverage: float


class _Loose(BaseModel):
    """A stage output: fields the merge does not read are ignored."""

    model_config = ConfigDict(extra="ignore")


class _Key(_Loose):
    key: str = Field(max_length=200)
    weight: _NUMBER


class _Opaque(_Loose):
    symbol: str = Field(max_length=200)
    reason: str = Field(max_length=500)


class _FundAsOf(_Loose):
    symbol: str = Field(max_length=200)
    period_ending: date | None = None


class LookthroughEvidence(_Loose):
    """The ``story_basket_effective_positions`` output."""

    positions: list[_Key] = Field(max_length=MAX_ROWS)
    non_nport: list[Annotated[str, Field(max_length=200)]] = Field(
        max_length=MAX_BASKET
    )
    opaque: list[_Opaque] = Field(max_length=MAX_BASKET)
    nport_as_of: list[_FundAsOf] = Field(default_factory=list, max_length=MAX_BASKET)


class ConcentrationEvidence(_Loose):
    """The ``story_concentration`` output (only its presence is merged)."""

    hhi: _NUMBER


class _RiskRowIn(_Loose):
    symbol: str = Field(max_length=200)
    series_as_of: date | None = None
    excluded: LimitationCode | None = None


class RiskEvidence(_Loose):
    """The ``story_risk_contribution`` output."""

    as_of: date
    total_weight: _NUMBER
    covered_weight: _NUMBER
    contributions: list[_RiskRowIn] = Field(max_length=MAX_BASKET)


class _FeedIn(_Loose):
    kind: CatalystKind
    status: Literal["read", "absent"]


class CatalystEvidence(_Loose):
    """The ``story_catalyst_calendar`` output."""

    as_of: date
    feeds: list[_FeedIn] = Field(max_length=len(_KINDS))
    coverage: _NUMBER


class XrayEvidenceRequest(_Strict):
    """The four x-ray stage outputs and the x-ray as-of date."""

    as_of: date
    lookthrough: LookthroughEvidence
    concentration: ConcentrationEvidence
    risk: RiskEvidence
    catalysts: CatalystEvidence


class Limitation(BaseModel):
    """One visible gap: a closed code, its section and its subject."""

    code: LimitationCode
    section: SectionName
    subject: str


class Source(BaseModel):
    """One data source and its as-of date (``null`` when unknown)."""

    source: str
    as_of: date | None


class Section(BaseModel):
    """One x-ray section's sources, coverage and limitations."""

    section: SectionName
    sources: list[Source]
    coverage: float
    limitations: list[Limitation]


class XrayEvidenceResponse(BaseModel):
    """Per-section evidence and the flat union of limitations."""

    as_of: date
    status: Literal["complete", "partial"]
    coverage_min: float
    sections: list[Section]
    limitations: list[Limitation]


# --- Tool bodies ----------------------------------------------------------


def risk_contribution(request: RiskContributionRequest) -> RiskContributionResponse:
    """Euler split of parametric VaR over the holdings with a same-day series."""
    series = {s.symbol: s for s in request.returns}
    rows: list[dict[str, Any]] = []
    covered: list[tuple[HoldingWeight, ReturnSeries]] = []
    for position in request.weights:
        found = series.get(position.symbol)
        excluded: str | None = None
        if found is None:
            excluded = "missing_returns"
        elif found.as_of != request.as_of:
            excluded = "mismatched_as_of"
        else:
            covered.append((position, found))
        rows.append(
            {
                "symbol": position.symbol,
                "weight": position.weight,
                "series_as_of": found.as_of if found else None,
                "component_var": None,
                "share": None,
                "excluded": excluded,
            }
        )
    if len({len(s.values) for _, s in covered}) > 1:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "covered return series must have the same number of observations",
        )
    volatility = value_at_risk = None
    if covered:
        weights = np.array([p.weight for p, _ in covered])
        matrix = np.array([s.values for _, s in covered])
        cov = np.atleast_2d(np.cov(matrix, ddof=1))
        volatility = portfolio_volatility(weights, cov)
        if volatility > 0:
            components = component_var(weights, cov, request.confidence)
            value_at_risk = float(components.sum())
            by_symbol = dict(zip((p.symbol for p, _ in covered), components))
            for row in rows:
                if row["symbol"] in by_symbol:
                    part = float(by_symbol[row["symbol"]])
                    row["component_var"] = part
                    row["share"] = part / value_at_risk
        else:
            # Flat covered series: nothing attributable, so say so loudly.
            flat = {p.symbol for p, _ in covered}
            for row in rows:
                if row["symbol"] in flat:
                    row["excluded"] = "missing_returns"
    if not covered or not volatility:
        logger.warning(
            "risk_contribution: no attributable risk from a %d-holding basket "
            "(%d covered series) — every series is missing, dated otherwise "
            "or flat",
            len(request.weights),
            len(covered),
        )
    return RiskContributionResponse(
        as_of=request.as_of,
        confidence=request.confidence,
        total_weight=sum(p.weight for p in request.weights),
        covered_weight=sum(p.weight for p, _ in covered),
        portfolio_volatility=volatility,
        value_at_risk=value_at_risk,
        contributions=[RiskRow(**row) for row in rows],
    )


def catalyst_calendar(request: CatalystRequest) -> CatalystResponse:
    """Merge the requested calendars for the held symbols over the window."""
    start = request.as_of
    end = start + timedelta(days=request.days_ahead)
    kinds = list(dict.fromkeys(request.kinds))
    feeds: list[CatalystFeed] = []
    events = []
    for kind in kinds:
        try:
            rows = _calendar_rows(kind, start, end)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("catalysts: %s calendar unavailable: %s", kind, exc)
            feeds.append(CatalystFeed(kind=kind, status="absent", rows=0))
            continue
        feeds.append(CatalystFeed(kind=kind, status="read", rows=len(rows)))
        converted = (
            events_router._row_to_event(  # pylint: disable=protected-access
                SimpleNamespace(**row), _EVENT_TYPE[kind], source="fmp_cached"
            )
            for row in rows
        )
        events.append([e for e in converted if e is not None])
    merged = merge_event_calendars({s.upper() for s in request.symbols}, *events)
    read = sum(1 for f in feeds if f.status == "read")
    return CatalystResponse(
        as_of=request.as_of,
        window_start=start,
        window_end=end,
        events=[
            CatalystEvent(symbol=e.symbol, date=e.date, event_type=e.event_type.value)
            for e in merged
            if start <= e.date <= end
        ],
        feeds=feeds,
        coverage=read / len(kinds),
    )


class _Collector:
    """Limitations of one section, deduplicated in first-seen order."""

    def __init__(self, section: SectionName, as_of: date) -> None:
        self.section = section
        self.as_of = as_of
        self.sources: list[Source] = []
        self.items: dict[tuple[str, str], Limitation] = {}

    def add(self, code: LimitationCode, subject: str) -> None:
        self.items.setdefault(
            (code, subject),
            Limitation(code=code, section=self.section, subject=subject),
        )

    def source(self, name: str, subject: str, as_of: date | None) -> None:
        self.sources.append(Source(source=f"{name}:{subject}", as_of=as_of))
        if as_of is None:
            self.add("as_of_unknown", subject)
        elif as_of != self.as_of:
            self.add("mismatched_as_of", subject)

    def section_of(self, coverage: float, inputs: int) -> Section:
        if inputs and coverage <= 0:
            logger.warning(
                "xray_evidence: section %s has zero coverage from %d inputs",
                self.section,
                inputs,
            )
        return Section(
            section=self.section,
            sources=self.sources,
            coverage=coverage,
            limitations=list(self.items.values()),
        )


def _lookthrough(request: XrayEvidenceRequest) -> tuple[Section, float]:
    look = request.lookthrough
    out = _Collector("lookthrough", request.as_of)
    for fund in look.nport_as_of:
        out.source("nport", fund.symbol, fund.period_ending)
    for symbol in look.non_nport:
        out.add("missing_constituents", symbol)
    missing = set(look.non_nport)
    for item in look.opaque:
        if item.symbol not in missing:
            out.add("opaque_position", item.symbol)
    total = sum(p.weight for p in look.positions)
    unknown = sum(p.weight for p in look.positions if p.key in missing)
    coverage = (total - unknown) / total if total > 0 else 0.0
    return out.section_of(coverage, len(look.positions)), coverage


def xray_evidence(request: XrayEvidenceRequest) -> XrayEvidenceResponse:
    """Merge the stage outputs; derive as-of, coverage and limitations."""
    lookthrough, look_coverage = _lookthrough(request)
    concentration = _Collector("concentration", request.as_of)
    concentration.sources.append(
        Source(source="effective_positions", as_of=request.as_of)
    )
    risk = _Collector("risk_attribution", request.as_of)
    if request.risk.as_of != request.as_of:
        risk.add("mismatched_as_of", "risk_attribution")
    for row in request.risk.contributions:
        if row.series_as_of is not None:
            risk.source("returns", row.symbol, row.series_as_of)
        if row.excluded is not None:
            risk.add(row.excluded, row.symbol)
    total = request.risk.total_weight
    risk_coverage = request.risk.covered_weight / total if total > 0 else 0.0
    catalysts = _Collector("catalysts", request.as_of)
    for feed in request.catalysts.feeds:
        if feed.status == "read":
            catalysts.source("calendar", feed.kind, request.catalysts.as_of)
        else:
            catalysts.add("provider_data_absent", feed.kind)
    sections = [
        lookthrough,
        concentration.section_of(look_coverage, len(request.lookthrough.positions)),
        risk.section_of(risk_coverage, len(request.risk.contributions)),
        catalysts.section_of(request.catalysts.coverage, len(request.catalysts.feeds)),
    ]
    limitations = [item for s in sections for item in s.limitations]
    return XrayEvidenceResponse(
        as_of=request.as_of,
        status="partial" if limitations else "complete",
        coverage_min=min(s.coverage for s in sections),
        sections=sections,
        limitations=limitations,
    )


def build_router() -> APIRouter:
    """Return the risk, catalyst and x-ray evidence routes."""
    router = APIRouter(prefix="/api/v1/story/analytics", tags=["story"])
    authenticated = [Depends(AuthService().auth_hook)]

    @router.post(
        "/risk_contribution",
        operation_id="story_risk_contribution",
        dependencies=authenticated,
        openapi_extra={"mcp_config": {"name": "story_risk_contribution"}},
    )
    def story_risk_contribution(
        request: RiskContributionRequest,
    ) -> RiskContributionResponse:
        """Parametric VaR and each holding's Euler component of it.

        Only holdings whose return series ends on ``as_of`` are covered;
        others are listed with a null contribution and ``missing_returns``
        or ``mismatched_as_of``. Weights are face weights, never renormalized.
        """
        return risk_contribution(request)

    @router.post(
        "/catalysts",
        operation_id="story_catalyst_calendar",
        dependencies=authenticated,
        openapi_extra={"mcp_config": {"name": "story_catalyst_calendar"}},
    )
    def story_catalyst_calendar(request: CatalystRequest) -> CatalystResponse:
        """Earnings, dividend and split events for the held symbols.

        The window is ``as_of`` to ``as_of + days_ahead``. A calendar the
        provider cannot serve is reported ``absent``, never as an empty feed.
        """
        return catalyst_calendar(request)

    @router.post(
        "/xray_evidence",
        operation_id="story_xray_evidence",
        dependencies=authenticated,
        openapi_extra={"mcp_config": {"name": "story_xray_evidence"}},
    )
    def story_xray_evidence(request: XrayEvidenceRequest) -> XrayEvidenceResponse:
        """As-of, coverage and limitations of one x-ray, per section.

        Status is ``complete`` only with zero limitations. Nothing is filled.
        """
        return xray_evidence(request)

    return router
