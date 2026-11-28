"""Hydrated private values never reach agent-visible surfaces (#1343 T03).

A finished synthetic run carries one private metric whose exact value is the
synthetic sentinel ``projection.SENTINELS["amount"]``. Every surface the agent,
logs or the external Workspace copilot path can see is captured and scanned
with :func:`projection.scan_text`: log records (DEBUG, root), process stdout/stderr, the run card,
the MCP tool results Hermes can call for the run (``story_run_outcome``,
``story_artifact_list``, ``story_artifact_read``), the evidence projection, the
handles (raw and base64/hex-decoded) and the Workspace ``/query`` and
``/agents.json`` answers in the HFP profile. The hydrate response is the
positive control: it alone carries the sentinel.
"""

# pylint: disable=redefined-outer-name

from __future__ import annotations

import base64
import binascii
import json
import logging

import pytest

pytest.importorskip("openbb_portfolio_intel")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openbb_agents.hermes_integration import access, projection  # noqa: E402
from openbb_agents.hermes_integration.access import HERMES_FINANCE_POLICY  # noqa: E402

from . import metric_stack  # noqa: E402
from .metric_stack import FIELD, SENTINEL  # noqa: E402


@pytest.fixture
def captured(tmp_path, monkeypatch, caplog, capfd):
    """Build the stack and capture every surface, with logs at DEBUG."""
    caplog.set_level(logging.DEBUG)
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error", "httpx", "fastapi"):
        caplog.set_level(logging.DEBUG, logger=name)
    stack = metric_stack.build(tmp_path, monkeypatch)
    run_id = stack["run_id"]
    story = stack["story"]
    surfaces: dict[str, str] = {}
    card = stack["side"].get(f"/runs/{run_id}")
    surfaces["run_card"] = card.text
    surfaces["story_run_outcome"] = story.get(
        f"/api/v1/story/runs/{run_id}/outcome"
    ).text
    listing = story.get("/api/v1/story/artifacts", params={"run_id": run_id})
    assert listing.status_code == 200, listing.text
    surfaces["story_artifact_list"] = listing.text
    for artifact_id in stack["artifacts"]:
        read = story.get(f"/api/v1/story/runs/{run_id}/artifacts/{artifact_id}")
        assert read.status_code == 200, read.text
        surfaces[f"story_artifact_read:{artifact_id[:8]}"] = read.text
    proj = projection.project(
        {
            "run_id": run_id,
            "artifact_id": stack["artifact_id"],
            "metrics": {FIELD: SENTINEL},
            "findings": [],
            "aggregates": {},
            "capability_status": "granted",
            "as_of": "2026-11-28",
        },
        gate=HERMES_FINANCE_POLICY,
        principal="hermes_runtime",
        fields=sorted(access.EVIDENCE_PROJECTION_FIELDS),
    )
    surfaces["projection"] = proj.model_dump_json()
    handles = [m["handle"] for m in card.json()["metrics"]]
    surfaces["handles"] = json.dumps(handles)
    surfaces["handles_decoded"] = " ".join(_decodings(handles))
    hydrate = stack["side"].post("/metrics/hydrate", json={"handles": handles})
    surfaces.update(_workspace_surfaces(monkeypatch))
    out, err = capfd.readouterr()
    surfaces["stdio"] = out + err
    return {
        "surfaces": surfaces,
        "hydrate": hydrate,
        "logs": caplog,
        "card": card.json(),
        "stack": stack,
    }


def _decodings(handles):
    """Every dot-segment of every handle, decoded as base64, urlsafe-base64 and hex."""
    out = []
    for handle in handles:
        for part in handle.split("."):
            padded = part + "=" * (-len(part) % 4)
            for decode in (base64.b64decode, base64.urlsafe_b64decode, bytes.fromhex):
                try:
                    out.append(decode(padded if decode is not bytes.fromhex else part))
                except (binascii.Error, ValueError):
                    continue
    return [b.decode("latin-1") for b in out]


def _workspace_surfaces(monkeypatch):
    copilot = pytest.importorskip("openbb_portfolio.copilot")
    monkeypatch.setenv("OPENBB_WORKSPACE_QUERY_PROFILE", "hfp")
    app = FastAPI()
    app.include_router(copilot.router)
    client = TestClient(app)
    body = {
        "messages": [{"role": "human", "content": f"what is my total? {SENTINEL}"}],
        "widgets": {"primary": []},
    }
    query = client.post("/query", json=body)
    assert query.status_code == 503
    return {
        "workspace_query": query.text,
        "workspace_agents_json": client.get("/agents.json").text,
    }


def test_hydrate_is_the_positive_control(captured):
    """The sentinel is reachable: the scan would see it where it leaks."""
    hydrate = captured["hydrate"]
    assert hydrate.status_code == 200
    assert hydrate.json()["results"][0]["value"] == SENTINEL
    assert "sentinel:amount" in projection.scan_text(hydrate.text)


SURFACES = (
    "run_card",
    "story_run_outcome",
    "story_artifact_list",
    "story_artifact_read",
    "projection",
    "handles",
    "handles_decoded",
    "workspace_query",
    "workspace_agents_json",
    "stdio",
)


def test_surfaces_never_carry_the_value(captured):
    """One stack, every surface scanned (one build keeps the suite fast)."""
    hits = {}
    for surface in SURFACES:
        texts = {
            k: v for k, v in captured["surfaces"].items() if k.split(":")[0] == surface
        }
        assert texts, f"surface {surface} was not captured"
        for name, text in texts.items():
            found = projection.scan_text(text)
            if found:
                hits[name] = found
    assert hits == {}


def test_logs_never_carry_the_value(captured):
    logs = captured["logs"]
    # The stack is built in fixture setup, so its records live in that phase.
    records = logs.get_records("setup") + logs.records
    assert records, "no log records captured: the capture is not wired"
    text = "\n".join(f"{r.name} {r.getMessage()} {r.args!r}" for r in records)
    assert SENTINEL not in text
    assert "sentinel:amount" not in projection.scan_text(text)
    # The Workspace refusal is logged with its code only.
    assert any("query_delegation_disabled" in r.getMessage() for r in records)


def test_card_carries_refs_and_handles_only(captured):
    [entry] = captured["card"]["metrics"]
    assert projection.METRIC_REF_RE.fullmatch(entry["ref"])
    assert entry["ref"] in captured["surfaces"]["projection"]
    assert entry["handle"].startswith("mt1.")
