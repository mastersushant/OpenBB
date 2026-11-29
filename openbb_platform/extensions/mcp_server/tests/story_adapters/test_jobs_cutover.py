"""Story backtest jobs under the cutover policy: duplicate delivery and rollback (#1358).

Synthetic data only. The real ``run_backtest`` and the real backend selection
run; only the two engines are replaced by counting stubs that return a small
synthetic result, so the test can prove which engine ran and how often.
"""

# pylint: disable=redefined-outer-name,protected-access,import-outside-toplevel

import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip("openbb_backtest")

from openbb_backtest import cutover  # noqa: E402
from openbb_backtest.models import (  # noqa: E402
    BacktestResult,
    PerformanceMetrics,
    RunProvenance,
)
from openbb_backtest.routers import run_router  # noqa: E402
from openbb_mcp_server.story_adapters import story_job_kinds  # noqa: E402

# Reuse the story job harness (pytest runs with importlib mode, no packages).
_SPEC = importlib.util.spec_from_file_location(
    "story_test_jobs_for_cutover", Path(__file__).with_name("test_jobs.py")
)
_JOBS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_JOBS)
BACKTEST = _JOBS.BACKTEST
job_harness = _JOBS.job_harness

REAL_RUN_BACKTEST = story_job_kinds.run_backtest
NAUTILUS = {**BACKTEST, "config": {**BACKTEST["config"], "backend": "nautilus"}}


def _result(config, backend):
    metrics = PerformanceMetrics(**{name: 0.0 for name in PerformanceMetrics.model_fields})
    result = BacktestResult(
        equity_curve=[],
        trades=[],
        positions=[],
        metrics=metrics,
        engine_used=backend,
        config=config,
    )
    if backend == "nautilus":
        provenance = RunProvenance(
            backend="nautilus",
            backend_source="config",
            engine="nautilus",
            strategy_review="reviewed",
        )
        result = result.model_copy(update={"provenance": provenance})
    return result


@pytest.fixture
def engines(job_harness, monkeypatch):  # noqa: F811
    """Restore the real run_backtest; count legacy and nautilus engine runs."""
    from openbb_backtest.adapters.nautilus import backend

    calls = {"legacy": 0, "nautilus": 0}

    def legacy(config, **_kw):
        calls["legacy"] += 1
        return _result(config, "event")

    def nautilus(config, **_kw):
        calls["nautilus"] += 1
        return _result(config, "nautilus")

    monkeypatch.setattr(story_job_kinds, "run_backtest", REAL_RUN_BACKTEST)
    monkeypatch.setattr(run_router, "_run_legacy", legacy)
    monkeypatch.setattr(backend, "run", nautilus)
    return calls


def _rollback(monkeypatch, tmp_path):
    doc = json.loads(cutover.POLICY_PATH.read_text("utf-8"))
    for entry in doc["entries"]:
        if entry["consumer"] == "story.backtest":
            entry["rollback"] = True
    path = tmp_path / "rolled_back.json"
    path.write_text(json.dumps(doc), "utf-8")
    loaded = cutover.load_policy(path)
    monkeypatch.setattr(cutover, "active_policy", lambda: loaded)


def _artifact(job_harness, done):  # noqa: F811
    ref = done["result"]["artifact"]
    read = job_harness.alice.get(
        f"/api/v1/story/runs/{ref['run_id']}/artifacts/{ref['artifact_id']}"
    ).json()
    return json.loads(read["text"])


def test_story_backtest_records_its_consumer_and_default(job_harness, engines):  # noqa: F811
    job = job_harness.submit(operation_id="op-default")
    assert job_harness.worker.run_once().status == "succeeded"
    selection = _artifact(job_harness, job_harness.get(job.job_id).json())[
        "provenance"
    ]["selection"]
    assert selection["consumer"] == "story.backtest"
    assert (selection["backend"], selection["source"]) == ("legacy", "default")
    assert engines == {"legacy": 1, "nautilus": 0}


def test_redelivery_after_rollback_returns_the_first_result_without_rerun(
    job_harness, engines, monkeypatch, tmp_path  # noqa: F811
):
    first = job_harness.submit(operation_id="op-n", payload=NAUTILUS)
    assert job_harness.worker.run_once().status == "succeeded"
    assert engines == {"legacy": 0, "nautilus": 1}

    _rollback(monkeypatch, tmp_path)
    again = job_harness.submit(operation_id="op-n", payload=NAUTILUS)
    assert again.job_id == first.job_id
    job_harness.worker.run_once()  # nothing new is queued
    done = job_harness.get(first.job_id).json()
    assert done["status"] == "succeeded"
    assert _artifact(job_harness, done)["provenance"]["selection"]["backend"] == "nautilus"
    assert engines == {"legacy": 0, "nautilus": 1}
    assert job_harness.worker_submission_count == 1


def test_new_operation_on_a_rolled_back_capability_fails_closed(
    job_harness, engines, monkeypatch, tmp_path  # noqa: F811
):
    _rollback(monkeypatch, tmp_path)
    job = job_harness.submit(operation_id="op-new", payload=NAUTILUS)
    assert job_harness.worker.run_once().status == "failed"
    done = job_harness.get(job.job_id).json()
    assert done["error"]["type"] == "CutoverPolicyError"
    assert "rolled back" in done["error"]["message"]
    assert engines == {"legacy": 0, "nautilus": 0}


def test_same_operation_with_another_backend_is_a_conflict(job_harness, engines):  # noqa: F811
    job_harness.submit(operation_id="op-b")
    response = job_harness.submit(operation_id="op-b", payload=NAUTILUS, raw=True)
    assert response.status_code == 409
    assert job_harness.worker_submission_count == 1
