"""Vocabularies and models of the filing reconciliation tools (#1350, HFP-P11).

Split out of :mod:`.filing_reconcile` (which imports from here, never the other
way round). Statuses and limitation codes are closed vocabularies; see
``specs/gh-1350-hfp-filing-reconcile/plan.md`` section 2 for their meaning.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

MATCH_TOLERANCE = 0.01
REPEAT_RUN = 3
# An annual duration fact spans one fiscal year: 52/53-week years included.
ANNUAL_SPAN_DAYS = (350, 380)

Status = Literal["match", "discrepancy", "diagnostic", "unknown", "not_applicable"]
Limitation = Literal[
    "source_unavailable",
    "truncated_filing",
    "unsupported_tag",
    "period_not_matched",
    # Several distinct annual values of one duration concept share a period end
    # (after the latest-filed restatement rule): that period is not compared.
    "period_ambiguous",
    "share_class_ambiguous",
    "unit_mismatch",
    "restated",
    "repeated_shares",
    "vendor_value_missing",
    "estimate_period_missing",
]
CHECKS = (
    "cover_shares",
    "float_vs_shares",
    "preferred_equity",
    "cogs_basis",
    "cash",
    "fair_value_gains",
    "diluted_shares",
    "estimate_coverage",
)
PHASES = tuple(f"p{i}" for i in range(1, 8))
COVER_TAG = ("dei", "EntityCommonStockSharesOutstanding", "shares")
ANNUAL_TAGS: dict[str, tuple[str, str]] = {
    "StockholdersEquity": ("us-gaap", "USD"),
    "TemporaryEquityCarryingAmountAttributableToParent": ("us-gaap", "USD"),
    "CostOfRevenue": ("us-gaap", "USD"),
    "CashAndCashEquivalentsAtCarryingValue": ("us-gaap", "USD"),
    "FairValueAdjustmentOfWarrants": ("us-gaap", "USD"),
    "OperatingIncomeLoss": ("us-gaap", "USD"),
    "WeightedAverageNumberOfDilutedSharesOutstanding": ("us-gaap", "shares"),
}
# Flow (duration) concepts: only rows spanning one fiscal year are annual. A
# Q4 (three-month) row reported inside a 10-K with ``fp == FY`` is not.
DURATION_TAGS = frozenset(
    {
        "CostOfRevenue",
        "FairValueAdjustmentOfWarrants",
        "OperatingIncomeLoss",
        "WeightedAverageNumberOfDilutedSharesOutstanding",
    }
)
# Vendor fields each check reads, and the pipeline phases that consume them.
CHECK_PHASES: dict[str, tuple[str, ...]] = {
    "cover_shares": ("p1", "p4"),
    "float_vs_shares": ("p1", "p4"),
    "preferred_equity": ("p4",),
    "cogs_basis": ("p2",),
    "cash": ("p2", "p4"),
    "fair_value_gains": ("p2",),
    "diluted_shares": ("p4",),
    "estimate_coverage": ("p1", "p7"),
}
SYMBOL_PATTERN = r"^[A-Za-z0-9.\-]+$"


def _iso_date(value: str) -> str:
    date.fromisoformat(value)  # raises ValueError -> 422 for e.g. 2026-13-45
    return value


IsoDate = Annotated[
    str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(_iso_date)
]
Symbol = Annotated[str, Field(min_length=1, max_length=10, pattern=SYMBOL_PATTERN)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FilingFact(_Strict):
    """One reported XBRL value with its filing provenance."""

    concept: str
    unit: str
    start: IsoDate | None = None
    end: IsoDate
    value: float
    fy: int | None = None
    form: str
    filed: str
    accn: str
    prior_values: list[float] = Field(default_factory=list)


class LimitationItem(_Strict):
    """A closed-vocabulary limitation and what it applies to."""

    code: Limitation
    subject: str


class FilingEvidence(_Strict):
    """Annual filing facts for the eight checks (no vendor data)."""

    symbol: str
    cik: str | None = None
    available: bool
    cover: list[FilingFact] = Field(default_factory=list)
    annual: dict[str, list[FilingFact]] = Field(default_factory=dict)
    latest_fy: int | None = None
    limitations: list[LimitationItem] = Field(default_factory=list)


class FilingEvidenceRequest(_Strict):
    """Symbol and evaluation date (facts filed after ``as_of`` are ignored)."""

    symbol: Symbol
    as_of: IsoDate


class VendorPeriod(_Strict):
    """One fmp_cached annual period (values as the vendor reports them)."""

    period_ending: str
    total_common_equity: float | None = None
    cash_and_cash_equivalents: float | None = None
    cost_of_revenue: float | None = None
    operating_income: float | None = None
    weighted_average_diluted_shares_outstanding: float | None = None


class VendorSnapshot(_Strict):
    """fmp_cached values the checks compare (never modified).

    ``estimate_dates`` are the analyst-estimate period dates as the vendor
    reports them; the fiscal year is derived against the filing (plan section 2).
    """

    shares_outstanding: float | None = None
    shares_date: str | None = None
    float_shares: float | None = None
    annual: list[VendorPeriod] = Field(default_factory=list)
    estimate_dates: list[str] = Field(default_factory=list)


class CheckResult(_Strict):
    """Outcome of one matched-basis diagnostic."""

    check: str
    status: Status
    periods: list[str] = Field(default_factory=list)
    filing_values: list[float | None] = Field(default_factory=list)
    vendor_values: list[float | None] = Field(default_factory=list)
    filing_refs: list[str] = Field(default_factory=list)
    limitations: list[LimitationItem] = Field(default_factory=list)


class ReconciliationRequest(_Strict):
    """Filing evidence only: pipeline output is rejected (extra=forbid)."""

    symbol: Symbol
    as_of: IsoDate
    filing: FilingEvidence


class ReconciliationReport(_Strict):
    """VendorReconciliationReport: eight checks, no cache side effects."""

    symbol: str
    as_of: str
    filing_available: bool
    pipeline_inputs_seen: Literal[False] = False
    checks: list[CheckResult]
    vendor: VendorSnapshot


class PhaseEvidenceRequest(_Strict):
    """The ``story_single_name_analysis`` response."""

    analysis: dict[str, Any]


class PhaseEvidence(_Strict):
    """One phase's gate, verdict and source timestamp."""

    phase: str
    ran: bool
    gate_passed: bool | None = None
    gate_notes: str | None = None
    verdict: str | int | None = None
    source_as_of: str | None = None
    source_as_of_status: Literal["known", "as_of_unknown", "not_run"]


class PhaseEvidenceResponse(_Strict):
    """Per-phase evidence plus the bridge's provenance."""

    phases: list[PhaseEvidence]
    stopped_at: str | None = None
    provenance: dict[str, Any] = Field(default_factory=dict)


class MemoRequest(_Strict):
    """Reconciliation and phase evidence."""

    reconciliation: ReconciliationReport
    phases: PhaseEvidenceResponse


class ScoreRow(_Strict):
    """One plain-language scorecard row."""

    item: str
    kind: Literal["vendor_check", "phase_gate"]
    score: Literal["PASS", "CAUTION", "FAIL", "UNKNOWN", "N/A"]
    codes: list[str] = Field(default_factory=list)


class DifferenceRow(_Strict):
    """A check outcome next to a pipeline phase that used the vendor value."""

    check: str
    status: Status
    phase: str
    phase_status: Literal["ran", "abstained"]
    gate_passed: bool | None = None
    verdict: str | int | None = None


class Memo(_Strict):
    """Scorecard and "Differences vs. pipeline" (no trade levels)."""

    symbol: str
    scorecard: list[ScoreRow]
    differences: list[DifferenceRow]
    abstained: bool
    abstain_reason: Limitation | None = None
