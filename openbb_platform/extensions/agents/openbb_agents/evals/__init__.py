"""Offline golden-eval harness for OpenBB agents (#1).

Deterministic, network-free: scenarios are JSON, the LLM is a pluggable
:class:`EvalBackend` (a scripted fake by default), tools are real or stubbed
callables fed with seeded synthetic data, and scoring is pure string/arg
assertions. See :mod:`openbb_agents.evals.harness`.
"""

from openbb_agents.evals.harness import (
    EvalBackend,
    EvalReport,
    ScenarioResult,
    ScriptedBackend,
    ToolCallRecord,
    Transcript,
    load_eval_set,
    run_eval_set,
    score_transcript,
)

__all__ = [
    "EvalBackend",
    "EvalReport",
    "ScenarioResult",
    "ScriptedBackend",
    "ToolCallRecord",
    "Transcript",
    "load_eval_set",
    "run_eval_set",
    "score_transcript",
]
