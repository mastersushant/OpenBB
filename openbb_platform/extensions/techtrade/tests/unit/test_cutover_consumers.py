"""Techtrade consumers are named for the backtest cutover policy (#1358).

``validate_plan`` must call backtest's ``validate`` inside the
``techtrade.validate_plan`` consumer scope, and ``tune`` must wrap its
``validate_plan`` call in the ``techtrade.tune`` scope (outermost wins), so
the reviewed policy (where Nautilus is ``unavailable`` for both) applies.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("openbb_backtest")

from openbb_backtest import cutover  # noqa: E402
from openbb_techtrade.tuning import tune_router  # noqa: E402
from openbb_techtrade.validation import backtest_bridge  # noqa: E402


# Load the sibling helpers by path: ``tests.unit`` is ambiguous when several
# extensions' suites run in one session.
_SPEC = importlib.util.spec_from_file_location(
    "techtrade_bridge_helpers_for_cutover",
    Path(__file__).with_name("test_backtest_bridge.py"),
)
_HELPERS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_HELPERS)
_FakeBacktestConfig = _HELPERS._FakeBacktestConfig
_plan = _HELPERS._plan


def test_validate_plan_runs_inside_its_consumer_scope(monkeypatch):
    seen: list[Any] = []

    async def _capture(**_kwargs):
        seen.append(cutover.current_consumer())
        return SimpleNamespace(results=SimpleNamespace(verdict="robust"))

    monkeypatch.setattr(
        backtest_bridge, "_require_backtest", lambda: (_FakeBacktestConfig, _capture)
    )
    asyncio.run(backtest_bridge.validate_plan(_plan()))
    assert seen == ["techtrade.validate_plan"]
    assert cutover.current_consumer() is None


def test_tune_keeps_its_consumer_through_validate_plan(monkeypatch):
    seen: list[Any] = []

    async def _capture(**_kwargs):
        seen.append(cutover.current_consumer())
        return SimpleNamespace(results=SimpleNamespace(verdict="robust"))

    monkeypatch.setattr(
        backtest_bridge, "_require_backtest", lambda: (_FakeBacktestConfig, _capture)
    )
    with backtest_bridge.consumer_scope(backtest_bridge.CONSUMER_TUNE):
        asyncio.run(backtest_bridge.validate_plan(_plan()))
    assert seen == ["techtrade.tune"]


def test_tune_wraps_validate_plan_in_the_tune_scope():
    """AST wiring guard (Rule 8): the validate_plan await sits in the scope."""
    tree = ast.parse(inspect.getsource(tune_router))
    found = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.With):
            continue
        scoped = any(
            isinstance(item.context_expr, ast.Call)
            and getattr(item.context_expr.func, "id", "") == "consumer_scope"
            and [getattr(a, "id", None) for a in item.context_expr.args]
            == ["CONSUMER_TUNE"]
            for item in node.items
        )
        calls = [
            n
            for n in ast.walk(node)
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "validate_plan"
        ]
        found = found or (scoped and bool(calls))
    assert found, "tune must call validate_plan inside consumer_scope(CONSUMER_TUNE)"


def test_techtrade_consumers_are_in_the_policy_and_refuse_nautilus():
    for consumer in (backtest_bridge.CONSUMER_VALIDATE_PLAN, backtest_bridge.CONSUMER_TUNE):
        sel = cutover.decide(consumer, "validate", None, "default")
        assert sel.backend == "legacy"
        with pytest.raises(Exception) as err:
            cutover.decide(consumer, "validate", "nautilus", "config")
        assert getattr(err.value, "reason", None) == "capability_unavailable"
