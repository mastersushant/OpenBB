"""Filing-evidence reconciliation for the single-name memo (#1350, HFP-P11).

Four read-only tools under ``/api/v1/story/analytics/filing``:

- ``story_filing_evidence`` reads public SEC company facts (XBRL) through the
  seam :func:`_company_facts` and keeps the annual facts the eight W2 checks
  need, with filing provenance (accession, form, filed date). Facts filed
  after ``as_of`` are ignored.
- ``story_vendor_reconciliation`` compares fmp_cached values (seam
  :func:`_vendor_snapshot`) with those facts on a matched basis. Its request
  takes filing evidence only, so it cannot see pipeline conclusions.
- ``story_phase_evidence`` reads the ``story_single_name_analysis`` response
  (the real seven-phase pipeline) and keeps each phase's gate, verdict and
  source timestamp.
- ``story_reconcile_memo`` builds the scorecard and the "Differences vs.
  pipeline" section, abstaining when a source is missing.

Unknowns are explicit: statuses and limitation codes are closed vocabularies
(:mod:`.filing_models`), vendor values are echoed unchanged and no alternative
XBRL tag, class sum or fill is ever applied. No prices, stops, targets or order
tickets are produced.
"""

from __future__ import annotations

import calendar
import json
import logging
from collections.abc import AsyncIterator, Iterable, Mapping
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from openbb_core.app.service.auth_service import AuthService

from .filing_models import (
    ANNUAL_SPAN_DAYS,
    ANNUAL_TAGS,
    CHECK_PHASES,
    CHECKS,
    COVER_TAG,
    DURATION_TAGS,
    MATCH_TOLERANCE,
    PHASES,
    REPEAT_RUN,
    CheckResult,
    DifferenceRow,
    FilingEvidence,
    FilingEvidenceRequest,
    FilingFact,
    Limitation,
    LimitationItem,
    Memo,
    MemoRequest,
    PhaseEvidence,
    PhaseEvidenceRequest,
    PhaseEvidenceResponse,
    ReconciliationReport,
    ReconciliationRequest,
    ScoreRow,
    Status,
    VendorPeriod,
    VendorSnapshot,
)

logger = logging.getLogger(__name__)

_VERDICT_FIELD = {
    "p3": "bullish_count",
    "p4": "valuation_verdict",
    "p7": "action_label",
}
_DATE_COLUMNS = ("date", "period_ending", "timestamp", "report_date")
_SCORE = {
    "match": "PASS",
    "diagnostic": "CAUTION",
    "discrepancy": "FAIL",
    "unknown": "UNKNOWN",
    "not_applicable": "N/A",
}
# 52/53-week fiscal years end up to a week after the nominal month/day.
_FY_SLACK = timedelta(days=7)
# SEC companyfacts read bounds (fail closed as ``source_unavailable``).
SEC_MAX_BYTES = 50 * 1024 * 1024
SEC_TIMEOUT_SECONDS = 60
# fmp_cached model field -> VendorPeriod field. The contract test asserts each
# provider field exists on the real provider data models.
BALANCE_FIELDS = {
    "total_common_equity": "total_common_equity",
    "cash_and_cash_equivalents": "cash_and_cash_equivalents",
}
INCOME_FIELDS = {
    "cost_of_revenue": "cost_of_revenue",
    "total_operating_income": "operating_income",
    "weighted_average_diluted_shares_outstanding": (
        "weighted_average_diluted_shares_outstanding"
    ),
}
STATS_FIELDS = ("date", "outstanding_shares", "float_shares")
ESTIMATE_FIELDS = ("date",)


# --------------------------------------------------------------------- filing


def _filed_by(row: Mapping[str, Any], as_of: str | None) -> bool:
    return as_of is None or str(row.get("filed", ""))[:10] <= as_of


def _span_days(row: Mapping[str, Any]) -> int | None:
    try:
        start = date.fromisoformat(str(row.get("start"))[:10])
        end = date.fromisoformat(str(row.get("end"))[:10])
    except (TypeError, ValueError):
        return None
    return (end - start).days


def _annual_rows(
    concept: str, rows: Iterable[Mapping[str, Any]], as_of: str | None
) -> list[Mapping[str, Any]]:
    """10-K rows with ``fp == FY``; duration concepts must span one year."""
    low, high = ANNUAL_SPAN_DAYS
    kept = []
    for row in rows:
        if row.get("form") not in ("10-K", "10-K/A") or row.get("fp") != "FY":
            continue
        if not _filed_by(row, as_of):
            continue
        if concept in DURATION_TAGS:
            span = _span_days(row) if row.get("start") else None
            if span is None or not low <= span <= high:
                continue  # e.g. a Q4 (three-month) row inside the 10-K
        kept.append(row)
    return kept


def _dedupe(
    concept: str, unit: str, rows: Iterable[Mapping[str, Any]]
) -> list[FilingFact]:
    """One fact per (start, end): latest filed wins, earlier values kept."""
    groups: dict[tuple[Any, Any], list[Mapping[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row.get("start"), row["end"]), []).append(row)
    facts = []
    for (start, end), group in sorted(groups.items(), key=lambda kv: kv[0][1]):
        items = sorted(group, key=lambda r: (r.get("filed", ""), r.get("accn", "")))
        last = items[-1]
        prior = [
            float(r["val"]) for r in items[:-1] if float(r["val"]) != float(last["val"])
        ]
        facts.append(
            FilingFact(
                concept=concept,
                unit=unit,
                start=start,
                end=end,
                value=float(last["val"]),
                fy=last.get("fy"),
                form=last.get("form", ""),
                filed=last.get("filed", ""),
                accn=last.get("accn", ""),
                prior_values=prior,
            )
        )
    return facts


def _split_ambiguous(facts: list[FilingFact]) -> tuple[list[FilingFact], list[str]]:
    """One fact per period end; distinct values at one end are never chosen."""
    by_end: dict[str, list[FilingFact]] = {}
    for fact in facts:
        by_end.setdefault(fact.end, []).append(fact)
    kept: list[FilingFact] = []
    ambiguous: list[str] = []
    for end, group in by_end.items():
        if len({f.value for f in group}) > 1:
            ambiguous.append(end)
        else:
            kept.append(max(group, key=lambda f: (f.filed, f.accn)))
    return kept, ambiguous


def _cover_facts(
    rows: list[Mapping[str, Any]], tag: str, unit: str
) -> list[FilingFact]:
    """Latest cover date; one fact per distinct value (latest-filed accession)."""
    latest_end = max((r["end"] for r in rows), default=None)
    distinct: dict[float, Mapping[str, Any]] = {}
    ordered = sorted(rows, key=lambda r: (r.get("filed", ""), r.get("accn", "")))
    for row in ordered:
        if row["end"] == latest_end:
            distinct[float(row["val"])] = row  # a repeated 10-K/A is not a class
    return [
        FilingFact(
            concept=tag,
            unit=unit,
            end=r["end"],
            value=float(r["val"]),
            fy=r.get("fy"),
            form=r.get("form", ""),
            filed=r.get("filed", ""),
            accn=r.get("accn", ""),
        )
        for r in distinct.values()
    ]


def filing_evidence(
    symbol: str, payload: Mapping[str, Any] | None, as_of: str | None = None
) -> FilingEvidence:
    """Normalize a company-facts payload; never substitutes another tag."""
    if not payload:
        return FilingEvidence(
            symbol=symbol,
            available=False,
            limitations=[
                LimitationItem(code="source_unavailable", subject="companyfacts")
            ],
        )
    facts = payload.get("facts")
    limitations: list[LimitationItem] = []
    if not isinstance(facts, Mapping) or not {"dei", "us-gaap"} <= set(facts):
        return FilingEvidence(
            symbol=symbol,
            cik=str(payload.get("cik") or "") or None,
            available=False,
            limitations=[
                LimitationItem(code="truncated_filing", subject="companyfacts")
            ],
        )
    taxonomy, tag, unit = COVER_TAG
    cover_units = (facts[taxonomy].get(tag) or {}).get("units") or {}
    cover: list[FilingFact] = []
    if unit in cover_units:
        rows = [r for r in cover_units[unit] if _filed_by(r, as_of)]
        cover = _cover_facts(rows, tag, unit)
        if not cover:
            limitations.append(LimitationItem(code="period_not_matched", subject=tag))
    elif cover_units:
        limitations.append(LimitationItem(code="unit_mismatch", subject=tag))
    else:
        limitations.append(LimitationItem(code="unsupported_tag", subject=tag))
    annual: dict[str, list[FilingFact]] = {}
    latest_fy = None
    for concept, (tax, want_unit) in ANNUAL_TAGS.items():
        units = (facts[tax].get(concept) or {}).get("units") or {}
        if want_unit not in units:
            code: Limitation = "unit_mismatch" if units else "unsupported_tag"
            limitations.append(LimitationItem(code=code, subject=concept))
            continue
        found, ambiguous = _split_ambiguous(
            _dedupe(concept, want_unit, _annual_rows(concept, units[want_unit], as_of))
        )
        annual[concept] = found
        limitations.extend(
            LimitationItem(code="period_ambiguous", subject=f"{concept}@{end}")
            for end in ambiguous
        )
        for fact in found:
            if fact.prior_values:
                limitations.append(
                    LimitationItem(code="restated", subject=f"{concept}@{fact.end}")
                )
            if fact.fy is not None:
                latest_fy = max(latest_fy or fact.fy, fact.fy)
    return FilingEvidence(
        symbol=symbol,
        cik=str(payload.get("cik") or "") or None,
        available=True,
        cover=cover,
        annual=annual,
        latest_fy=latest_fy,
        limitations=limitations,
    )


def _fy_end(year: int, anchor: date) -> date:
    day = min(anchor.day, calendar.monthrange(year, anchor.month)[1])
    return date(year, anchor.month, day)


def estimate_fiscal_years(
    dates: Iterable[str], filing: FilingEvidence
) -> list[int] | None:
    """Fiscal-year labels of vendor estimate dates, in the filing's convention.

    Rule (plan section 2, row 8): the fiscal-year end is the latest annual
    period end reported with the latest ``fy`` (the latest 10-K's own year). An
    estimate date belongs to the first fiscal-year end on or after it (7 days
    slack for 52/53-week years). Its label is that end's calendar year plus the
    filing's offset (``latest_fy`` minus the anchor end's year), so a fiscal
    year ending in January carries the prior calendar year's label when the
    filer labels it so (FY2024 ending 2025-02-01). ``None`` without an anchor.
    """
    if filing.latest_fy is None:
        return None
    ends = [
        f.end
        for facts in filing.annual.values()
        for f in facts
        if f.fy == filing.latest_fy
    ]
    if not ends:
        return None
    try:
        anchor = date.fromisoformat(max(ends)[:10])
        offset = filing.latest_fy - anchor.year
        years: set[int] = set()
        for raw in dates:
            try:
                when = date.fromisoformat(str(raw)[:10])
            except ValueError:
                continue
            candidates = (
                _fy_end(y, anchor) for y in range(when.year - 1, when.year + 2)
            )
            end = min(e for e in candidates if when <= e + _FY_SLACK)
            years.add(end.year + offset)
    except (ValueError, OverflowError):
        return None  # extreme or malformed dates: the check reads unknown
    return sorted(years)


# ------------------------------------------------------------- reconciliation


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= MATCH_TOLERANCE * max(abs(a), abs(b), 1.0)


def _by_end(filing: FilingEvidence, concept: str) -> dict[str, FilingFact]:
    return {f.end: f for f in filing.annual.get(concept, [])}


def _missing(
    check: str, filing: FilingEvidence, concepts: Iterable[str]
) -> CheckResult | None:
    """Unknown when the filing is unavailable or a needed tag is absent."""
    if not filing.available:
        code: Limitation = next(
            (lim.code for lim in filing.limitations), "source_unavailable"
        )
        return CheckResult(
            check=check,
            status="unknown",
            limitations=[LimitationItem(code=code, subject=check)],
        )
    absent = [c for c in concepts if c not in filing.annual]
    if absent:
        lims = [lim for lim in filing.limitations if lim.subject in absent]
        return CheckResult(check=check, status="unknown", limitations=lims)
    return None


def _per_period(
    check: str,
    filing: FilingEvidence,
    concept: str,
    vendor: VendorSnapshot,
    field: str,
) -> CheckResult:
    """Compare one vendor field with one concept at matching period ends."""
    early = _missing(check, filing, [concept])
    if early:
        return early
    facts = _by_end(filing, concept)
    ambiguous = {
        lim.subject for lim in filing.limitations if lim.code == "period_ambiguous"
    }
    result = CheckResult(check=check, status="match")
    lims: list[LimitationItem] = []
    matched = 0
    any_diff = False
    for period in vendor.annual:
        fact = facts.get(period.period_ending)
        value = getattr(period, field)
        if fact is None:
            code: Limitation = (
                "period_ambiguous"
                if f"{concept}@{period.period_ending}" in ambiguous
                else "period_not_matched"
            )
            lims.append(LimitationItem(code=code, subject=period.period_ending))
            continue
        if value is None:
            lims.append(
                LimitationItem(
                    code="vendor_value_missing", subject=period.period_ending
                )
            )
            continue
        matched += 1
        result.periods.append(period.period_ending)
        result.filing_values.append(fact.value)
        result.vendor_values.append(value)
        result.filing_refs.append(fact.accn)
        if fact.prior_values:
            lims.append(LimitationItem(code="restated", subject=period.period_ending))
        any_diff = any_diff or not _close(fact.value, value)
    result.limitations = lims
    if matched == 0:
        result.status = "unknown"
    elif any_diff:
        result.status = "discrepancy"
    return result


def _cover_shares(filing: FilingEvidence, vendor: VendorSnapshot) -> CheckResult:
    check = "cover_shares"
    if not filing.available:
        return _missing(check, filing, []) or CheckResult(check=check, status="unknown")
    if not filing.cover:
        lims = [lim for lim in filing.limitations if lim.subject == COVER_TAG[1]]
        return CheckResult(check=check, status="unknown", limitations=lims)
    if len(filing.cover) > 1:
        lim = LimitationItem(code="share_class_ambiguous", subject=filing.cover[0].end)
        return CheckResult(check=check, status="unknown", limitations=[lim])
    fact = filing.cover[0]
    if vendor.shares_outstanding is None:
        lim = LimitationItem(code="vendor_value_missing", subject="shares_outstanding")
        return CheckResult(check=check, status="unknown", limitations=[lim])
    status: Status = (
        "match" if _close(fact.value, vendor.shares_outstanding) else "discrepancy"
    )
    return CheckResult(
        check=check,
        status=status,
        periods=[fact.end],
        filing_values=[fact.value],
        vendor_values=[vendor.shares_outstanding],
        filing_refs=[fact.accn],
    )


def _float_vs_shares(filing: FilingEvidence, vendor: VendorSnapshot) -> CheckResult:
    check = "float_vs_shares"
    if vendor.float_shares is None or vendor.shares_outstanding is None:
        lim = LimitationItem(code="vendor_value_missing", subject="float_shares")
        return CheckResult(check=check, status="unknown", limitations=[lim])
    cover = (
        filing.cover[0].value if filing.available and len(filing.cover) == 1 else None
    )
    over = vendor.float_shares > vendor.shares_outstanding or (
        cover is not None and vendor.float_shares > cover
    )
    return CheckResult(
        check=check,
        status="discrepancy" if over else "match",
        filing_values=[cover],
        vendor_values=[vendor.float_shares, vendor.shares_outstanding],
    )


def _preferred_equity(filing: FilingEvidence, vendor: VendorSnapshot) -> CheckResult:
    check = "preferred_equity"
    temp_tag = "TemporaryEquityCarryingAmountAttributableToParent"
    if filing.available and temp_tag not in filing.annual:
        return CheckResult(check=check, status="not_applicable")
    result = _per_period(
        check, filing, "StockholdersEquity", vendor, "total_common_equity"
    )
    if result.status == "discrepancy":
        temp = _by_end(filing, temp_tag)
        for end, f_val, v_val in zip(
            result.periods, result.filing_values, result.vendor_values
        ):
            extra = temp.get(end)
            if (
                extra
                and f_val is not None
                and v_val is not None
                and _close(f_val + extra.value, v_val)
            ):
                result.filing_refs.append(f"preferred_in_common@{end}")
    return result


def _fair_value_gains(filing: FilingEvidence, vendor: VendorSnapshot) -> CheckResult:
    check = "fair_value_gains"
    if filing.available and "FairValueAdjustmentOfWarrants" not in filing.annual:
        return CheckResult(check=check, status="not_applicable")
    return _per_period(check, filing, "OperatingIncomeLoss", vendor, "operating_income")


def _repeats(values: list[float]) -> bool:
    run = 1
    for prev, cur in zip(values, values[1:]):
        run = run + 1 if cur == prev else 1
        if run >= REPEAT_RUN:
            return True
    return False


def _diluted_shares(filing: FilingEvidence, vendor: VendorSnapshot) -> CheckResult:
    check = "diluted_shares"
    concept = "WeightedAverageNumberOfDilutedSharesOutstanding"
    field = "weighted_average_diluted_shares_outstanding"
    ordered = sorted(vendor.annual, key=lambda p: p.period_ending)
    vendor_vals = [getattr(p, field) for p in ordered if getattr(p, field) is not None]
    if not _repeats(vendor_vals):
        return _per_period(check, filing, concept, vendor, field)
    lim = LimitationItem(code="repeated_shares", subject="vendor")
    early = _missing(check, filing, [concept])
    if early:
        return CheckResult(
            check=check, status="diagnostic", limitations=[lim, *early.limitations]
        )
    result = _per_period(check, filing, concept, vendor, field)
    result.limitations.append(lim)
    filing_vals = [v for v in result.filing_values if v is not None]
    if result.status == "match" and _repeats(filing_vals):
        result.status = "diagnostic"  # the filing repeats too: legitimate
    return result


def _estimate_coverage(filing: FilingEvidence, vendor: VendorSnapshot) -> CheckResult:
    check = "estimate_coverage"
    years = estimate_fiscal_years(vendor.estimate_dates, filing)
    if not filing.available or filing.latest_fy is None or years is None:
        code: Limitation = (
            "source_unavailable" if not filing.available else "unsupported_tag"
        )
        return CheckResult(
            check=check,
            status="unknown",
            limitations=[LimitationItem(code=code, subject=check)],
        )
    target = filing.latest_fy + 1
    if target in years:
        return CheckResult(check=check, status="match", periods=[f"FY{target}"])
    lim = LimitationItem(code="estimate_period_missing", subject=f"FY{target}")
    return CheckResult(
        check=check, status="diagnostic", periods=[f"FY{target}"], limitations=[lim]
    )


def reconcile(
    symbol: str, as_of: str, filing: FilingEvidence, vendor: VendorSnapshot
) -> ReconciliationReport:
    """Run the eight matched-basis checks in a fixed order."""
    checks = [
        _cover_shares(filing, vendor),
        _float_vs_shares(filing, vendor),
        _preferred_equity(filing, vendor),
        _per_period("cogs_basis", filing, "CostOfRevenue", vendor, "cost_of_revenue"),
        _per_period(
            "cash",
            filing,
            "CashAndCashEquivalentsAtCarryingValue",
            vendor,
            "cash_and_cash_equivalents",
        ),
        _fair_value_gains(filing, vendor),
        _diluted_shares(filing, vendor),
        _estimate_coverage(filing, vendor),
    ]
    return ReconciliationReport(
        symbol=symbol,
        as_of=as_of,
        filing_available=filing.available,
        checks=checks,
        vendor=vendor,
    )


# ------------------------------------------------------------------ phases


def _latest_date(value: Any) -> str | None:
    """Latest ISO date in any returned frame of a phase (nested dicts too)."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            if isinstance(node.get("rows"), list) and "columns" in node:
                for row in node["rows"]:
                    for col in _DATE_COLUMNS:
                        cell = row.get(col) if isinstance(row, Mapping) else None
                        if isinstance(cell, str) and len(cell) >= 10:
                            found.append(cell[:10])
            for child in node.values():
                walk(child)

    walk(value)
    return max(found) if found else None


def phase_evidence(analysis: Mapping[str, Any]) -> PhaseEvidenceResponse:
    """Keep each phase's gate, verdict and source timestamp."""
    phases = analysis.get("phases") or {}
    rows = []
    for key in PHASES:
        data = phases.get(key)
        if data is None:
            rows.append(
                PhaseEvidence(phase=key, ran=False, source_as_of_status="not_run")
            )
            continue
        as_of = _latest_date(data)
        field = _VERDICT_FIELD.get(key)
        rows.append(
            PhaseEvidence(
                phase=key,
                ran=True,
                gate_passed=data.get("gate_passed"),
                gate_notes=data.get("gate_notes"),
                verdict=data.get(field) if field else None,
                source_as_of=as_of,
                source_as_of_status="known" if as_of else "as_of_unknown",
            )
        )
    diagnostics = analysis.get("diagnostics") or {}
    return PhaseEvidenceResponse(
        phases=rows,
        stopped_at=diagnostics.get("stopped_at"),
        provenance=dict(analysis.get("provenance") or {}),
    )


# -------------------------------------------------------------------- memo


def memo(reconciliation: ReconciliationReport, phases: PhaseEvidenceResponse) -> Memo:
    """Scorecard + differences; abstains when the filing source is missing."""
    scorecard = [
        ScoreRow(
            item=c.check,
            kind="vendor_check",
            score=_SCORE[c.status],  # type: ignore[arg-type]
            codes=sorted({lim.code for lim in c.limitations}),
        )
        for c in reconciliation.checks
    ]
    by_phase = {p.phase: p for p in phases.phases}
    for key in PHASES:
        p = by_phase.get(key)
        known = p is not None and p.ran and p.gate_passed is not None
        score = ("PASS" if p.gate_passed else "FAIL") if known and p else "UNKNOWN"
        scorecard.append(
            ScoreRow(item=key, kind="phase_gate", score=score)  # type: ignore[arg-type]
        )
    if not reconciliation.filing_available:
        codes = [lim.code for c in reconciliation.checks for lim in c.limitations]
        reason = (
            "truncated_filing" if "truncated_filing" in codes else "source_unavailable"
        )
        return Memo(
            symbol=reconciliation.symbol,
            scorecard=scorecard,
            differences=[],
            abstained=True,
            abstain_reason=reason,  # type: ignore[arg-type]
        )
    differences = []
    for check in reconciliation.checks:
        if check.status not in ("discrepancy", "diagnostic"):
            continue
        for key in CHECK_PHASES[check.check]:
            p = by_phase.get(key)
            ran = bool(p and p.ran)
            differences.append(
                DifferenceRow(
                    check=check.check,
                    status=check.status,
                    phase=key,
                    phase_status="ran" if ran else "abstained",
                    gate_passed=p.gate_passed if ran and p else None,
                    verdict=p.verdict if ran and p else None,
                )
            )
    return Memo(
        symbol=reconciliation.symbol,
        scorecard=scorecard,
        differences=differences,
        abstained=False,
    )


# ------------------------------------------------------------------- seams


async def read_capped(chunks: AsyncIterator[bytes], cap: int) -> bytes:
    """Concatenate a byte stream; raise once it exceeds ``cap`` bytes."""
    body = bytearray()
    async for chunk in chunks:
        body.extend(chunk)
        if len(body) > cap:
            raise ValueError("response_too_large")
    return bytes(body)


def _company_facts(symbol: str) -> dict[str, Any] | None:  # pragma: no cover - live
    """Public SEC company facts for ``symbol`` (live seam; None when absent).

    Fixed host, CIK from the SEC ticker map, 60 s total timeout and a 50 MB cap
    on the decompressed body; any failure reads as ``source_unavailable``.
    """
    # pylint: disable=import-outside-toplevel
    import asyncio

    import aiohttp
    from openbb_sec.utils.definitions import HEADERS
    from openbb_sec.utils.helpers import symbol_map

    async def _fetch() -> dict[str, Any] | None:
        cik = await symbol_map(symbol)
        if not cik:
            return None
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{str(cik).zfill(10)}.json"
        timeout = aiohttp.ClientTimeout(total=SEC_TIMEOUT_SECONDS)
        async with (
            aiohttp.ClientSession(timeout=timeout, headers=HEADERS) as session,
            session.get(url, allow_redirects=False) as resp,
        ):
            if resp.status != 200:
                return None
            if (resp.content_length or 0) > SEC_MAX_BYTES:
                raise ValueError("response_too_large")
            body = await read_capped(resp.content.iter_chunked(1 << 16), SEC_MAX_BYTES)
        data = json.loads(body)
        return data if isinstance(data, dict) else None

    return asyncio.run(_fetch())


def _vendor_snapshot(
    symbol: str, as_of: str
) -> VendorSnapshot:  # pragma: no cover - live
    """fmp_cached values (live seam); annual periods ending on or before as_of."""
    # pylint: disable=import-outside-toplevel
    from openbb import obb

    app: Any = obb  # the generated extension tree is untyped

    def rows(result: Any) -> list[dict[str, Any]]:
        return [r.model_dump() for r in (result.results or [])]

    stats = rows(app.equity.ownership.share_statistics(symbol, provider="fmp_cached"))
    balance = rows(
        app.equity.fundamental.balance(
            symbol, period="annual", limit=5, provider="fmp_cached"
        )
    )
    income = rows(
        app.equity.fundamental.income(
            symbol, period="annual", limit=5, provider="fmp_cached"
        )
    )
    # limit >= 10: newest-first sorting must not drop the current FY (W2 trap 8).
    estimates = rows(
        app.equity.estimates.historical(
            symbol, period="annual", limit=10, provider="fmp_cached"
        )
    )
    by_end: dict[str, dict[str, Any]] = {}
    for source, fields in ((balance, BALANCE_FIELDS), (income, INCOME_FIELDS)):
        for row in source:
            end = str(row.get("period_ending"))[:10]
            if end <= as_of:
                slot = by_end.setdefault(end, {})
                slot.update(
                    {
                        dst: row[src]
                        for src, dst in fields.items()
                        if row.get(src) is not None
                    }
                )
    stat = stats[0] if stats else {}
    return VendorSnapshot(
        shares_outstanding=stat.get("outstanding_shares"),
        shares_date=str(stat.get("date"))[:10] if stat.get("date") else None,
        float_shares=stat.get("float_shares"),
        annual=[
            VendorPeriod(period_ending=end, **vals)
            for end, vals in sorted(by_end.items())
        ],
        estimate_dates=sorted(
            {str(e["date"])[:10] for e in estimates if e.get("date")}
        ),
    )


def _vendor_unavailable(
    symbol: str, as_of: str, filing: FilingEvidence
) -> ReconciliationReport:
    """Every check unknown: the vendor snapshot could not be read."""
    lim = LimitationItem(code="vendor_value_missing", subject="vendor_snapshot")
    return ReconciliationReport(
        symbol=symbol,
        as_of=as_of,
        filing_available=filing.available,
        checks=[
            CheckResult(check=c, status="unknown", limitations=[lim]) for c in CHECKS
        ],
        vendor=VendorSnapshot(),
    )


# ------------------------------------------------------------------ router


def build_router() -> APIRouter:
    """Routes for the four filing-reconciliation tools."""
    router = APIRouter(prefix="/api/v1/story/analytics/filing", tags=["story"])
    authenticated = [Depends(AuthService().auth_hook)]

    @router.post(
        "/evidence",
        operation_id="story_filing_evidence",
        dependencies=authenticated,
        openapi_extra={"mcp_config": {"name": "story_filing_evidence"}},
    )
    def story_filing_evidence(request: FilingEvidenceRequest) -> FilingEvidence:
        """Public SEC filing facts for the eight W2 checks, with provenance."""
        symbol = request.symbol.upper()
        try:
            payload = _company_facts(symbol)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning(
                "SEC company facts unavailable for %s: %s", symbol, type(exc).__name__
            )
            payload = None
        evidence = filing_evidence(symbol, payload, request.as_of)
        if not evidence.available:
            logger.warning(
                "filing evidence for %s is unavailable: %s",
                symbol,
                evidence.limitations[0].code,
            )
        return evidence

    @router.post(
        "/reconciliation",
        operation_id="story_vendor_reconciliation",
        dependencies=authenticated,
        openapi_extra={"mcp_config": {"name": "story_vendor_reconciliation"}},
    )
    def story_vendor_reconciliation(
        request: ReconciliationRequest,
    ) -> ReconciliationReport:
        """Matched-basis vendor-versus-filing report (runs before synthesis)."""
        symbol = request.symbol.upper()
        if request.filing.symbol.upper() != symbol:
            raise HTTPException(status_code=422, detail="symbol_mismatch")
        try:
            vendor = _vendor_snapshot(symbol, request.as_of)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning(
                "vendor snapshot unavailable for %s: %s", symbol, type(exc).__name__
            )
            return _vendor_unavailable(symbol, request.as_of, request.filing)
        return reconcile(symbol, request.as_of, request.filing, vendor)

    @router.post(
        "/phases",
        operation_id="story_phase_evidence",
        dependencies=authenticated,
        openapi_extra={"mcp_config": {"name": "story_phase_evidence"}},
    )
    def story_phase_evidence(request: PhaseEvidenceRequest) -> PhaseEvidenceResponse:
        """Gate, verdict and source timestamp of each pipeline phase."""
        return phase_evidence(request.analysis)

    @router.post(
        "/memo",
        operation_id="story_reconcile_memo",
        dependencies=authenticated,
        openapi_extra={"mcp_config": {"name": "story_reconcile_memo"}},
    )
    def story_reconcile_memo(request: MemoRequest) -> Memo:
        """Scorecard and differences vs. pipeline, with abstention."""
        return memo(request.reconciliation, request.phases)

    return router
