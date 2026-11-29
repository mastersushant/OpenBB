"""Look-through x-ray through the Hermes workflow path (#1348 T03).

The real stack of the #1342 journey (plan, sidecar approval, job worker, run
card) with fixture-backed, counted provider seams and the egress guard. The
expected limitations are the hand derivation of plan.md section 2.
"""

# pylint: disable=import-outside-toplevel

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("openbb_portfolio_intel")

WID = "synthetic.lookthrough_xray"
EXPECTED_LIMITATIONS = [
    ["missing_constituents", "lookthrough", "SYN-NOFILE"],
    ["opaque_position", "lookthrough", "SYN-GLD"],
    ["mismatched_as_of", "lookthrough", "SYN-ETF"],
    ["mismatched_as_of", "risk_attribution", "SYN-NOFILE"],
    ["provider_data_absent", "catalysts", "dividend"],
]


@pytest.fixture(scope="module")
def report():
    """One synthetic x-ray journey, shared by the assertions below."""
    from openbb_agents.hermes_integration.web.xray_journey import run_xray_journey

    return run_xray_journey()


def test_lookthrough_xray_admitted_with_live_pins():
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


def test_journey_succeeds_with_eleven_stages_and_sha_matched_artifacts(report):
    """Preview -> approve -> start -> worker -> card: succeeded, all tables shown."""
    assert report["ok"], report
    assert report["outcome"] == "succeeded"
    assert report["stages"] == 11
    assert report["tables"] == [
        "catalysts_table",
        "concentration_table",
        "effective_table",
        "risk_table",
        "xray_table",
    ]
    assert report["artifacts_sha_ok"]


def test_journey_provider_calls_are_counted_fixture_seams_and_no_egress(report):
    """Two N-PORT reads (filer + non-filer), three calendars, zero egress."""
    assert report["provider_calls"] == {"_calendar_rows": 3, "_nport_rows": 2}
    assert report["egress_refused"] == 0


def test_xray_artifact_limitations_equal_the_hand_derivation(report):
    """The x-ray table carries exactly the five derived limitations."""
    assert sorted(report["limitations"]) == sorted(EXPECTED_LIMITATIONS)


def test_evidence_table_renders_new_outputs_and_keeps_old_ones():
    """Risk rows keep null contributions; sections join sources and limitations."""
    from openbb_agents.hermes_integration.workflow_runner import evidence_table

    risk = evidence_table(
        {
            "contributions": [
                {
                    "symbol": "SYN-NOFILE",
                    "weight": 0.15,
                    "series_as_of": "2026-11-20",
                    "component_var": None,
                    "share": None,
                    "excluded": "mismatched_as_of",
                }
            ]
        }
    )
    assert risk["rows"] == [
        ["SYN-NOFILE", 0.15, "2026-11-20", None, None, "mismatched_as_of"]
    ]
    xray = evidence_table(
        {
            "sections": [
                {
                    "section": "catalysts",
                    "coverage": 0.5,
                    "sources": [{"source": "calendar:earnings", "as_of": "2026-11-27"}],
                    "limitations": [{"code": "provider_data_absent", "subject": "dividend"}],
                }
            ]
        }
    )
    assert xray["columns"] == ["section", "coverage", "sources", "limitations"]
    assert xray["rows"] == [
        [
            "catalysts",
            0.5,
            "calendar:earnings@2026-11-27",
            "provider_data_absent@dividend",
        ]
    ]
    assert evidence_table({"hhi": 0.2, "largest": "SYN-A"})["columns"] == [
        "metric",
        "value",
    ]
