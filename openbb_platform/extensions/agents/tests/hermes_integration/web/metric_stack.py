"""Shared synthetic stack for the #1343 metric hydration and privacy tests.

Real plan/run/artifact/job stores and worker over temporary paths, a finished
synthetic run, a projection key file outside any git tree and a private metric
store holding the synthetic sentinel. No real data, no network, no live DB.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_agents.hermes_integration import projection
from openbb_agents.hermes_integration.web import security, sidecar
from openbb_agents.hermes_integration.web.backend import StoryBackend
from openbb_agents.hermes_integration.web.private_metrics import PrivateMetricStore
from openbb_core.api.dependency.jobs import get_job_service
from openbb_core.app.jobs.registry import JobRegistry
from openbb_core.app.jobs.sqlite_store import SqliteJobStore
from openbb_core.app.jobs.worker import JobWorker
from openbb_core.app.service.job_service import JobService
from openbb_mcp_server.story_adapters import analytics
from openbb_mcp_server.story_adapters.artifacts import compose_story_artifacts_app
from openbb_mcp_server.story_adapters.jobs import compose_story_jobs_app
from openbb_mcp_server.story_adapters.registry import compose_story_registry_app
from openbb_mcp_server.story_adapters.story_job_kinds import get_job_definitions

PRINCIPAL = "hermes#0123456789abcdef"
OTHER = "hermes#fedcba9876543210"
WID = "synthetic.basket_xray"
PORT = 8799
FIELD = "total_value"
SENTINEL = projection.SENTINELS["amount"]


def sidecar_client(
    *,
    principal: str,
    backend: StoryBackend | None,
    metrics,
    token_file: Path,
    token: str,
) -> TestClient:
    guarded = sidecar.create_app(
        sidecar.SidecarConfig(
            port=PORT,
            principal=principal,
            token_file=token_file,
            backend=backend,
            metrics=metrics,
        )
    )
    client = TestClient(guarded, base_url=f"http://127.0.0.1:{PORT}")
    client.headers[security.TOKEN_HEADER] = token
    return client


def build(tmp_path: Path, monkeypatch: Any) -> dict[str, Any]:
    """Build the stack, finish one synthetic run and seed the sentinel metric."""
    store, root = tmp_path / "runs.sqlite", tmp_path / "artifacts"
    monkeypatch.setenv("OPENBB_STORY_RUN_STORE", str(store))
    monkeypatch.setenv("OPENBB_STORY_ARTIFACT_ROOT", str(root))
    key_file = tmp_path / "keys" / "projection.key"
    key_file.parent.mkdir()
    key_file.write_text(secrets.token_hex(32), encoding="utf-8")
    monkeypatch.setenv(projection.PROJECTION_KEY_ENV, str(key_file))
    for name in ("_nport_rows", "_search_ticker", "_profile_sector"):

        def seam(*_a, _name=name, **_k):
            raise AssertionError(f"provider seam {_name} reached")

        monkeypatch.setattr(analytics, name, seam)
    service = JobService(
        store=SqliteJobStore(tmp_path / "jobs.db"),
        registry=JobRegistry(get_job_definitions()),
    )
    app = compose_story_registry_app(FastAPI(), principal=PRINCIPAL, store_path=store)
    app = compose_story_jobs_app(
        app, principal=PRINCIPAL, store_path=store, artifact_root=root
    )
    app = compose_story_artifacts_app(
        app, principal=PRINCIPAL, store_path=store, artifact_root=root
    )
    app.dependency_overrides[get_job_service] = lambda: service
    token = secrets.token_urlsafe(32)
    token_file = tmp_path / "state" / "sidecar-auth" / "openbb-hfp.token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text(token, encoding="utf-8")
    metrics = PrivateMetricStore(tmp_path / "private" / "hfp_private_metrics.sqlite")

    def backend_for(principal: str) -> StoryBackend:
        return StoryBackend(
            principal=principal,
            store_path=store,
            artifact_root=root,
            service=service,
            clock=lambda: datetime.now(timezone.utc),
        )

    side = sidecar_client(
        principal=PRINCIPAL,
        backend=backend_for(PRINCIPAL),
        metrics=metrics,
        token_file=token_file,
        token=token,
    )
    story = TestClient(app)
    plan = story.post("/api/v1/story/plans", json={"workflow_id": WID}).json()
    card = side.get(f"/plans/{plan['plan_id']}").json()
    approved = side.post(
        f"/plans/{card['plan_id']}/approve",
        json={
            "plan_sha256": card["plan_sha256"],
            "approval_nonce": card["approval_nonce"],
        },
    )
    assert approved.status_code == 200, approved.text
    started = story.post(f"/api/v1/story/plans/{card['plan_id']}/start", json={})
    run_id = started.json()["run_id"]
    JobWorker(service=service, worker_id="test-worker").run_once()
    artifacts = side.get(f"/runs/{run_id}").json()["artifacts"]
    assert artifacts, "synthetic run produced no artifacts"
    artifact_id = artifacts[0]["artifact_id"]
    metrics.put(PRINCIPAL, run_id, artifact_id, FIELD, SENTINEL)
    return {
        "story": story,
        "side": side,
        "metrics": metrics,
        "run_id": run_id,
        "artifact_id": artifact_id,
        "artifacts": [a["artifact_id"] for a in artifacts],
        "backend_for": backend_for,
        "token_file": token_file,
        "token": token,
        "key": projection.load_projection_key(),
    }
