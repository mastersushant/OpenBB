"""Synthetic journey of the scenario and analyst-basket workflow (#1351 T03).

``run_scenario_journey`` drives ``synthetic.scenario_baskets`` through the same
path as the #1342 / #1348 journeys: preview -> approve (through the real
loopback sidecar) -> start -> jobs worker -> run card. It reuses
:func:`.journey.synthetic_stack` unchanged: the workflow is pure computation,
so every provider seam stays a refusing, counted seam and the expected count
is zero. The egress guard refuses any non-loopback or live-port connection.
All data is synthetic (``SYN-*`` tickers).
"""

from __future__ import annotations

import json
import secrets
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from .journey import PRINCIPAL, _call, synthetic_stack
from .sidecar import LoopbackSidecar
from .xray_journey import _read

WORKFLOW_ID = "synthetic.scenario_baskets"
STAGES = 3


def scenario_rows(table: dict[str, Any]) -> dict[str, dict[str, list[Any]]]:
    """``{section: {metric: [baseline, scenario, delta, status, provenance]}}``."""
    columns = table.get("columns") or []
    out: dict[str, dict[str, list[Any]]] = {}
    for row in table.get("rows") or []:
        cell = dict(zip(columns, row))
        out.setdefault(cell["section"], {})[str(cell["metric"])] = [
            cell["baseline"],
            cell["scenario"],
            cell["delta"],
            cell["status"],
            cell["provenance"],
        ]
    return out


def run_scenario_journey() -> dict[str, Any]:  # pylint: disable=too-many-locals
    """Preview, approve, start, run the worker, read the card and the table."""
    with tempfile.TemporaryDirectory(
        prefix="hfp-scenario-", ignore_cleanup_errors=True
    ) as tmp:
        root = Path(tmp)
        token = secrets.token_urlsafe(32)
        token_file = root / "state" / "sidecar-auth" / "openbb-hfp.token"
        token_file.parent.mkdir(parents=True)
        token_file.write_text(token, encoding="utf-8")
        with synthetic_stack(root) as stack, LoopbackSidecar(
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
            rows = scenario_rows(_read(root, by_stage.get("scenario_table")))
            result = _read(root, by_stage.get(None))
            calls, egress = list(stack.provider_calls), list(stack.egress)
    stored = sorted((r["ref"]["artifact_id"], r["ref"]["sha256"]) for r in records)
    shown = sorted(
        (a["artifact_id"], a["sha256"]) for a in run_card.get("artifacts", [])
    )
    report = {
        "scenario": "scenario_baskets",
        "approve": f"{code}:{approved.get('result') or approved.get('error')}",
        "start_status": start.status_code,
        "worker_ran": bool(ran),
        "outcome": run_card.get("outcome"),
        "stages": len(result.get("stages") or []),
        "artifacts": len(shown),
        "tables": sorted(s for s in by_stage if s),
        "artifacts_sha_ok": bool(shown) and shown == stored,
        "provider_calls": dict(sorted(Counter(calls).items())),
        "egress_refused": len(egress),
        "rows": rows,
    }
    report["ok"] = (
        report["approve"] == "200:approved"
        and report["start_status"] == 202
        and report["outcome"] == "succeeded"
        and report["stages"] == STAGES
        and report["artifacts"] == 2
        and report["tables"] == ["scenario_table"]
        and report["artifacts_sha_ok"]
        and report["provider_calls"] == {}
        and report["egress_refused"] == 0
    )
    return report
