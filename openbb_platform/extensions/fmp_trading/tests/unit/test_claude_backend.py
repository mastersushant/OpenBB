"""#136: ClaudeAgentBackend real tool-use turn (fake client, no network)."""

from __future__ import annotations

import sys
from types import SimpleNamespace as NS

import pytest
from openbb_fmp_trading.agent.backend import (
    PRE_OPEN_CAPS,
    ClaudeAgentBackend,
    enforce_token_caps,
)
from openbb_fmp_trading.agent.errors import AgentUnavailable
from openbb_fmp_trading.agent.tool_registry import ToolSchema

SECRET = "sk-ant-SECRET-VALUE"


def _tu(id_: str, name: str, **inp):
    return NS(type="tool_use", id=id_, name=name, input=inp)


def _resp(blocks, stop="tool_use", tin=100, tout=50, model="claude-opus-5-5"):
    return NS(
        id="msg_1",
        type="message",
        role="assistant",
        model=model,
        content=blocks,
        stop_reason=stop,
        usage=NS(
            input_tokens=tin,
            output_tokens=tout,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        ),
    )


class FakeClient:
    def __init__(self, *responses):
        self.calls: list[dict] = []
        self._responses = list(responses)
        self.messages = NS(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _tools(seen=None):
    def movers(**kw):
        (seen if seen is not None else []).append(kw)
        return {"movers": ["MSFT"]}

    mk = lambda n, d=None: ToolSchema(  # noqa: E731
        name=n, description=n, input_schema={"type": "object"}, dispatch=d
    )
    return [
        mk("get_movers", movers),
        mk("submit_daily_plan"),
        mk("submit_next_day_hints"),
    ]


def _run(client, **kw):
    backend = ClaudeAgentBackend(client=client)
    return backend.run_turn(
        system_prompt="sys",
        user_prompt="go",
        tools=_tools(kw.pop("seen", None)),
        required_final_tool="submit_daily_plan",
        **kw,
    )


def test_success_primary_extra_calls_and_usage():
    seen: list = []
    client = FakeClient(
        _resp([_tu("t1", "get_movers", n=3)], tin=100, tout=10),
        _resp(
            [
                _tu("t2", "submit_next_day_hints", hints=[]),
                _tu("t3", "submit_daily_plan", watchlist=["MSFT"]),
            ],
            tin=200,
            tout=40,
        ),
    )
    tc = _run(client, seen=seen)
    assert tc.name == "submit_daily_plan"
    assert tc.args == {"watchlist": ["MSFT"]}
    assert [c.name for c in tc.extra_calls] == ["submit_next_day_hints"]
    assert (tc.input_tokens, tc.output_tokens) == (300, 50)
    assert tc.tool_call_count == 2
    assert tc.model_id == "claude-opus-5-5"
    assert seen == [{"n": 3}]
    # second request carries the tool_result for the read-only call
    last_user = client.calls[1]["messages"][-1]
    assert last_user["role"] == "user"
    assert last_user["content"][0]["type"] == "tool_result"
    assert last_user["content"][0]["tool_use_id"] == "t1"
    # no sampling params, no forced tool_choice (400 on current models)
    assert "temperature" not in client.calls[0]
    assert client.calls[0]["tool_choice"] == {"type": "auto"}
    assert client.calls[0]["max_tokens"] == 4096


def test_model_id_configurable(monkeypatch):
    monkeypatch.setenv("OPENBB_FMP_TRADING_AGENT_MODEL", "claude-haiku-5-5")
    client = FakeClient(_resp([_tu("t", "submit_daily_plan")]))
    _run(client)
    assert client.calls[0]["model"] == "claude-haiku-5-5"
    client = FakeClient(_resp([_tu("t", "submit_daily_plan")]))
    ClaudeAgentBackend(client=client, model="claude-x").run_turn(
        "s", "u", _tools(), "submit_daily_plan"
    )
    assert client.calls[0]["model"] == "claude-x"


def test_missing_key_raises_unavailable(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    with pytest.raises(AgentUnavailable):
        ClaudeAgentBackend()


def test_missing_sdk_extra_raises_unavailable(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(AgentUnavailable) as ei:
        ClaudeAgentBackend()
    assert SECRET not in str(ei.value)


def test_sdk_error_maps_to_unavailable_without_secret():
    client = FakeClient(RuntimeError(f"boom {SECRET}"))
    with pytest.raises(AgentUnavailable) as ei:
        _run(client)
    assert SECRET not in str(ei.value)


def test_timeout_maps_to_unavailable():
    with pytest.raises(AgentUnavailable):
        _run(FakeClient(TimeoutError("slow")))


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_bad_stop_reason_is_unavailable(stop):
    with pytest.raises(AgentUnavailable):
        _run(FakeClient(_resp([], stop=stop)))


def test_never_submits_exhausts_iterations():
    texts = [_resp([NS(type="text", text="hi")], stop="end_turn") for _ in range(3)]
    with pytest.raises(AgentUnavailable):
        _run(FakeClient(*texts), max_iterations=3)


def test_over_cap_usage_falls_back_via_caps():
    client = FakeClient(
        _resp([_tu("t", "submit_daily_plan")], tin=PRE_OPEN_CAPS.max_input + 1)
    )
    tc = _run(client)
    with pytest.raises(AgentUnavailable):
        enforce_token_caps(tc, PRE_OPEN_CAPS)
