"""#140: per-turn token caps (pre-open 50k in/2k out, post-close 30k in/4k out)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from openbb_fmp_trading.agent.backend import (
    POST_CLOSE_CAPS,
    PRE_OPEN_CAPS,
    ToolCall,
    enforce_token_caps,
)
from openbb_fmp_trading.agent.errors import AgentUnavailable
from openbb_fmp_trading.agent.post_close import PostCloseAgentTurn
from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn
from openbb_fmp_trading.models.config import DailyConfig, RiskConfig

AS_OF = datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc)
PLAN_ARGS = {
    "as_of": "2026-07-13T13:30:00+00:00",
    "date": "2026-07-13",
    "watchlist": ["MSFT"],
    "preset": "intraday_momentum",
    "alerts": [],
    "session_risk": {},
    "thesis": "t",
    "agent_backend": "claude",
}


class FakeBackend:
    """Fake LLM that reports configured usage and records max_tokens."""

    def __init__(self, tin: int, tout: int, args: dict) -> None:
        self.tin, self.tout, self.args = tin, tout, args
        self.max_tokens_seen: int | None = None

    def run_turn(self, **kw):
        self.max_tokens_seen = kw["max_tokens"]
        return ToolCall(
            name=kw["required_final_tool"],
            args=self.args,
            model_id="m",
            input_tokens=self.tin,
            output_tokens=self.tout,
        )


def _cfg() -> DailyConfig:
    return DailyConfig(
        default_watchlist=["SPY"],
        default_preset="trend_follow",
        default_risk=RiskConfig(),
        starting_equity=Decimal("100000"),
    )


def _pre(backend) -> PreOpenAgentTurn:
    return PreOpenAgentTurn(
        config=_cfg(), backend=backend, bandwidth=MagicMock(), journal=MagicMock()
    )


def test_cap_constants():
    assert (PRE_OPEN_CAPS.max_input, PRE_OPEN_CAPS.max_output) == (50_000, 2_000)
    assert (POST_CLOSE_CAPS.max_input, POST_CLOSE_CAPS.max_output) == (30_000, 4_000)


@pytest.mark.parametrize(
    "tin,tout,ok",
    [(50_000, 2_000, True), (50_001, 10, False), (10, 2_001, False)],
)
def test_enforce_boundaries(tin, tout, ok):
    call = ToolCall(name="x", args={}, input_tokens=tin, output_tokens=tout)
    if ok:
        assert enforce_token_caps(call, PRE_OPEN_CAPS) is call
    else:
        with pytest.raises(AgentUnavailable):
            enforce_token_caps(call, PRE_OPEN_CAPS)


def test_pre_open_passes_output_cap_to_backend():
    backend = FakeBackend(1000, 500, PLAN_ARGS)
    _pre(backend).run(as_of=AS_OF)
    assert backend.max_tokens_seen >= PRE_OPEN_CAPS.max_output


def test_pre_open_within_caps_uses_llm():
    plan = _pre(FakeBackend(50_000, 2_000, PLAN_ARGS)).run(as_of=AS_OF)
    assert plan.agent_backend == "claude"


@pytest.mark.parametrize("tin,tout", [(50_001, 100), (100, 2_001)])
def test_pre_open_over_cap_falls_back(tin, tout):
    plan = _pre(FakeBackend(tin, tout, PLAN_ARGS)).run(as_of=AS_OF)
    assert plan.agent_backend != "claude"


def _post(backend) -> PostCloseAgentTurn:
    from openbb_fmp_trading.models.plan import DailyPlan

    plan = DailyPlan.model_validate(PLAN_ARGS | {"trading_date": "2026-07-13"})
    return PostCloseAgentTurn(
        config=_cfg(),
        backend=backend,
        bandwidth=MagicMock(),
        journal=MagicMock(),
        plan=plan,
    )


def _run_post(backend, monkeypatch):
    for name in (
        "save_last_watchlist",
        "save_last_plan",
        "save_last_session_summary",
    ):
        monkeypatch.setattr(
            f"openbb_fmp_trading.core.state_store.{name}", lambda *a, **kw: None
        )
    turn = _post(backend)
    # Narrator needs jinja2 (agent extra); a sentinel proves the fallback ran.
    monkeypatch.setattr(
        turn, "_deterministic_narrator", lambda *a, **k: "NARRATOR", raising=True
    )
    monkeypatch.setattr(turn, "_persist_state", lambda *a, **k: None)
    monkeypatch.setattr(turn, "_journal_commit", lambda *a, **k: None)
    return turn.run(
        session_id="s20260713",
        as_of=datetime(2026, 7, 13, 20, 15, tzinfo=timezone.utc),
    )


@pytest.mark.parametrize("tin,tout", [(30_001, 100), (100, 4_001)])
def test_post_close_over_cap_falls_back(tin, tout, monkeypatch):
    backend = FakeBackend(tin, tout, {"markdown": "x"})
    report = _run_post(backend, monkeypatch)
    assert report == "NARRATOR"
    assert backend.max_tokens_seen >= POST_CLOSE_CAPS.max_output


def test_pre_open_over_cap_turn_still_reconciles_usage():
    """#137: a cap breach must not under-count spend."""
    bandwidth = MagicMock()
    turn = PreOpenAgentTurn(
        config=_cfg(),
        backend=FakeBackend(50_001, 100, PLAN_ARGS),
        bandwidth=bandwidth,
        journal=MagicMock(),
    )
    plan = turn.run(as_of=AS_OF)
    assert plan.agent_backend != "claude"
    bandwidth.reconcile.assert_called_with(estimated=8000, actual=50_101)


def test_post_close_over_cap_turn_still_reconciles_usage(monkeypatch):
    backend = FakeBackend(30_001, 100, {"markdown": "x"})
    bandwidth = MagicMock()
    turn = _post(backend)
    turn.bandwidth = bandwidth
    monkeypatch.setattr(
        turn, "_deterministic_narrator", lambda *a, **k: "NARRATOR", raising=True
    )
    monkeypatch.setattr(turn, "_persist_state", lambda *a, **k: None)
    monkeypatch.setattr(turn, "_journal_commit", lambda *a, **k: None)
    turn.run(
        session_id="s20260713",
        as_of=datetime(2026, 7, 13, 20, 15, tzinfo=timezone.utc),
    )
    bandwidth.reconcile.assert_called_with(estimated=12000, actual=30_101)
