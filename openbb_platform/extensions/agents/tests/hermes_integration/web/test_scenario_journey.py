"""Scenario and analyst-basket workflow through the Hermes path (#1351 T03).

The real stack of the #1342 journey (plan, sidecar approval, job worker, run
card) with the refusing, counted provider seams and the egress guard. The
expected values are the hand derivation of plan.md section 3, read from the
same fixture file the adapter tests use.
"""

# pylint: disable=import-outside-toplevel,redefined-outer-name

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("openbb_portfolio_intel")

WID = "synthetic.scenario_baskets"
FIXTURE = (
    Path(__file__).resolve().parents[4]
    / "mcp_server"
    / "tests"
    / "story_adapters"
    / "fixtures"
    / "scenario_baskets_expected.json"
)


@pytest.fixture(scope="module")
def report():
    """One synthetic scenario journey, shared by the assertions below."""
    from openbb_agents.hermes_integration.web.scenario_journey import (
        run_scenario_journey,
    )

    return run_scenario_journey()


def test_scenario_workflow_admitted_with_live_pins():
    """The sibling workflow is admitted against the live portfolio-ops pins."""
    from openbb_agents.hermes_integration.admission import admit_workflow
    from openbb_agents.hermes_integration.workflow_admit import live_tool_hashes
    from openbb_mcp_server.story_adapters.registry import (
        WorkflowCatalog,
        default_workflow_dir,
    )

    document = json.loads(
        (Path(default_workflow_dir()) / f"{WID}.workflow.json").read_text("utf-8")
    )
    admission = admit_workflow(document, live_tools=asyncio.run(live_tool_hashes()))
    assert admission.admitted, admission.rejections
    assert WorkflowCatalog(default_workflow_dir()).digest(WID) == (
        admission.workflow_manifest_sha256
    )


def test_runner_inputs_equal_the_fixture_inputs():
    """The shipped synthetic inputs are the hand-derived fixture inputs."""
    from openbb_agents.hermes_integration.workflow_runner import synthetic_inputs

    expected = json.loads(FIXTURE.read_text("utf-8"))["inputs"]
    got = synthetic_inputs(WID)
    for key in ("account_size", "kill_shot_drop"):
        expected.pop(key)  # the tool's defaults (100,000 and 20%)
    assert got == expected


def test_journey_succeeds_with_three_stages_and_no_provider_calls(report):
    """Preview -> approve -> start -> worker -> card; pure: zero seams, zero egress."""
    assert report["ok"], report
    assert report["outcome"] == "succeeded"
    assert report["stages"] == 3
    assert report["tables"] == ["scenario_table"]
    assert report["artifacts_sha_ok"]
    assert report["provider_calls"] == {}
    assert report["egress_refused"] == 0


def test_scenario_table_equals_the_hand_derivation(report):
    """Every section is ok, synthetic-provenanced and equals plan.md section 3."""
    expected = json.loads(FIXTURE.read_text("utf-8"))["expected"]["comparisons"]
    rows = report["rows"]
    assert set(rows) == set(expected)
    for section, metrics in expected.items():
        assert set(rows[section]) == set(metrics), section
        for metric, triple in metrics.items():
            baseline, scenario, delta, status, provenance = rows[section][metric]
            assert [baseline, scenario, delta] == pytest.approx(triple, abs=1e-12)
            assert status == "ok"
            assert all(
                p.endswith("@synthetic@synthetic@2026-10-30")
                for p in provenance.split("; ")
            ), provenance


def test_comparison_table_shows_blocked_sections_without_values():
    """A blocked section is one row: codes visible, no values."""
    from openbb_agents.hermes_integration.workflow_runner import evidence_table

    table = evidence_table(
        {
            "sections": [
                {
                    "section": "attribution",
                    "status": "blocked",
                    "sources": [],
                    "blocks": [{"code": "fixture_gap", "subject": "benchmark"}],
                }
            ],
            "comparisons": [],
        }
    )
    assert table["columns"][:5] == [
        "section",
        "metric",
        "baseline",
        "scenario",
        "delta",
    ]
    assert table["rows"] == [
        ["attribution", None, None, None, None, "blocked", "", "fixture_gap@benchmark"]
    ]
