"""Filing reconciliation through the Hermes workflow path (#1350).

Ordering is proven twice: statically on the shipped manifest (no stage that
sees pipeline output precedes ``reconcile``; ``reconcile`` has no transitive
dependency on ``analysis``) and dynamically by the order in which the counted
seams were called during a real run. Expected statuses and scores are the hand
derivation of plan.md section 7, never output of the code under test.
"""

# pylint: disable=import-outside-toplevel,redefined-outer-name

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("openbb_portfolio_intel")

WID = "synthetic.filing_reconcile"
FIXTURE = (
    Path(__file__).resolve().parents[4]
    / "mcp_server"
    / "tests"
    / "story_adapters"
    / "fixtures"
    / "filing_reconcile_synthetic.json"
)
EXPECTED_CHECKS = {
    "cover_shares": "discrepancy",
    "float_vs_shares": "discrepancy",
    "preferred_equity": "discrepancy",
    "cogs_basis": "discrepancy",
    "cash": "match",
    "fair_value_gains": "discrepancy",
    "diluted_shares": "discrepancy",
    "estimate_coverage": "diagnostic",
}
EXPECTED_GATES = [
    ["p1", "phase_gate", "PASS"],
    ["p2", "phase_gate", "PASS"],
    ["p3", "phase_gate", "PASS"],
    ["p4", "phase_gate", "FAIL"],
    ["p5", "phase_gate", "UNKNOWN"],
    ["p6", "phase_gate", "UNKNOWN"],
    ["p7", "phase_gate", "UNKNOWN"],
]


def _manifest():
    from openbb_agents.hermes_integration.workflow_runner import WorkflowManifest

    return WorkflowManifest.model_validate(_document())


def _document() -> dict:
    from openbb_mcp_server.story_adapters.registry import default_workflow_dir

    path = Path(default_workflow_dir()) / f"{WID}.workflow.json"
    return json.loads(path.read_text("utf-8"))


def _ancestors(stages: dict, stage_id: str) -> set[str]:
    found: set[str] = set()
    todo = list(stages[stage_id]["depends_on"])
    while todo:
        current = todo.pop()
        if current not in found:
            found.add(current)
            todo.extend(stages[current]["depends_on"])
    return found


@pytest.fixture(scope="module")
def report():
    """One synthetic filing-reconciliation journey, shared below."""
    from openbb_agents.hermes_integration.web.filing_journey import run_filing_journey

    data = json.loads(FIXTURE.read_text("utf-8"))
    return run_filing_journey(data["companyfacts"], data["vendor"])


def test_filing_reconcile_admitted_with_live_pins():
    """The workflow is admitted against the live portfolio-ops pins."""
    from openbb_agents.hermes_integration.admission import admit_workflow
    from openbb_agents.hermes_integration.workflow_admit import live_tool_hashes
    from openbb_mcp_server.story_adapters.registry import (
        WorkflowCatalog,
        default_workflow_dir,
    )

    admission = admit_workflow(_document(), live_tools=asyncio.run(live_tool_hashes()))
    assert admission.admitted, admission.rejections
    assert WorkflowCatalog(default_workflow_dir()).digest(WID) == (
        admission.workflow_manifest_sha256
    )


def test_reconciliation_precedes_every_consumer_of_pipeline_output():
    """Static ordering: pipeline output is only seen after ``reconcile``."""
    stages = {s["id"]: s for s in _document()["stages"]}
    tools = {s["id"]: s["capabilities"][0] for s in stages.values()}
    assert tools["reconcile"] == "platform:story_vendor_reconciliation"
    assert tools["analysis"] == "platform:story_single_name_analysis"
    assert "analysis" not in _ancestors(stages, "reconcile")
    assert "phases" not in _ancestors(stages, "reconcile")
    for stage_id in stages:
        if "analysis" in _ancestors(stages, stage_id) | {stage_id}:
            assert "reconcile" in _ancestors(stages, stage_id), stage_id
    assert {"reconcile", "phases"} <= _ancestors(stages, "memo")
    inputs = {i["from_stage"] for i in stages["reconcile"]["inputs"]}
    assert inputs == {"filing"}


def test_runner_orders_reconcile_before_analysis():
    """The runner's execution order puts the vendor check before the pipeline."""
    from openbb_agents.hermes_integration import workflow_runner

    order = [
        s.id for s in workflow_runner._ordered(_manifest())
    ]  # pylint: disable=protected-access
    assert order.index("filing") < order.index("reconcile") < order.index("analysis")
    assert order.index("phases") < order.index("memo")


def test_journey_succeeds_and_reads_sources_before_the_pipeline(report):
    """Preview -> approve -> start -> worker -> card; SEC and vendor read first."""
    assert report["ok"], report
    assert report["outcome"] == "succeeded"
    assert report["stages"] == 9
    assert report["tables"] == ["memo_table", "phases_table", "reconcile_table"]
    assert report["artifacts_sha_ok"]
    assert report["call_order"] == [
        "_company_facts",
        "_vendor_snapshot",
        "run_full_analysis",
    ]
    assert report["egress_refused"] == 0


def test_journey_tables_equal_the_hand_derivation(report):
    """Eight check statuses, phase evidence and the gate rows of the scorecard."""
    assert report["checks"] == EXPECTED_CHECKS
    phases = {p["phase"]: p for p in report["phases"]}
    assert phases["p1"]["source_as_of"] == "2026-11-27"
    assert phases["p2"]["source_as_of"] == "2025-12-31"
    assert phases["p4"]["verdict"] == "Overvalued"
    assert phases["p4"]["gate_passed"] is False
    assert [phases[k]["source_as_of_status"] for k in ("p5", "p6", "p7")] == [
        "not_run"
    ] * 3
    # 8 vendor checks + 7 phase gates; the memo receives both inputs.
    assert len(report["scorecard"]) == 15
    assert [r for r in report["scorecard"] if r[1] == "phase_gate"] == EXPECTED_GATES
    vendor = {r[0]: r[2] for r in report["scorecard"] if r[1] == "vendor_check"}
    assert vendor == {
        "cover_shares": "FAIL",
        "float_vs_shares": "FAIL",
        "preferred_equity": "FAIL",
        "cogs_basis": "FAIL",
        "cash": "PASS",
        "fair_value_gains": "FAIL",
        "diluted_shares": "FAIL",
        "estimate_coverage": "CAUTION",
    }


def test_reconcile_arguments_never_carry_pipeline_output():
    """The vendor-check builder passes only the filing stage's output."""
    from openbb_agents.hermes_integration import workflow_runner

    stage = next(s for s in _manifest().stages if s.id == "reconcile")
    ctx = {
        "inputs": workflow_runner.synthetic_inputs(WID),
        "stage": stage,
        "outputs": {"filing": {"available": True}, "analysis": {"phases": {}}},
    }
    args = workflow_runner._ARGUMENTS["story_vendor_reconciliation"](
        ctx
    )  # pylint: disable=protected-access
    assert args == {
        "symbol": "SYN",
        "as_of": "2026-11-27",
        "filing": {"available": True},
    }


class _Crash(BaseException):
    """Stands in for a killed worker: escapes every ``except Exception``."""


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """Temporary run store and artifact root shared by crash and resume."""
    monkeypatch.setenv("OPENBB_STORY_RUN_STORE", str(tmp_path / "runs.sqlite"))
    monkeypatch.setenv("OPENBB_STORY_ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    return tmp_path


def _execute(vendor: dict, *, crash_after=None, resume_run_id=None):
    """Run the shipped workflow through ``run_workflow`` over counted seams."""
    from openbb_agents.hermes_integration import workflow_runner
    from openbb_agents.hermes_integration.web.filing_journey import fixture_seams

    data = json.loads(FIXTURE.read_text("utf-8"))
    calls: list[str] = []
    seen: dict[str, str] = {}

    def hook(run_id, stage_id):
        seen["run_id"] = run_id
        if stage_id == crash_after:
            raise _Crash(stage_id)

    with fixture_seams(calls, data["companyfacts"], vendor):
        try:
            result = asyncio.run(
                workflow_runner._run_in_process(  # pylint: disable=protected-access
                    _document(),
                    workflow_runner.synthetic_inputs(WID),
                    "portfolio-ops",
                    resume_run_id=resume_run_id,
                    after_stage=hook,
                )
            )
        except _Crash:
            result = None
    return result, calls, seen.get("run_id")


def test_resume_after_crash_recomputes_every_filing_stage(stores):
    """Crash once ``memo`` is checkpointed; the resume recomputes all sources."""
    vendor = json.loads(FIXTURE.read_text("utf-8"))["vendor"]
    crashed, calls, run_id = _execute(vendor, crash_after="memo")
    assert crashed is None and run_id
    assert calls == ["_company_facts", "_vendor_snapshot", "run_full_analysis"]
    result, calls, _ = _execute(vendor, resume_run_id=run_id)
    assert result.run_id == run_id and result.outcome == "succeeded", result
    reused = {s.stage_id: s.reused for s in result.stages}
    assert reused == {
        "filing": True,
        "reconcile": True,
        "analysis": True,
        "phases": True,
        "memo": True,
        "reconcile_table": False,
        "phases_table": False,
        "memo_table": False,
        "checkpoint": False,
    }
    # Reused stages are recomputed (not read from a cache), in order.
    assert calls == ["_company_facts", "_vendor_snapshot", "run_full_analysis"]


def test_resume_with_changed_vendor_data_fails_closed(stores):
    """A recomputed vendor check that differs from its checkpoint fails resume."""
    vendor = json.loads(FIXTURE.read_text("utf-8"))["vendor"]
    _, _, run_id = _execute(vendor, crash_after="reconcile")
    drifted = {**vendor, "shares_outstanding": 36000000}
    result, calls, _ = _execute(drifted, resume_run_id=run_id)
    status = {s.stage_id: (s.status, s.error) for s in result.stages}
    assert status["filing"] == ("succeeded", None)
    assert status["reconcile"] == ("failed", "resume_output_mismatch")
    assert status["analysis"][0] == "not_run"
    assert not result.succeeded
    assert "run_full_analysis" not in calls
