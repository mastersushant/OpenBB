"""Filing-evidence reconciliation (#1350). Expected values are hand-derived
from the synthetic fixture (plan.md section 7), never from the code under test."""

from __future__ import annotations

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
    vendor = {**FIXTURE["vendor"], "estimate_fiscal_years": [2025, 2026, 2027]}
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


def test_seam_contract_vendor_snapshot_fields():
    """The live seam fills only fields VendorSnapshot declares (extra=forbid)."""
    period = set(fr.VendorPeriod.model_fields)
    assert period == {
        "period_ending",
        "total_common_equity",
        "cash_and_cash_equivalents",
        "cost_of_revenue",
        "operating_income",
        "weighted_average_diluted_shares_outstanding",
    }


def test_fiscal_period_mismatch_is_unknown_not_compared(monkeypatch, calls):
    """Vendor fiscal year ends in June; the filing in December: no comparison."""
    vendor = copy.deepcopy(FIXTURE["vendor"])
    for period in vendor["annual"]:
        period["period_ending"] = period["period_ending"][:4] + "-06-30"
    _, report, _ = _run(_client(monkeypatch, calls, vendor=vendor))
    assert _status(report)["cash"] == "unknown"
    assert _codes(report, "cash") == {"period_not_matched"}
