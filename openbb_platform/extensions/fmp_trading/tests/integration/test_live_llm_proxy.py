"""#136: opt-in live smoke of ClaudeAgentBackend against a configured endpoint.

Skipped unless ``OPENBB_FMP_TRADING_LIVE_LLM=1``. Point it at the local
LiteLLM proxy with ``OPENBB_FMP_TRADING_AGENT_BASE_URL`` and supply the proxy
key via ``ANTHROPIC_AUTH_TOKEN`` (or ``ANTHROPIC_API_KEY``). Never prints keys.
"""

from __future__ import annotations

import os
import time

import pytest
from openbb_fmp_trading.agent.backend import ClaudeAgentBackend
from openbb_fmp_trading.agent.tool_registry import ToolSchema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("OPENBB_FMP_TRADING_LIVE_LLM") != "1",
        reason="set OPENBB_FMP_TRADING_LIVE_LLM=1 to run the live LLM smoke test",
    ),
]


def test_live_turn_returns_required_final_tool(capsys):
    tool = ToolSchema(
        name="submit_ping",
        description="Submit the final answer.",
        input_schema={
            "type": "object",
            "properties": {"status": {"type": "string"}},
            "required": ["status"],
        },
        dispatch=None,
    )
    backend = ClaudeAgentBackend(timeout=120.0)
    start = time.monotonic()
    call = backend.run_turn(
        "You are a connectivity probe.",
        "Call submit_ping with status 'ok'.",
        [tool],
        "submit_ping",
        max_iterations=3,
        max_tokens=512,
    )
    latency = time.monotonic() - start
    with capsys.disabled():
        print(
            f"\nLIVE model={call.model_id} latency={latency:.2f}s "
            f"in={call.input_tokens} out={call.output_tokens}"
        )
    assert call.name == "submit_ping"
    assert isinstance(call.args.get("status"), str)
