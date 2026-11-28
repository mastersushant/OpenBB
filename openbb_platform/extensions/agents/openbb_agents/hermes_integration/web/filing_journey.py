"""Synthetic journey of the filing-reconciliation workflow (#1350).

``run_filing_journey`` drives ``synthetic.filing_reconcile`` through the same
path as the #1342 and #1348 journeys: preview -> approve (through the real
loopback sidecar) -> start -> jobs worker -> run card. It reuses
:func:`.journey.synthetic_stack` and installs counted, fixture-backed seams for
the SEC company facts, the fmp_cached vendor snapshot and the seven-phase
pipeline (a stand-in ``stock_analysis`` module that stops at phase 4). The
egress guard still refuses any non-loopback or live-port connection, so the run
makes zero real provider calls. All data is synthetic (ticker ``SYN``).

The seam call order is reported: the vendor check must have read both sources
before the pipeline runs.
"""

# The seams are module attributes by design; swapping them is the point.
# pylint: disable=protected-access

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import secrets
import tempfile
import types
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from openbb_mcp_server.story_adapters import filing_reconcile, single_name

from .journey import PRINCIPAL, _call, synthetic_stack
from .sidecar import LoopbackSidecar
from .xray_journey import _read

WORKFLOW_ID = "synthetic.filing_reconcile"
STAGES = 9
TABLES = ("memo_table", "phases_table", "reconcile_table")


@dataclasses.dataclass
class _Phase:
    """A phase result: gate, notes, the engine's verdict fields, a dated frame."""

    gate_passed: bool | None
    gate_notes: str
    bullish_count: int | None = None
    valuation_verdict: str | None = None
    action_label: str | None = None
    frame: Any = None


def _frame(column: str, value: str) -> Any:
    import pandas as pd  # pylint: disable=import-outside-toplevel

    return pd.DataFrame({column: [value]})


@dataclasses.dataclass
class _Flags:
    """Stand-in for ``AnalysisFeatureFlags`` (no switch is set)."""


@dataclasses.dataclass
class _Config:  # pylint: disable=too-many-instance-attributes
    """Stand-in for ``AnalysisConfig`` with the fields the adapter reads."""

    symbol: str
    benchmark: str
    enforce_gates: bool
    feature_flags: _Flags
    provider: str = "fmp_cached"
    start_fundamentals: str = "2021-01-01"
    start_technicals: str = "2024-01-01"
    end_date: str = "2026-11-27"


def _pipeline(calls: list[str]) -> types.ModuleType:
    """Return a stand-in pipeline that stops at the phase-4 gate (plan.md section 7)."""

    def run_full_analysis(cfg: _Config, *, regime: Any = None) -> dict[str, Any]:
        del cfg, regime
        calls.append("run_full_analysis")
        return {
            "p1": _Phase(True, "ok", frame=_frame("date", "2026-11-27")),
            "p2": _Phase(True, "ok", frame=_frame("period_ending", "2025-12-31")),
            "p3": _Phase(True, "ok", bullish_count=6),
            "p4": _Phase(False, "overvalued", valuation_verdict="Overvalued"),
            "p7": _Phase(None, "", action_label="Gate Failed"),
            "stopped_at": "p4",
        }

    module = types.ModuleType("stock_analysis")
    module.AnalysisFeatureFlags = _Flags  # type: ignore[attr-defined]
    module.AnalysisConfig = _Config  # type: ignore[attr-defined]
    module.run_full_analysis = run_full_analysis  # type: ignore[attr-defined]
    return module


@contextlib.contextmanager
def fixture_seams(
    calls: list[str], companyfacts: Mapping[str, Any], vendor: Mapping[str, Any]
) -> Iterator[None]:
    """Install counted SEC, vendor and pipeline seams over fixture data."""

    def company_facts(symbol: str) -> dict[str, Any]:
        del symbol
        calls.append("_company_facts")
        return copy.deepcopy(dict(companyfacts))

    def vendor_snapshot(symbol: str, as_of: str) -> filing_reconcile.VendorSnapshot:
        del symbol, as_of
        calls.append("_vendor_snapshot")
        return filing_reconcile.VendorSnapshot(**copy.deepcopy(dict(vendor)))

    module = _pipeline(calls)
    saved = (
        filing_reconcile._company_facts,
        filing_reconcile._vendor_snapshot,
        single_name.load_pipeline,
    )
    filing_reconcile._company_facts = company_facts
    filing_reconcile._vendor_snapshot = vendor_snapshot
    single_name.load_pipeline = lambda: module
    try:
        yield
    finally:
        (
            filing_reconcile._company_facts,
            filing_reconcile._vendor_snapshot,
            single_name.load_pipeline,
        ) = saved


def _phase(row: list[Any], columns: list[str]) -> dict[str, Any]:
    return dict(zip(columns, row))


def run_filing_journey(  # pylint: disable=too-many-locals
    companyfacts: Mapping[str, Any], vendor: Mapping[str, Any]
) -> dict[str, Any]:
    """Preview, approve, start, run the worker, read the card and the memo."""
    with tempfile.TemporaryDirectory(
        prefix="hfp-filing-", ignore_cleanup_errors=True
    ) as tmp:
        root = Path(tmp)
        token = secrets.token_urlsafe(32)
        token_file = root / "state" / "sidecar-auth" / "openbb-hfp.token"
        token_file.parent.mkdir(parents=True)
        token_file.write_text(token, encoding="utf-8")
        with synthetic_stack(root) as stack, fixture_seams(
            stack.provider_calls, companyfacts, vendor
        ), LoopbackSidecar(
            principal=PRINCIPAL, token_file=token_file, backend=stack.backend
        ) as side:
            plan_id = stack.story.post(
                "/api/v1/story/plans", json={"workflow_id": WORKFLOW_ID}
            ).json()["plan_id"]
            _, card = _call(side.port, token, "GET", f"/plans/{plan_id}")
            body = {
                "plan_sha256": card["plan_sha256"],
                "approval_nonce": card["approval_nonce"],
            }
            code, approved = _call(
                side.port, token, "POST", f"/plans/{plan_id}/approve", body
            )
            start = stack.story.post(f"/api/v1/story/plans/{plan_id}/start", json={})
            run_id = start.json()["run_id"]
            ran = stack.worker.run_once()
            _, run_card = _call(side.port, token, "GET", f"/runs/{run_id}")
            arts = stack.rows(
                stack.store,
                "SELECT record FROM story_artifacts WHERE run_id = ?",
                run_id,
            )
            records = [json.loads(r[0]) for r in arts]
            by_stage = {r.get("stage_id"): r for r in records}
            tables = {s: _read(root, by_stage.get(s)) for s in TABLES}
            result = _read(root, by_stage.get(None))
            calls, egress = list(stack.provider_calls), list(stack.egress)
    stored = sorted((r["ref"]["artifact_id"], r["ref"]["sha256"]) for r in records)
    shown = sorted(
        (a["artifact_id"], a["sha256"]) for a in run_card.get("artifacts", [])
    )
    memo = tables["memo_table"]
    report = {
        "scenario": "filing_reconcile",
        "approve": f"{code}:{approved.get('result') or approved.get('error')}",
        "start_status": start.status_code,
        "worker_ran": bool(ran),
        "outcome": run_card.get("outcome"),
        "stages": len(result.get("stages") or []),
        "artifacts": len(shown),
        "tables": sorted(s for s in by_stage if s),
        "artifacts_sha_ok": bool(shown) and shown == stored,
        "call_order": calls,
        "provider_calls": dict(sorted(Counter(calls).items())),
        "egress_refused": len(egress),
        "checks": {
            row[0]: row[1] for row in tables["reconcile_table"].get("rows") or []
        },
        "phases": [
            _phase(row, tables["phases_table"].get("columns") or [])
            for row in tables["phases_table"].get("rows") or []
        ],
        "scorecard": [row[:3] for row in memo.get("rows") or []],
    }
    report["ok"] = (
        report["approve"] == "200:approved"
        and report["start_status"] == 202
        and report["outcome"] == "succeeded"
        and report["stages"] == STAGES
        and report["artifacts"] == len(TABLES) + 1
        and report["tables"] == list(TABLES)
        and report["artifacts_sha_ok"]
        and report["call_order"]
        == ["_company_facts", "_vendor_snapshot", "run_full_analysis"]
        and report["egress_refused"] == 0
    )
    return report
