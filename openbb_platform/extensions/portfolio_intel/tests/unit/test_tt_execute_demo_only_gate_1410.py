"""TechTrade execute endpoints are gated under ``PI_DEMO_MODE=only`` (#1410).

``POST /tt/execute/{approve-plan,write-batch,cancel}`` can open the operator
paper engine / broker audit store. In demo-only mode each must refuse with an
explicit ``forbidden`` state (HTTP 403, ``X-PI-Data-State: forbidden``) and
never reach an engine, broker or audit-store factory. The control tests prove
the recording seams are reached when demo-only is off.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

from fastapi.testclient import TestClient  # noqa: E402
from openbb_portfolio_intel.widget_backend.main import app  # noqa: E402
from openbb_techtrade.execution import broker_adapter, paper_engine  # noqa: E402

_client = TestClient(app, raise_server_exceptions=False)
_ORDER = str(uuid.uuid4())

#: (method, url, json body) for every endpoint that can open the paper engine.
ENDPOINTS = (
    ("POST", "/tt/execute/write-batch?verdict=PASS&confirm=yes", None),
    ("POST", f"/tt/execute/cancel?order_uuid={_ORDER}&confirm=yes", None),
    (
        "POST",
        f"/tt/execute/approve-plan?approval_request_id={uuid.uuid4()}",
        {"symbol": "AAPL"},
    ),
)


@pytest.fixture(name="seams")
def _seams(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> list[str]:
    """Record every engine / broker / audit-store factory call and fail it."""
    calls: list[str] = []

    def _recorder(name: str) -> Any:
        def _call(*_a: object, **_k: object) -> Any:
            calls.append(name)
            raise RuntimeError(f"blocked: {name}")

        return _call

    monkeypatch.setattr(
        paper_engine, "get_default_engine", _recorder("get_default_engine")
    )
    monkeypatch.setattr(
        broker_adapter,
        "get_default_broker_adapter",
        _recorder("get_default_broker_adapter"),
    )
    monkeypatch.setattr(
        broker_adapter,
        "get_default_paper_broker_id",
        _recorder("get_default_paper_broker_id"),
    )
    monkeypatch.setattr(
        broker_adapter,
        "SqliteExecutionAuditStore",
        _recorder("SqliteExecutionAuditStore"),
    )
    monkeypatch.setenv("PI_PAPER_DB", str(tmp_path / "paper.db"))
    monkeypatch.setenv("PI_T5_BROKER_MODE", "paper")
    monkeypatch.setenv("PI_ALLOW_T5_EXECUTE", "true")
    return calls


@pytest.mark.parametrize(("method", "url", "body"), ENDPOINTS)
def test_demo_only_refuses_and_opens_no_engine(
    method: str,
    url: str,
    body: dict | None,
    seams: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Demo-only returns an explicit forbidden state and touches no engine."""
    monkeypatch.setenv("PI_DEMO_MODE", "only")
    response = _client.request(method, url, json=body)
    assert response.status_code == 403, url
    assert "PI_DEMO_MODE=only" in response.json()["detail"]
    assert response.headers["X-PI-Data-State"] == "forbidden"
    assert not seams, f"{url} reached {seams}"


@pytest.mark.parametrize(("method", "url", "body"), ENDPOINTS)
def test_control_without_demo_only_reaches_the_factory(
    method: str,
    url: str,
    body: dict | None,
    seams: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside demo-only the seam is reached, so the gate test is not vacuous."""
    monkeypatch.setenv("PI_DEMO_MODE", "fallback")
    _client.request(method, url, json=body)
    assert seams, f"{url} never reached a factory; control is vacuous"
