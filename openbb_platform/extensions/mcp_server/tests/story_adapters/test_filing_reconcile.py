"""Filing-evidence reconciliation (#1350). Expected values are hand-derived
from the synthetic fixture (plan.md section 7), never from the code under test."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openbb_mcp_server.story_adapters import filing_reconcile as fr

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "filing_reconcile_synthetic.json").read_text()
)
AS_OF = "2026-11-27"
PHASES = {
    "phases": {
        "p1": {
            "gate_passed": True,
            "gate_notes": "ok",
            "quote_df": {
                "columns": ["date"],
                "row_count": 1,
                "rows": [{"date": "2026-11-27"}],
            },
        },
        "p2": {
            "gate_passed": True,
            "gate_notes": "ok",
            "income_df": {
                "columns": ["period_ending"],
                "row_count": 2,
                "rows": [
                    {"period_ending": "2024-12-31"},
                    {"period_ending": "2025-12-31"},
                ],
            },
        },
        "p3": {"gate_passed": True, "gate_notes": "ok", "bullish_count": 6},
        "p4": {
            "gate_passed": False,
            "gate_notes": "overvalued",
            "valuation_verdict": "Overvalued",
        },
    },
    "diagnostics": {
        "gates": [],
        "stopped_at": "p4",
        "phases_not_run": ["p5", "p6", "p7"],
    },
    "provenance": {"engine": "Analysis/stock_analysis.run_full_analysis"},
}


@pytest.fixture(name="calls")
def _calls():
    return {"_company_facts": 0, "_vendor_snapshot": 0}


def _client(monkeypatch, calls, facts=None, vendor=None) -> TestClient:
    facts = FIXTURE["companyfacts"] if facts is None else facts
    vendor = FIXTURE["vendor"] if vendor is None else vendor

    def company_facts(symbol):
        calls["_company_facts"] += 1
        return copy.deepcopy(facts)

    def vendor_snapshot(symbol, as_of):
        calls["_vendor_snapshot"] += 1
        return fr.VendorSnapshot(**copy.deepcopy(vendor))

    monkeypatch.setattr(fr, "_company_facts", company_facts)
    monkeypatch.setattr(fr, "_vendor_snapshot", vendor_snapshot)
    app = FastAPI()
    app.include_router(fr.build_router())
    return TestClient(app)


def _run(client) -> tuple[dict, dict, dict]:
    base = "/api/v1/story/analytics/filing"
    filing = client.post(
        f"{base}/evidence", json={"symbol": "syn", "as_of": AS_OF}
    ).json()
    report = client.post(
        f"{base}/reconciliation",
        json={"symbol": "SYN", "as_of": AS_OF, "filing": filing},
    ).json()
    phases = client.post(f"{base}/phases", json={"analysis": PHASES}).json()
    memo = client.post(
        f"{base}/memo", json={"reconciliation": report, "phases": phases}
    ).json()
    return filing, report, memo


def _status(report) -> dict[str, str]:
    return {c["check"]: c["status"] for c in report["checks"]}


def _codes(report, check) -> set[str]:
    return {
        lim["code"]
        for c in report["checks"]
        if c["check"] == check
        for lim in c["limitations"]
    }


def test_complete_filing_all_eight_checks(monkeypatch, calls):
    filing, report, _ = _run(_client(monkeypatch, calls))
    assert filing["available"] and filing["latest_fy"] == 2025
    assert _status(report) == {
        "cover_shares": "discrepancy",  # 35M vs 100M cover shares
        "float_vs_shares": "discrepancy",  # float 40M > 35M vendor shares
        "preferred_equity": "discrepancy",  # 650M = 600M SE + 50M temporary equity
        "cogs_basis": "discrepancy",  # 2024 300M=300M, 2025 380M vs 400M (5%)
        "cash": "match",  # 92M vs restated 92M (10-K/A)
        "fair_value_gains": "discrepancy",  # 140M = 120M op. income + 20M warrants
        "diluted_shares": "discrepancy",  # vendor 99M x3, filing 95/97/99M
        "estimate_coverage": "diagnostic",  # FY2026 missing from [2024, 2025]
    }
    assert [c["check"] for c in report["checks"]] == list(fr.CHECKS)
    cash = next(c for c in report["checks"] if c["check"] == "cash")
    assert cash["filing_values"] == [80000000, 92000000]
    assert "restated" in _codes(report, "cash")
    pref = next(c for c in report["checks"] if c["check"] == "preferred_equity")
    assert "preferred_in_common@2025-12-31" in pref["filing_refs"]
    assert _codes(report, "diluted_shares") >= {"repeated_shares"}
    # 2023 exists only for diluted shares: other per-period checks say so.
    assert "period_not_matched" in _codes(report, "cogs_basis")
    # Q4 (three-month) rows inside the 10-K never stand in for the annual value.
    cogs = next(c for c in report["checks"] if c["check"] == "cogs_basis")
    assert cogs["filing_values"] == [300000000, 400000000]
    fair = next(c for c in report["checks"] if c["check"] == "fair_value_gains")
    assert fair["filing_values"] == [100000000, 120000000]
    assert [f["value"] for f in filing["annual"]["CostOfRevenue"]] == [3e8, 4e8]
    assert report["pipeline_inputs_seen"] is False
    # Vendor values are echoed unchanged.
    assert report["vendor"]["shares_outstanding"] == 35000000
    assert report["vendor"]["annual"][2]["cost_of_revenue"] == 380000000
    assert calls == {"_company_facts": 1, "_vendor_snapshot": 1}


def test_reconciliation_rejects_pipeline_output(monkeypatch, calls):
    client = _client(monkeypatch, calls)
    filing = fr.filing_evidence("SYN", FIXTURE["companyfacts"]).model_dump()
    resp = client.post(
        "/api/v1/story/analytics/filing/reconciliation",
        json={"symbol": "SYN", "as_of": AS_OF, "filing": filing, "analysis": PHASES},
    )
    assert resp.status_code == 422
    assert calls["_vendor_snapshot"] == 0


def test_truncated_filing_is_unknown_and_memo_abstains(monkeypatch, calls, caplog):
    facts = copy.deepcopy(FIXTURE["companyfacts"])
    del facts["facts"]["dei"]
    with caplog.at_level(logging.WARNING, logger=fr.__name__):
        filing, report, memo = _run(_client(monkeypatch, calls, facts=facts))
    assert not filing["available"]
    assert any("truncated_filing" in r.getMessage() for r in caplog.records)
    status = _status(report)
    assert status.pop("float_vs_shares") == "discrepancy"  # vendor-only check
    # Vendor repeats 99M x3 with no filing to verify: diagnostic, not proof.
    assert status.pop("diluted_shares") == "diagnostic"
    assert _codes(report, "diluted_shares") == {"repeated_shares", "truncated_filing"}
    assert set(status.values()) == {"unknown"}
    assert _codes(report, "cash") == {"truncated_filing"}
    assert memo["abstained"] and memo["abstain_reason"] == "truncated_filing"
    assert memo["differences"] == []


def test_unsupported_tag_never_falls_back(monkeypatch, calls):
    facts = copy.deepcopy(FIXTURE["companyfacts"])
    gaap = facts["facts"]["us-gaap"]
    gaap["CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"] = gaap.pop(
        "CashAndCashEquivalentsAtCarryingValue"
    )
    _, report, _ = _run(_client(monkeypatch, calls, facts=facts))
    assert _status(report)["cash"] == "unknown"
    assert _codes(report, "cash") == {"unsupported_tag"}
    assert report["vendor"]["annual"][2]["cash_and_cash_equivalents"] == 92000000


def test_repeated_legitimate_shares_is_diagnostic(monkeypatch, calls):
    facts = copy.deepcopy(FIXTURE["companyfacts"])
    rows = facts["facts"]["us-gaap"]["WeightedAverageNumberOfDilutedSharesOutstanding"]
    for row in rows["units"]["shares"]:
        row["val"] = 99000000
    _, report, _ = _run(_client(monkeypatch, calls, facts=facts))
    assert _status(report)["diluted_shares"] == "diagnostic"
    assert "repeated_shares" in _codes(report, "diluted_shares")


def test_two_share_classes_are_not_summed(monkeypatch, calls):
    facts = copy.deepcopy(FIXTURE["companyfacts"])
    cover = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"][
        "shares"
    ]
    cover.append({**cover[0], "val": 65000000})
    _, report, _ = _run(_client(monkeypatch, calls, facts=facts))
    assert _status(report)["cover_shares"] == "unknown"
    assert _codes(report, "cover_shares") == {"share_class_ambiguous"}


def test_estimate_current_fy_present_matches(monkeypatch, calls):
    vendor = {
        **FIXTURE["vendor"],
        "estimate_dates": ["2025-12-31", "2026-12-31", "2027-12-31"],
    }
    _, report, _ = _run(_client(monkeypatch, calls, vendor=vendor))
    assert _status(report)["estimate_coverage"] == "match"


def test_phase_evidence_keeps_gates_verdicts_and_timestamps():
    out = fr.phase_evidence(PHASES).model_dump()
    by = {p["phase"]: p for p in out["phases"]}
    assert by["p1"]["source_as_of"] == "2026-11-27"
    assert by["p2"]["source_as_of"] == "2025-12-31"  # latest, not first, row
    assert by["p3"]["source_as_of_status"] == "as_of_unknown"
    assert by["p3"]["verdict"] == 6
    assert by["p4"]["gate_passed"] is False and by["p4"]["verdict"] == "Overvalued"
    assert [by[k]["ran"] for k in ("p5", "p6", "p7")] == [False] * 3
    assert out["stopped_at"] == "p4"
    assert out["provenance"]["engine"] == "Analysis/stock_analysis.run_full_analysis"


def test_memo_scorecard_and_differences(monkeypatch, calls):
    _, _, memo = _run(_client(monkeypatch, calls))
    scores = {r["item"]: r["score"] for r in memo["scorecard"]}
    assert len(memo["scorecard"]) == 15
    assert scores["cash"] == "PASS" and scores["estimate_coverage"] == "CAUTION"
    assert scores["cover_shares"] == "FAIL"
    assert [scores[f"p{i}"] for i in range(1, 8)] == [
        "PASS",
        "PASS",
        "PASS",
        "FAIL",
    ] + ["UNKNOWN"] * 3
    rows = {(d["check"], d["phase"]): d for d in memo["differences"]}
    # 6 discrepancies + 1 diagnostic mapped to their phases: 2+2+1+1+1+1+2.
    assert len(rows) == 10
    assert rows[("estimate_coverage", "p7")]["phase_status"] == "abstained"
    assert rows[("cover_shares", "p4")]["verdict"] == "Overvalued"
    assert not memo["abstained"]
    text = json.dumps(memo).lower()
    for banned in ("stop", "target", "ticket", "entry", "buy", "trim"):
        assert banned not in text


def test_fiscal_period_mismatch_is_unknown_not_compared(monkeypatch, calls):
    """Vendor fiscal year ends in June; the filing in December: no comparison."""
    vendor = copy.deepcopy(FIXTURE["vendor"])
    for period in vendor["annual"]:
        period["period_ending"] = period["period_ending"][:4] + "-06-30"
    _, report, _ = _run(_client(monkeypatch, calls, vendor=vendor))
    assert _status(report)["cash"] == "unknown"
    assert _codes(report, "cash") == {"period_not_matched"}


BASE = "/api/v1/story/analytics/filing"


def _gaap(facts, concept):
    return facts["facts"]["us-gaap"][concept]["units"]


def test_distinct_annual_values_at_one_end_are_ambiguous_not_chosen(monkeypatch, calls):
    """F1: two annual spans ending 2025-12-31 with different values: unknown."""
    facts = copy.deepcopy(FIXTURE["companyfacts"])
    rows = _gaap(facts, "CostOfRevenue")["USD"]
    rows.append({**rows[1], "start": "2024-12-29", "val": 410000000})  # 367 days
    filing, report, _ = _run(_client(monkeypatch, calls, facts=facts))
    assert {"code": "period_ambiguous", "subject": "CostOfRevenue@2025-12-31"} in (
        filing["limitations"]
    )
    cogs = next(c for c in report["checks"] if c["check"] == "cogs_basis")
    # 2025 is not compared; 2024 still matches 300M = 300M.
    assert cogs["periods"] == ["2024-12-31"]
    assert cogs["status"] == "match"
    assert "period_ambiguous" in _codes(report, "cogs_basis")


def test_vendor_seam_reads_fields_the_provider_models_declare():
    """F2: every field ``_vendor_snapshot`` reads exists on the real models."""
    from openbb_fmp_cached import fmp_cached_provider

    reads = {
        "AnalystEstimates": set(fr.ESTIMATE_FIELDS),
        "ShareStatistics": set(fr.STATS_FIELDS),
        "BalanceSheet": {"period_ending", *fr.BALANCE_FIELDS},
        "IncomeStatement": {"period_ending", *fr.INCOME_FIELDS},
    }
    for name, fields in reads.items():
        model = fmp_cached_provider.fetcher_dict[name].data_type
        declared = set(model.model_fields)
        assert fields <= declared, (name, fields - declared)
    targets = set(fr.BALANCE_FIELDS.values()) | set(fr.INCOME_FIELDS.values())
    assert targets == set(fr.VendorPeriod.model_fields) - {"period_ending"}


def _anchored(end: str, fy: int) -> fr.FilingEvidence:
    fact = fr.FilingFact(
        concept="StockholdersEquity",
        unit="USD",
        end=end,
        value=1.0,
        fy=fy,
        form="10-K",
        filed=end,
        accn="a",
    )
    return fr.FilingEvidence(
        symbol="SYN",
        available=True,
        annual={"StockholdersEquity": [fact]},
        latest_fy=fy,
    )


@pytest.mark.parametrize(
    ("end", "fy", "dates", "years"),
    [
        # December year end; FMP dates are period ends.
        ("2025-12-31", 2025, ["2025-12-31", "2026-12-31"], [2025, 2026]),
        # January year end labelled with the prior calendar year (FY2024
        # ends 2025-02-01); a 52/53-week end a few days later stays in FY.
        ("2025-02-01", 2024, ["2026-01-31", "2027-02-04"], [2025, 2026]),
        # January year end labelled with its own calendar year.
        ("2025-01-31", 2025, ["2026-01-31"], [2026]),
        # September 52/53-week year: 2024-09-28 belongs to FY2024.
        ("2025-09-27", 2025, ["2024-09-28", "2026-09-26"], [2024, 2026]),
    ],
)
def test_estimate_fiscal_year_from_date_follows_the_filing(end, fy, dates, years):
    """F2: the vendor ``date`` maps to the filing's fiscal-year label."""
    assert fr.estimate_fiscal_years(dates, _anchored(end, fy)) == years


def test_january_year_end_estimate_coverage():
    """F2 end to end: FY2025 (ends 2026-01-31) covers latest_fy 2024 + 1."""
    filing = _anchored("2025-02-01", 2024)
    vendor = fr.VendorSnapshot(estimate_dates=["2026-01-31"])
    report = fr.reconcile("SYN", AS_OF, filing, vendor)
    coverage = next(c for c in report.checks if c.check == "estimate_coverage")
    assert coverage.status == "match" and coverage.periods == ["FY2025"]


def test_repeated_cover_fact_in_amendment_is_one_class(monkeypatch, calls):
    """F3: a 10-K/A repeating the cover date and value is not a second class."""
    facts = copy.deepcopy(FIXTURE["companyfacts"])
    cover = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"][
        "shares"
    ]
    cover.append(
        {
            **cover[0],
            "accn": "0000000001-26-000040",
            "form": "10-K/A",
            "filed": "2026-11-02",
        }
    )
    filing, report, _ = _run(_client(monkeypatch, calls, facts=facts))
    assert [f["accn"] for f in filing["cover"]] == ["0000000001-26-000040"]
    assert _status(report)["cover_shares"] == "discrepancy"  # 35M vs 100M


def test_reconciliation_symbol_must_match_the_filing(monkeypatch, calls):
    """F4: a filing for another symbol, or a malformed symbol, is a 422."""
    client = _client(monkeypatch, calls)
    filing = fr.filing_evidence("SYN", FIXTURE["companyfacts"]).model_dump()
    other = client.post(
        f"{BASE}/reconciliation",
        json={"symbol": "OTHER", "as_of": AS_OF, "filing": filing},
    )
    assert other.status_code == 422 and other.json()["detail"] == "symbol_mismatch"
    # Same malformed symbol on both sides: only the pattern can reject it.
    bad = client.post(
        f"{BASE}/reconciliation",
        json={
            "symbol": "SYN;DROP",
            "as_of": AS_OF,
            "filing": {**filing, "symbol": "SYN;DROP"},
        },
    )
    assert bad.status_code == 422
    assert bad.json()["detail"] != "symbol_mismatch"
    assert calls["_vendor_snapshot"] == 0


@pytest.mark.parametrize("as_of", ["2026-13-45", "20261127", "yesterday"])
def test_as_of_must_be_an_iso_date(monkeypatch, calls, as_of):
    """F5: as_of is validated before any source is read."""
    client = _client(monkeypatch, calls)
    resp = client.post(f"{BASE}/evidence", json={"symbol": "SYN", "as_of": as_of})
    assert resp.status_code == 422
    assert calls["_company_facts"] == 0


def test_facts_filed_after_as_of_are_ignored(monkeypatch, calls):
    """F5: the 10-K/A (filed 2026-04-01) and the 10-Q cover are after as_of."""
    client = _client(monkeypatch, calls)
    as_of = "2026-03-31"
    filing = client.post(
        f"{BASE}/evidence", json={"symbol": "SYN", "as_of": as_of}
    ).json()
    report = client.post(
        f"{BASE}/reconciliation",
        json={"symbol": "SYN", "as_of": as_of, "filing": filing},
    ).json()
    cash = next(c for c in report["checks"] if c["check"] == "cash")
    # 90M (original 10-K) vs vendor 92M is 2.2%: discrepancy, nothing restated.
    assert cash["filing_values"] == [80000000, 90000000]
    assert cash["status"] == "discrepancy"
    assert "restated" not in _codes(report, "cash")
    assert filing["cover"] == []
    assert _status(report)["cover_shares"] == "unknown"


def test_vendor_provider_error_is_unknown_not_500(monkeypatch, calls, caplog):
    """F6: a provider error reads as vendor_value_missing on every check."""
    client = _client(monkeypatch, calls)

    def broken(symbol, as_of):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(fr, "_vendor_snapshot", broken)
    filing = fr.filing_evidence("SYN", FIXTURE["companyfacts"]).model_dump()
    with caplog.at_level(logging.WARNING, logger=fr.__name__):
        resp = client.post(
            f"{BASE}/reconciliation",
            json={"symbol": "SYN", "as_of": AS_OF, "filing": filing},
        )
    assert resp.status_code == 200
    report = resp.json()
    assert set(_status(report).values()) == {"unknown"}
    assert all(_codes(report, c) == {"vendor_value_missing"} for c in fr.CHECKS)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "RuntimeError" in text and "secret detail" not in text


def test_read_capped_fails_closed_over_the_cap():
    """F7: the SEC body is read in chunks and refused past the cap."""

    async def chunks(n):
        for _ in range(n):
            yield b"x" * 10

    assert asyncio.run(fr.read_capped(chunks(2), 25)) == b"x" * 20
    with pytest.raises(ValueError, match="response_too_large"):
        asyncio.run(fr.read_capped(chunks(3), 25))
    assert fr.SEC_MAX_BYTES == 50 * 1024 * 1024 and fr.SEC_TIMEOUT_SECONDS == 60


def test_no_temporary_equity_or_warrants_is_not_applicable(monkeypatch, calls):
    """F8: without the temporary-equity / warrant tags those checks are N/A."""
    facts = copy.deepcopy(FIXTURE["companyfacts"])
    gaap = facts["facts"]["us-gaap"]
    del gaap["TemporaryEquityCarryingAmountAttributableToParent"]
    del gaap["FairValueAdjustmentOfWarrants"]
    _, report, memo = _run(_client(monkeypatch, calls, facts=facts))
    assert _status(report)["preferred_equity"] == "not_applicable"
    assert _status(report)["fair_value_gains"] == "not_applicable"
    scores = {r["item"]: r["score"] for r in memo["scorecard"]}
    assert scores["preferred_equity"] == "N/A" and scores["fair_value_gains"] == "N/A"
    assert not {d["check"] for d in memo["differences"]} & {
        "preferred_equity",
        "fair_value_gains",
    }


def test_missing_source_memo_abstains_with_source_unavailable(monkeypatch, calls):
    """F8: payload None -> source_unavailable everywhere, memo abstains."""
    client = _client(monkeypatch, calls)
    monkeypatch.setattr(fr, "_company_facts", lambda symbol: None)
    filing = client.post(
        f"{BASE}/evidence", json={"symbol": "SYN", "as_of": AS_OF}
    ).json()
    assert filing["available"] is False
    report = client.post(
        f"{BASE}/reconciliation",
        json={"symbol": "SYN", "as_of": AS_OF, "filing": filing},
    ).json()
    phases = client.post(f"{BASE}/phases", json={"analysis": PHASES}).json()
    memo = client.post(
        f"{BASE}/memo", json={"reconciliation": report, "phases": phases}
    ).json()
    assert _codes(report, "cash") == {"source_unavailable"}
    assert memo["abstained"] and memo["abstain_reason"] == "source_unavailable"
    assert memo["differences"] == []


@pytest.mark.parametrize("field", ["end", "start"])
@pytest.mark.parametrize("bad", ["not-a-date", "2025-13-45", "20251231"])
def test_client_filing_fact_dates_must_be_iso(monkeypatch, calls, field, bad):
    """L1: a non-ISO fact date is a 422, never a 500."""
    client = _client(monkeypatch, calls)
    filing = client.post(
        f"{BASE}/evidence", json={"symbol": "SYN", "as_of": AS_OF}
    ).json()
    fact = next(f for facts in filing["annual"].values() for f in facts)
    fact[field] = bad
    resp = client.post(
        f"{BASE}/reconciliation",
        json={"symbol": "SYN", "as_of": AS_OF, "filing": filing},
    )
    assert resp.status_code == 422


def test_extreme_estimate_date_is_unknown_not_500(monkeypatch, calls):
    """L1: a year-1 estimate date makes the check unknown (HTTP 200)."""
    vendor = {**FIXTURE["vendor"], "estimate_dates": ["0001-01-01"]}
    client = _client(monkeypatch, calls, vendor=vendor)
    filing = client.post(
        f"{BASE}/evidence", json={"symbol": "SYN", "as_of": AS_OF}
    ).json()
    resp = client.post(
        f"{BASE}/reconciliation",
        json={"symbol": "SYN", "as_of": AS_OF, "filing": filing},
    )
    assert resp.status_code == 200
    assert _status(resp.json())["estimate_coverage"] == "unknown"
