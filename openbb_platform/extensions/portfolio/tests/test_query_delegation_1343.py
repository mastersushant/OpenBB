"""Workspace ``/query`` delegation gate in the HFP profile (#1343 T01).

Synthetic requests only; no model is ever reached. The fake ``AsyncOpenAI``
and the patched body reader record any attempt to build a model client or
read the request body, so the tests prove the 503 happens before both.
"""

from __future__ import annotations

import ast
import inspect
import logging
from pathlib import Path

import openai
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_portfolio import copilot, query_delegation
from openbb_portfolio.query_delegation import PROFILE_ENV, decide

SENTINEL_PROMPT = "SENTINEL-PROMPT-1343-do-not-log"


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(copilot.router)
    return app


@pytest.fixture
def tripwires(monkeypatch):
    """Record any model-client construction or body read."""
    calls: list[str] = []

    class _NoClient:  # pylint: disable=too-few-public-methods
        def __init__(self, *args, **kwargs):
            calls.append("model_client")
            raise AssertionError("model client built")

    async def _no_body(_request):
        calls.append("body_read")
        raise AssertionError("body read")

    monkeypatch.setattr(openai, "AsyncOpenAI", _NoClient)
    monkeypatch.setattr(copilot, "_read_body", _no_body)
    return calls


def _body() -> dict:
    return {
        "messages": [{"role": "human", "content": SENTINEL_PROMPT}],
        "widgets": {"primary": []},
    }


@pytest.mark.parametrize(
    ("env", "profile", "enabled", "reason"),
    [
        ({}, "legacy", True, None),
        ({PROFILE_ENV: ""}, "legacy", True, None),
        ({PROFILE_ENV: "legacy"}, "legacy", True, None),
        ({PROFILE_ENV: "hfp"}, "hfp", False, "hermes_adapter_unqualified"),
        ({PROFILE_ENV: " HFP "}, "hfp", False, "hermes_adapter_unqualified"),
        ({PROFILE_ENV: "hermes"}, "unknown", False, "profile_unknown"),
        ({PROFILE_ENV: "qualified"}, "unknown", False, "profile_unknown"),
    ],
)
def test_decide_profiles(env, profile, enabled, reason):
    decision = decide(env)
    assert (decision.profile, decision.enabled, decision.reason) == (
        profile,
        enabled,
        reason,
    )
    if not enabled:
        assert decision.code == "query_delegation_disabled"


@pytest.mark.parametrize("value", ["hfp", "bogus"])
def test_query_503_before_body_or_model(monkeypatch, tripwires, caplog, value):
    monkeypatch.setenv(PROFILE_ENV, value)
    with caplog.at_level(logging.DEBUG):
        resp = TestClient(_app()).post("/query", json=_body())
    assert resp.status_code == 503
    body = resp.json()
    assert body["error"] == "query_delegation_disabled"
    assert set(body) == {"error", "reason", "profile"}
    assert tripwires == []
    warnings = [
        r for r in caplog.records if "workspace query refused" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "query_delegation_disabled" in warnings[0].getMessage()
    for record in caplog.records:
        assert SENTINEL_PROMPT not in record.getMessage()
    assert SENTINEL_PROMPT not in resp.text


def test_agents_json_lists_no_agent_in_hfp(monkeypatch):
    monkeypatch.setenv(PROFILE_ENV, "hfp")
    assert TestClient(_app()).get("/agents.json").json() == {}


def test_legacy_profile_unchanged(monkeypatch):
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    body = TestClient(_app()).get("/agents.json").json()
    assert copilot.COPILOT_ID in body


def test_qualification_flag_is_a_reviewed_false_constant():
    """AST guard: the flag is a literal ``False`` and nothing assigns/reads env for it."""
    source = Path(inspect.getfile(query_delegation)).read_text(encoding="utf-8")
    tree = ast.parse(source)
    assigns = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "HERMES_DELEGATION_QUALIFIED"
    ]
    assert len(assigns) == 1
    value = assigns[0].value
    assert isinstance(value, ast.Constant) and value.value is False
    others = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AugAssign))
        and any(
            isinstance(t, ast.Name) and t.id == "HERMES_DELEGATION_QUALIFIED"
            for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
        )
    ]
    assert not others
    # The only env read in the module is the profile selector.
    env_keys = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"get", "getenv"}
        and node.args
        and isinstance(node.args[0], ast.Constant)
    }
    assert env_keys <= {"", PROFILE_ENV}
    # No other package module writes the flag.
    pkg = Path(inspect.getfile(query_delegation)).parent
    for path in pkg.rglob("*.py"):
        if path.name == "query_delegation.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "HERMES_DELEGATION_QUALIFIED" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    assert not (
                        isinstance(target, ast.Attribute)
                        and target.attr == "HERMES_DELEGATION_QUALIFIED"
                    ), f"{path.name} writes the qualification flag"


def test_query_gate_precedes_body_read_ast():
    """AST guard: ``decide()`` is the first statement path in ``query``."""
    tree = ast.parse(inspect.getsource(copilot.query))
    func = tree.body[0]
    assert isinstance(func, ast.AsyncFunctionDef)
    stmts = [s for s in func.body if not isinstance(s, ast.Expr)]
    first = stmts[0]
    assert isinstance(first, ast.Assign)
    assert isinstance(first.value, ast.Call) and getattr(
        first.value.func, "id", ""
    ) == ("decide")
