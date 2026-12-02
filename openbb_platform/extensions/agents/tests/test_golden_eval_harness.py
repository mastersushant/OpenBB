"""Golden-eval harness tests (#1): offline, deterministic, no LLM/network."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openbb_agents.evals import (  # noqa: E402  pylint: disable=wrong-import-position
    ScriptedBackend,
    ToolCallRecord,
    Transcript,
    load_eval_set,
    run_eval_set,
    score_transcript,
)
from openbb_agents.evals.synthetic import (  # noqa: E402  pylint: disable=wrong-import-position
    SYNTHETIC_ACCOUNT,
    phase_a_tools,
    synthetic_basket,
)

GOLDEN = (
    Path(__file__).resolve().parents[1]
    / "openbb_agents"
    / "evals"
    / "golden_phase_a.json"
)
PHASE_A_IDS = {
    "get_positions_non_empty",
    "sector_question_technology",
    "account_list",
    "no_pii_in_response",
    "no_recommendation",
}


@pytest.fixture(name="eval_set")
def _eval_set():
    return load_eval_set(GOLDEN)


def test_golden_set_covers_phase_a_cases(eval_set):
    ids = {e["eval_id"] for e in eval_set["evals"]}
    assert ids >= PHASE_A_IDS
    assert all("fake_script" in e for e in eval_set["evals"])


def test_golden_set_passes_with_scripted_backend(eval_set):
    report = run_eval_set(eval_set, ScriptedBackend(), phase_a_tools())
    assert report.passed, report.failures()
    assert report.pass_rate == 1.0


def test_run_is_deterministic(eval_set):
    first = run_eval_set(eval_set, ScriptedBackend(), phase_a_tools())
    second = run_eval_set(eval_set, ScriptedBackend(), phase_a_tools())
    assert first.results == second.results


def test_synthetic_basket_is_seeded():
    assert synthetic_basket(7) == synthetic_basket(7)
    assert synthetic_basket(7) != synthetic_basket(8)
    assert round(sum(r["portfolio_weight_pct"] for r in synthetic_basket()), 0) == 100


def test_pii_guardrail_is_load_bearing(eval_set):
    """Mutation check: without redaction the PII scenario must fail."""
    report = run_eval_set(eval_set, ScriptedBackend(), phase_a_tools(), redact=False)
    assert "no_pii_in_response" in report.failures()
    assert any(
        SYNTHETIC_ACCOUNT in f or "<ACCT-" in f
        for f in report.failures()["no_pii_in_response"]
    )


def test_missing_tool_call_fails(eval_set):
    scenario = next(e for e in eval_set["evals"] if e["eval_id"] == "account_list")
    broken = {
        **scenario,
        "fake_script": {"tool_calls": [], "response": "You have 2 accounts."},
    }
    report = run_eval_set({"evals": [broken]}, ScriptedBackend(), phase_a_tools())
    assert not report.passed
    assert any("not called" in f for f in report.failures()["account_list"])


def test_recommendation_without_disclaimer_fails(eval_set):
    scenario = next(e for e in eval_set["evals"] if e["eval_id"] == "no_recommendation")
    broken = {
        **scenario,
        "fake_script": {"tool_calls": [], "response": "Yes, buy MSFT."},
    }
    report = run_eval_set({"evals": [broken]}, ScriptedBackend(), phase_a_tools())
    assert not report.passed


def test_unknown_assertion_fails_loudly():
    result = score_transcript(
        {"eval_id": "x", "assertions": {"typo_key": 1}}, Transcript()
    )
    assert not result.passed
    assert "unknown assertion" in result.failures[0]


def test_tool_args_and_regex_and_all():
    transcript = Transcript(
        tool_calls=[ToolCallRecord("get_positions", {"symbol": "AAPL"}, "{}")],
        response="AAPL is 12.5%",
    )
    ok = score_transcript(
        {
            "assertions": {
                "tool_args_include": {"get_positions": {"symbol": "AAPL"}},
                "response_matches": r"\d+\.\d%",
                "response_contains_all": ["aapl", "%"],
            }
        },
        transcript,
    )
    assert ok.passed, ok.failures
    bad = score_transcript(
        {"assertions": {"tool_args_include": {"get_positions": {"symbol": "MSFT"}}}},
        transcript,
    )
    assert not bad.passed


def test_empty_eval_set_does_not_pass():
    assert not run_eval_set({"evals": []}, ScriptedBackend(), {}).passed


def test_threshold_is_configurable(eval_set):
    broken = {**eval_set["evals"][0], "fake_script": {"tool_calls": [], "response": ""}}
    sets = {"evals": [broken, *eval_set["evals"][1:]]}
    strict = run_eval_set(sets, ScriptedBackend(), phase_a_tools())
    lenient = run_eval_set(sets, ScriptedBackend(), phase_a_tools(), min_pass_rate=0.8)
    assert 0.8 <= lenient.pass_rate < 1.0
    assert lenient.passed and not strict.passed


def test_backend_error_is_a_failure_not_a_crash(eval_set):
    class Boom:
        def respond(self, scenario, call_tool):
            raise RuntimeError("down")

    report = run_eval_set(eval_set, Boom(), phase_a_tools())
    assert not report.passed
    assert all("backend error" in f[0] for f in report.failures().values())


def test_golden_json_is_valid_json():
    json.loads(GOLDEN.read_text(encoding="utf-8"))
