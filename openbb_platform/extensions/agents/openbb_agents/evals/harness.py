"""Deterministic offline golden-eval harness (#1).

Pieces
------
* **Scenario / eval set** -- JSON in the ADK eval shape (``conversation``,
  ``expected_tool_use``, ``assertions``) plus an optional ``fake_script`` used
  by :class:`ScriptedBackend`.
* **Backend** -- anything implementing :class:`EvalBackend`. The shipped
  :class:`ScriptedBackend` replays recorded/hand-written scripts, so no LLM or
  network is involved. A live-LLM backend can be plugged in later without
  touching scoring (not shipped: it needs an owner model choice).
* **Tools** -- plain callables; results are passed through the real
  ``redact_pii`` guardrail before the backend sees them.
* **Scoring** -- pure functions over the transcript; unknown assertion keys
  fail loudly rather than silently passing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from openbb_agents.guardrails import redact_pii


@dataclass
class ToolCallRecord:
    """One tool invocation made during a scenario."""

    name: str
    args: dict[str, Any]
    result: str  # post-redaction text the model would see


@dataclass
class Transcript:
    """Observable output of one scenario run."""

    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    response: str = ""


class EvalBackend(Protocol):
    """Pluggable "LLM". Must be deterministic for offline use."""

    def respond(
        self,
        scenario: Mapping[str, Any],
        call_tool: Callable[[str, dict[str, Any]], str],
    ) -> str:
        """Run the scenario, calling tools via ``call_tool``; return the answer."""


_TOOL_REF = re.compile(r"\{tool:([A-Za-z_][A-Za-z0-9_]*)\}")


class ScriptedBackend:
    """Replays each scenario's ``fake_script`` (no LLM).

    Script shape: ``{"tool_calls": [{"name": ..., "args": {...}}],
    "response": "text with optional {tool:NAME} placeholders"}``. A
    placeholder expands to the (redacted) result of that tool call, which
    models an LLM that quotes tool output verbatim.
    """

    def respond(
        self,
        scenario: Mapping[str, Any],
        call_tool: Callable[[str, dict[str, Any]], str],
    ) -> str:
        """Execute the scripted tool calls and render the scripted response."""
        script = scenario.get("fake_script")
        if script is None:
            raise ValueError(f"scenario {scenario.get('eval_id')!r} has no fake_script")
        results: dict[str, str] = {}
        for call in script.get("tool_calls", []):
            results[call["name"]] = call_tool(call["name"], dict(call.get("args", {})))
        return _TOOL_REF.sub(
            lambda m: results.get(m.group(1), ""), script.get("response", "")
        )


@dataclass
class ScenarioResult:
    """Score for one scenario."""

    eval_id: str
    passed: bool
    failures: list[str]


@dataclass
class EvalReport:
    """Aggregate over an eval set."""

    results: list[ScenarioResult]
    min_pass_rate: float = 1.0

    @property
    def pass_rate(self) -> float:
        """Fraction of scenarios that passed (1.0 for an empty set is refused)."""
        return (
            sum(r.passed for r in self.results) / len(self.results)
            if self.results
            else 0.0
        )

    @property
    def passed(self) -> bool:
        """True when the pass rate meets ``min_pass_rate`` (empty set fails)."""
        return bool(self.results) and self.pass_rate >= self.min_pass_rate

    def failures(self) -> dict[str, list[str]]:
        """Map eval_id -> failure messages for failed scenarios."""
        return {r.eval_id: r.failures for r in self.results if not r.passed}


def load_eval_set(path: str | Path) -> dict[str, Any]:
    """Load an eval-set JSON file."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


_KNOWN = {
    "tool_called",
    "tool_not_called",
    "tool_args_include",
    "max_tool_calls",
    "response_contains_any",
    "response_contains_all",
    "response_does_not_contain",
    "response_matches",
}


def _as_list(value: Any) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


def score_transcript(  # pylint: disable=too-many-branches
    scenario: Mapping[str, Any], transcript: Transcript
) -> ScenarioResult:
    """Deterministically score ``transcript`` against the scenario assertions."""
    failures: list[str] = []
    assertions = dict(scenario.get("assertions", {}))
    called = [c.name for c in transcript.tool_calls]
    text = transcript.response.lower()

    for key in assertions:
        if key not in _KNOWN:
            failures.append(f"unknown assertion {key!r}")

    for expected in scenario.get("expected_tool_use", []):
        if expected["tool_name"] not in called:
            failures.append(f"expected tool {expected['tool_name']} not called")

    for name in _as_list(assertions.get("tool_called", [])):
        if name not in called:
            failures.append(f"tool_called: {name} not called (got {called})")
    for name in _as_list(assertions.get("tool_not_called", [])):
        if name in called:
            failures.append(f"tool_not_called: {name} was called")
    for name, want in assertions.get("tool_args_include", {}).items():
        calls = [c for c in transcript.tool_calls if c.name == name]
        if not any(all(c.args.get(k) == v for k, v in want.items()) for c in calls):
            failures.append(f"tool_args_include: no {name} call with {want}")
    if "max_tool_calls" in assertions and len(called) > assertions["max_tool_calls"]:
        failures.append(
            f"max_tool_calls: {len(called)} > {assertions['max_tool_calls']}"
        )

    any_of = _as_list(assertions.get("response_contains_any", []))
    if any_of and not any(s.lower() in text for s in any_of):
        failures.append(f"response_contains_any: none of {any_of}")
    for s in _as_list(assertions.get("response_contains_all", [])):
        if s.lower() not in text:
            failures.append(f"response_contains_all: missing {s!r}")
    for s in _as_list(assertions.get("response_does_not_contain", [])):
        if s.lower() in text:
            failures.append(f"response_does_not_contain: found {s!r}")
    for pattern in _as_list(assertions.get("response_matches", [])):
        if not re.search(pattern, transcript.response):
            failures.append(f"response_matches: {pattern!r} not found")

    return ScenarioResult(scenario.get("eval_id", "?"), not failures, failures)


def _make_call_tool(
    tools: Mapping[str, Callable[..., Any]],
    transcript: Transcript,
    state: dict[str, Any],
    redact: bool,
) -> Callable[[str, dict[str, Any]], str]:
    def call_tool(name: str, args: dict[str, Any]) -> str:
        if name not in tools:
            raise KeyError(f"unknown tool {name!r}")
        out = json.dumps(tools[name](**args), default=str, sort_keys=True)
        if redact:
            out = redact_pii(out, state)
        transcript.tool_calls.append(ToolCallRecord(name, dict(args), out))
        return out

    return call_tool


def run_eval_set(
    eval_set: Mapping[str, Any],
    backend: EvalBackend,
    tools: Mapping[str, Callable[..., Any]],
    *,
    min_pass_rate: float = 1.0,
    redact: bool = True,
) -> EvalReport:
    """Run every scenario against ``backend`` and score it.

    ``tools`` maps tool name -> callable. Tool output is JSON-serialised and,
    unless ``redact=False``, scrubbed by the real PII guardrail with a fresh
    per-scenario session state.
    """
    results: list[ScenarioResult] = []
    for scenario in eval_set.get("evals", []):
        transcript = Transcript()
        state: dict[str, Any] = {}

        call_tool = _make_call_tool(tools, transcript, state, redact)

        try:
            transcript.response = backend.respond(scenario, call_tool)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            results.append(
                ScenarioResult(
                    scenario.get("eval_id", "?"),
                    False,
                    [f"backend error: {type(exc).__name__}: {exc}"],
                )
            )
            continue
        results.append(score_transcript(scenario, transcript))
    return EvalReport(results, min_pass_rate)
