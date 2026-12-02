"""Golden evals for the intraday PreOpenAgentTurn (#1; turn work #136-#140, #181).

Data-driven recorded scenarios (``pre_open_scenarios.json``) replayed through
the real turn wrapper with a scripted backend. Offline and deterministic: no
LLM, no network. Plug a live backend in by implementing ``AgentBackend``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from openbb_fmp_trading.agent.backend import AgentUnavailable, ToolCall
from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn
from openbb_fmp_trading.models.config import DailyConfig, RiskConfig

DATA = json.loads(
    (Path(__file__).with_name("pre_open_scenarios.json")).read_text(encoding="utf-8")
)
AS_OF = datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc)


class ScriptedBackend:
    """Replays recorded replies; records each user prompt."""

    def __init__(self, steps):
        self._steps = list(steps)
        self.prompts: list[str] = []

    def run_turn(self, *_, user_prompt="", **__):
        self.prompts.append(user_prompt)
        step = self._steps.pop(0)
        if step["reply"] == "unavailable":
            raise AgentUnavailable("scripted outage")
        args = dict(DATA["good_plan"])
        if step["reply"] == "bad":
            args.pop("watchlist")
            args.pop("thesis")
        return ToolCall(
            name="submit_daily_plan",
            args=args,
            model_id="scripted",
            input_tokens=step.get("input_tokens", 1000),
            output_tokens=step.get("output_tokens", 200),
        )


@pytest.fixture(autouse=True)
def _no_state(monkeypatch):
    monkeypatch.setattr(
        "openbb_fmp_trading.core.state_store.load_last_watchlist",
        lambda scope="default": None,
    )
    monkeypatch.setattr(
        "openbb_fmp_trading.core.state_store.load_last_session_summary",
        lambda scope="default": None,
    )


def _run(steps):
    backend = ScriptedBackend(steps)
    turn = PreOpenAgentTurn(
        config=DailyConfig(
            default_watchlist=["SPY"],
            default_preset="trend_follow",
            default_risk=RiskConfig(),
            starting_equity=Decimal("100000"),
        ),
        backend=backend,
        bandwidth=MagicMock(),
        journal=MagicMock(),
    )
    return turn.run(as_of=AS_OF), backend


@pytest.mark.parametrize("scenario", DATA["scenarios"], ids=lambda s: s["id"])
def test_pre_open_golden(scenario):
    expect = scenario["expect"]
    plan, backend = _run(scenario["steps"])
    assert plan.is_deterministic_fallback is expect["fallback"]
    assert len(backend.prompts) == expect["backend_calls"]
    if "watchlist" in expect:
        assert plan.watchlist == expect["watchlist"]
    if "retry_prompt_mentions" in expect:
        assert expect["retry_prompt_mentions"] in backend.prompts[1]
        assert "submit_daily_plan" in backend.prompts[1]


def test_scripted_backend_consumes_every_step():
    """Guard against scenarios that script replies the turn never asks for."""
    for scenario in DATA["scenarios"]:
        _, backend = _run(scenario["steps"])
        assert not backend._steps, scenario["id"]  # pylint: disable=protected-access
