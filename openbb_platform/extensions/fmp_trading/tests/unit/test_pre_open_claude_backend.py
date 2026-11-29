"""#137: PreOpenAgentTurn end-to-end through ClaudeAgentBackend (fake client)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest
from openbb_fmp_trading.agent.backend import ClaudeAgentBackend
from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn
from openbb_fmp_trading.models.config import DailyConfig, RiskConfig

AS_OF = datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc)
GOOD = {
    "as_of": "2026-07-13T13:30:00+00:00",
    "date": "2026-07-13",
    "watchlist": ["MSFT", "AAPL"],
    "preset": "intraday_momentum",
    "alerts": [],
    "session_risk": {},
    "thesis": "Momentum after earnings.",
    "agent_backend": "claude",
}
BAD = {k: v for k, v in GOOD.items() if k not in ("watchlist", "thesis")}


def _resp(blocks, stop="tool_use", tin=1200, tout=300):
    return NS(
        id="msg_1",
        type="message",
        role="assistant",
        model="claude-opus-5-5",
        content=blocks,
        stop_reason=stop,
        usage=NS(
            input_tokens=tin,
            output_tokens=tout,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        ),
    )


def _submit(args, id_="tu_1"):
    return _resp([NS(type="tool_use", id=id_, name="submit_daily_plan", input=args)])


class FakeClient:
    def __init__(self, *responses):
        self.calls: list[dict] = []
        self._responses = list(responses)
        self.messages = NS(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    monkeypatch.setattr(
        "openbb_fmp_trading.core.state_store.load_last_watchlist",
        lambda scope="default": None,
    )
    monkeypatch.setattr(
        "openbb_fmp_trading.core.state_store.load_last_session_summary",
        lambda scope="default": None,
    )


def _turn(client):
    journal = MagicMock()
    cfg = DailyConfig(
        default_watchlist=["SPY"],
        default_preset="trend_follow",
        default_risk=RiskConfig(),
        starting_equity=Decimal("100000"),
    )
    turn = PreOpenAgentTurn(
        config=cfg,
        backend=ClaudeAgentBackend(client=client),
        bandwidth=MagicMock(),
        journal=journal,
    )
    return turn, journal


def _commit(journal):
    return [
        c.args[0]
        for c in journal.write.call_args_list
        if type(c.args[0]).__name__ == "DailyPlanCommittedEvent"
    ][-1]


def test_success_through_real_backend():
    client = FakeClient(_submit(GOOD))
    turn, journal = _turn(client)
    plan = turn.run(as_of=AS_OF)
    assert plan.is_deterministic_fallback is False
    assert plan.watchlist == ["MSFT", "AAPL"]
    assert len(client.calls) == 1
    names = {t["name"] for t in client.calls[0]["tools"]}
    assert "submit_daily_plan" in names
    ev = _commit(journal)
    assert ev.payload["model_id"] == "claude-opus-5-5"
    assert ev.session_id.startswith("s20260713")


def test_invalid_then_valid_retries_once_with_feedback():
    client = FakeClient(_submit(BAD), _submit(GOOD, "tu_2"))
    turn, _ = _turn(client)
    plan = turn.run(as_of=AS_OF)
    assert plan.is_deterministic_fallback is False
    assert len(client.calls) == 2
    retry_prompt = client.calls[1]["messages"][0]["content"]
    assert "watchlist" in retry_prompt  # names the failing field
    assert "submit_daily_plan" in retry_prompt


def test_invalid_twice_falls_back_after_single_retry():
    client = FakeClient(_submit(BAD), _submit(BAD, "tu_2"))
    turn, _ = _turn(client)
    plan = turn.run(as_of=AS_OF)
    assert plan.is_deterministic_fallback is True
    assert plan.agent_backend == "none"
    assert len(client.calls) == 2


def test_over_cap_falls_back_without_retry():
    client = FakeClient(
        _resp(
            [NS(type="tool_use", id="t", name="submit_daily_plan", input=GOOD)],
            tin=60_000,
        )
    )
    turn, _ = _turn(client)
    plan = turn.run(as_of=AS_OF)
    assert plan.is_deterministic_fallback is True
    assert len(client.calls) == 1


def test_refusal_falls_back_without_retry():
    client = FakeClient(_resp([], stop="refusal"))
    turn, _ = _turn(client)
    plan = turn.run(as_of=AS_OF)
    assert plan.is_deterministic_fallback is True
    assert len(client.calls) == 1
