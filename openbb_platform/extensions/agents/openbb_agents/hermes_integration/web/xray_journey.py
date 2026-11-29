"""Synthetic journey of the look-through x-ray workflow (#1348 T03).

``run_xray_journey`` drives ``synthetic.lookthrough_xray`` through the same path
as the #1342 journey: preview -> approve (through the real loopback sidecar) ->
start -> jobs worker -> run card. It reuses :func:`.journey.synthetic_stack`,
whose provider seams refuse, and then installs fixture-backed N-PORT and
calendar seams that count their calls. The egress guard still refuses any
non-loopback or live-port connection, so the run makes zero real provider
calls. All data is synthetic (``SYN-*`` tickers).
"""

# The seams are module attributes by design; swapping them is the point.
# pylint: disable=protected-access

from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import tempfile
from collections import Counter
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

from openbb_mcp_server.story_adapters import analytics, xray_evidence

from .journey import PRINCIPAL, _call, synthetic_stack
from .sidecar import LoopbackSidecar

WORKFLOW_ID = "synthetic.lookthrough_xray"
STAGES = 11
# Fixture seam data (plan.md section 2): one N-PORT filer, one non-filer; the
# earnings feed carries an unheld symbol, the dividend feed is down.
NPORT_ROWS: dict[str, list[dict[str, Any]]] = {
    "SYN-ETF": [
        {"name": n, "weight": w, "asset_category": "EC", "period_ending": "2026-09-30"}
        for n, w in (
            ("Syn Alpha Inc", 0.50),
            ("Syn Beta Corp", 0.30),
            ("Syn Gamma Ltd", 0.20),
        )
    ]
}
CALENDAR_ROWS: dict[str, list[dict[str, Any]] | None] = {
    "earnings": [
        {"symbol": "SYN-B", "date": "2026-12-03"},
        {"symbol": "SYN-A", "date": "2026-12-10"},
        {"symbol": "SYN-ZZZ", "date": "2026-12-05"},
    ],
    "dividend": None,
    "splits": [],
}


@contextlib.contextmanager
def fixture_seams(calls: list[str]) -> Iterator[None]:
    """Install counted, fixture-backed N-PORT and calendar seams."""

    def nport_rows(symbol: str) -> list[dict[str, Any]]:
        calls.append("_nport_rows")
        if symbol not in NPORT_ROWS:
            raise analytics.NportUnavailable(f"{symbol}: not an N-PORT filer")
        return [dict(row) for row in NPORT_ROWS[symbol]]

    def calendar_rows(kind: str, start: date, end: date) -> list[dict[str, Any]]:
        del start, end
        calls.append("_calendar_rows")
        rows = CALENDAR_ROWS[kind]
        if rows is None:
            raise RuntimeError(f"synthetic {kind} calendar outage")
        return [dict(row) for row in rows]

    saved = (analytics._nport_rows, xray_evidence._calendar_rows)
    analytics._nport_rows = nport_rows
    xray_evidence._calendar_rows = calendar_rows
    try:
        yield
    finally:
        analytics._nport_rows, xray_evidence._calendar_rows = saved


def _read(root: Path, record: dict[str, Any] | None) -> Any:
    """One JSON artifact's content, after checking its bytes against its sha256."""
    if record is None:
        return {}
    ref = record["ref"]
    data = next(root.rglob(f"{ref['artifact_id']}*")).read_bytes()
    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
        raise ValueError("artifact bytes do not match their sha256")
    return json.loads(data)


def _limitations(table: dict[str, Any]) -> list[list[str]]:
    """``[code, section, subject]`` rows of the x-ray evidence table."""
    found = []
    for section, _coverage, _sources, cell in table.get("rows") or []:
        for item in filter(None, (cell or "").split("; ")):
            code, subject = item.split("@", 1)
            found.append([code, section, subject])
    return found


def run_xray_journey() -> dict[str, Any]:  # pylint: disable=too-many-locals
    """Preview, approve, start, run the worker, read the card and the x-ray."""
    with tempfile.TemporaryDirectory(
        prefix="hfp-xray-", ignore_cleanup_errors=True
    ) as tmp:
        root = Path(tmp)
        token = secrets.token_urlsafe(32)
        token_file = root / "state" / "sidecar-auth" / "openbb-hfp.token"
        token_file.parent.mkdir(parents=True)
        token_file.write_text(token, encoding="utf-8")
        with synthetic_stack(root) as stack, fixture_seams(
            stack.provider_calls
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
            limitations = _limitations(_read(root, by_stage.get("xray_table")))
            # The job's own record of the run (no stage id) lists every stage.
            result = _read(root, by_stage.get(None))
            calls, egress = list(stack.provider_calls), list(stack.egress)
    stored = sorted((r["ref"]["artifact_id"], r["ref"]["sha256"]) for r in records)
    shown = sorted(
        (a["artifact_id"], a["sha256"]) for a in run_card.get("artifacts", [])
    )
    report = {
        "scenario": "xray",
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
        "limitations": limitations,
    }
    report["ok"] = (
        report["approve"] == "200:approved"
        and report["start_status"] == 202
        and report["outcome"] == "succeeded"
        and report["stages"] == STAGES
        and report["artifacts"] == 6
        and len(report["tables"]) == 5
        and report["artifacts_sha_ok"]
        and report["provider_calls"] == {"_calendar_rows": 3, "_nport_rows": 2}
        and report["egress_refused"] == 0
    )
    return report
