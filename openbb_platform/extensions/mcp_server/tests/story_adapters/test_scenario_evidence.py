"""Scenario vs do-nothing evidence: what-if, Brinson, analyst basket (#1351, HFP-P12).

Every call runs through FastAPI over the real engines (no seams: the tool is
pure). Expected values come from the hand derivations in
``fixtures/scenario_baskets_expected.json`` (plan.md section 3), never from
running the code under test.
"""

# pylint: disable=redefined-outer-name

import copy
import json
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_mcp_server.story_adapters import scenario_evidence
from openbb_mcp_server.story_adapters.attribution import compose_attribution_app
from pydantic import ValidationError

URL = "/api/v1/story/analytics/scenario_evidence"
FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "scenario_baskets_expected.json").read_text(
        encoding="utf-8"
    )
)
INPUTS, EXPECTED = FIXTURE["inputs"], FIXTURE["expected"]
SELL_ALL_ENERGY = FIXTURE["sell_all_energy"]
LOGGER = "openbb_mcp_server.story_adapters.scenario_evidence"
LEGACY = {
    "backend": "legacy",
    "source": "default",
    "consumer": "backtest.run",
    "capability": "run",
    "policy_sha256": "0" * 64,
}


@pytest.fixture
def client():
    """Attribution app with the scenario evidence route."""
    return TestClient(compose_attribution_app(FastAPI()))


def _post(client, body):
    response = client.post(URL, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _by_section(body):
    out: dict = {}
    for row in body["comparisons"]:
        out.setdefault(row["section"], {})[row["metric"]] = [
            row["baseline"],
            row["scenario"],
            row["delta"],
        ]
    return out


def _sections(body):
    return {s["section"]: s for s in body["sections"]}


def test_comparisons_equal_hand_derived_fixture(client):
    """T02: every metric of every section equals the hand derivation."""
    body = _post(client, INPUTS)
    assert body["status"] == EXPECTED["status"]
    assert body["blocks"] == []
    got = _by_section(body)
    assert set(got) == set(EXPECTED["comparisons"])
    for section, metrics in EXPECTED["comparisons"].items():
        assert set(got[section]) == set(metrics), section
        for metric, triple in metrics.items():
            assert got[section][metric] == pytest.approx(triple, abs=1e-12), (
                section,
                metric,
            )
    sections = _sections(body)
    assert sections["whatif"]["verdict"] == EXPECTED["whatif_verdict"]
    assert sections["attribution"]["benchmark"] == "SYN-BENCH"
    assert body["notes"] == []


def test_scenario_selling_a_whole_group_uses_zero_weight_convention(client):
    """Second hand derivation: a benchmark group the scenario no longer holds.

    Brinson-Fachler with w_p = 0, r_p = r_b for energy: no block, a note, and
    the effects of plan section 3 (exact fractions of 17).
    """
    case = SELL_ALL_ENERGY
    body = _post(client, _mutated(trades=INPUTS["trades"] + case["extra_trades"]))
    assert body["status"] == "complete"
    assert body["blocks"] == []
    assert body["notes"] == case["notes"]
    sections = _sections(body)
    assert sections["attribution"]["status"] == "ok"
    assert sections["attribution"]["notes"] == case["notes"]
    assert sections["whatif"]["notes"] == sections["analyst_basket"]["notes"] == []
    assert sections["whatif"]["verdict"] == case["whatif_verdict"]
    got = _by_section(body)
    expected = {**EXPECTED["comparisons"], **case["comparisons"]}
    assert set(got) == set(expected)
    for section, metrics in expected.items():
        assert set(got[section]) == set(metrics), section
        for metric, triple in metrics.items():
            assert got[section][metric] == pytest.approx(triple, abs=1e-9), (
                section,
                metric,
            )


def test_existing_brinson_tool_agrees_with_the_zero_weight_convention(client):
    """The #2315 tool, fed the hand groups (energy w_p 0, r_p = r_b), agrees."""
    groups = [
        {"group": "tech", "w_p": 10 / 17, "w_b": 0.4, "r_p": 0.09, "r_b": 0.08},
        {"group": "energy", "w_p": 0.0, "w_b": 0.2, "r_p": -0.02, "r_b": -0.02},
        {"group": "bonds", "w_p": 7 / 17, "w_b": 0.4, "r_p": 0.02, "r_b": 0.01},
    ]
    brinson = client.post(
        "/api/v1/story/analytics/brinson", json={"groups": groups}
    ).json()
    scen = SELL_ALL_ENERGY["comparisons"]["attribution"]
    for name in ("active_return", "allocation", "selection", "interaction"):
        assert brinson[name] == pytest.approx(scen[name][1], abs=1e-9), name


def test_baseline_zero_weight_group_is_a_note_not_a_block(client):
    """A baseline that holds no energy: note ``baseline_group:energy``.

    Hand derivation: baseline tech .60 @ .12, energy 0 (r_p = r_b = -.02),
    bonds .40 @ .02; R_p = .08, R_b = .032. Allocation .0096 + .0104 + 0 =
    .02; selection .016 + 0 + .004 = .02; interaction .008 + 0 + 0 = .008;
    active .048. The scenario buys SYN-CCC through its 0-weight holding.
    """
    body = _post(
        client,
        _mutated(
            holdings=[
                {"symbol": "SYN-AAA", "weight": 0.6, "group": "tech"},
                {"symbol": "SYN-CCC", "weight": 0.0, "group": "energy"},
                {"symbol": "SYN-DDD", "weight": 0.4, "group": "bonds"},
            ],
            trades=[{"symbol": "SYN-CCC", "delta_shares": 250}],
        ),
    )
    assert body["status"] == "complete", body["blocks"]
    note = {"code": "zero_weight_group", "subject": "baseline_group:energy"}
    assert body["notes"] == [note]
    assert _sections(body)["attribution"]["notes"] == [note]
    baseline = {k: v[0] for k, v in _by_section(body)["attribution"].items()}
    assert baseline == pytest.approx(
        {
            "active_return": 0.048,
            "allocation": 0.02,
            "selection": 0.02,
            "interaction": 0.008,
        },
        abs=1e-9,
    )


def test_every_section_keeps_do_nothing_baseline(client):
    """The baseline is the current holdings with no trades."""
    body = _post(client, INPUTS)
    assert {r["section"] for r in body["comparisons"]} == set(
        scenario_evidence.get_args(scenario_evidence.SectionName)
    )
    assert all(r["baseline"] is not None for r in body["comparisons"])
    weights = _by_section(body)["whatif"]
    for holding in INPUTS["holdings"]:
        assert weights[f"weight:{holding['symbol']}"][0] == pytest.approx(
            holding["weight"], abs=1e-12
        )


def test_existing_whatif_and_brinson_tools_match_the_same_fixture(client):
    """The existing #2315 tools agree with the same hand derivation."""
    whatif = client.post(
        "/api/v1/story/analytics/whatif_diff",
        json={
            "basket": [
                {"symbol": h["symbol"], "weight": h["weight"]}
                for h in INPUTS["holdings"]
            ],
            "prices": INPUTS["prices"],
            "trades": INPUTS["trades"],
        },
    ).json()
    assert whatif["hhi_before"] == pytest.approx(0.345, abs=1e-12)
    assert whatif["hhi_after"] == pytest.approx(0.27, abs=1e-12)
    assert whatif["verdict"] == "diversified"
    # Scenario groups by hand: tech .50 @ .09, energy .15 @ -.04, bonds .35 @ .02.
    groups = [
        {"group": "tech", "w_p": 0.5, "w_b": 0.4, "r_p": 0.09, "r_b": 0.08},
        {"group": "energy", "w_p": 0.15, "w_b": 0.2, "r_p": -0.04, "r_b": -0.02},
        {"group": "bonds", "w_p": 0.35, "w_b": 0.4, "r_p": 0.02, "r_b": 0.01},
    ]
    brinson = client.post(
        "/api/v1/story/analytics/brinson", json={"groups": groups}
    ).json()
    scen = EXPECTED["comparisons"]["attribution"]
    for name in ("active_return", "allocation", "selection", "interaction"):
        assert brinson[name] == pytest.approx(scen[name][1], abs=1e-12), name


def _mutated(**changes):
    body = copy.deepcopy(INPUTS)
    for key, value in changes.items():
        body[key] = value
    return body


def _source(section, **changes):
    body = copy.deepcopy(INPUTS)
    for src in body["sources"]:
        if src["section"] == section:
            src.update(changes)
    return body


def _sell_everything():
    return _mutated(
        trades=[
            {"symbol": "SYN-AAA", "delta_shares": -500},
            {"symbol": "SYN-BBB", "delta_shares": -500},
            {"symbol": "SYN-CCC", "delta_shares": -375},
            {"symbol": "SYN-DDD", "delta_shares": -500},
        ]
    )


def _benchmark(groups):
    return _mutated(benchmark={"name": "SYN-BENCH", "groups": groups})


def _basket(rows):
    return _mutated(analyst_basket=[{"symbol": s, "weight": w} for s, w in rows])


def _missing_return():
    body = copy.deepcopy(INPUTS)
    body["symbol_returns"] = [
        r for r in body["symbol_returns"] if r["symbol"] != "SYN-BBB"
    ]
    return body


def _missing_price():
    body = copy.deepcopy(INPUTS)
    del body["prices"]["SYN-CCC"]
    return body


def _simulation(selection):
    body = copy.deepcopy(INPUTS)
    src = {
        "section": "analyst_basket",
        "source": "backtest:basket",
        "kind": "simulation",
        "mode": "synthetic",
        "provider": "synthetic",
        "as_of": "2026-10-30",
    }
    if selection is not None:
        src["backend_selection"] = selection
    body["sources"].append(src)
    return body


BLOCKING = {
    "missing_price": (
        _missing_price(),
        {
            "whatif": [("fixture_gap", "price:SYN-CCC")],
            "attribution": [("upstream_blocked", "whatif")],
        },
    ),
    "missing_benchmark": (
        _mutated(benchmark=None),
        {"attribution": [("fixture_gap", "benchmark")]},
    ),
    "missing_return": (
        _missing_return(),
        {"attribution": [("fixture_gap", "return:SYN-BBB")]},
    ),
    "scenario_sells_everything": (
        _sell_everything(),
        {"attribution": [("fixture_gap", "scenario_portfolio")]},
    ),
    "held_group_not_in_benchmark": (
        _benchmark(
            [
                {"group": "tech", "weight": 0.4, "period_return": 0.08},
                {"group": "energy", "weight": 0.6, "period_return": -0.02},
            ]
        ),
        {"attribution": [("fixture_gap", "benchmark_group:bonds")]},
    ),
    "duplicate_symbol_return": (
        _mutated(
            symbol_returns=INPUTS["symbol_returns"]
            + [{"symbol": "SYN-AAA", "period_return": 0.12}]
        ),
        {"attribution": [("fixture_gap", "return:SYN-AAA")]},
    ),
    "duplicate_benchmark_group": (
        _benchmark(
            [
                {"group": "tech", "weight": 0.4, "period_return": 0.08},
                {"group": "energy", "weight": 0.2, "period_return": -0.02},
                {"group": "bonds", "weight": 0.2, "period_return": 0.01},
                {"group": "bonds", "weight": 0.2, "period_return": 0.01},
            ]
        ),
        {"attribution": [("fixture_gap", "benchmark_groups")]},
    ),
    "benchmark_weights_not_one": (
        _benchmark(
            [
                {"group": "tech", "weight": 0.5, "period_return": 0.08},
                {"group": "energy", "weight": 0.2, "period_return": -0.02},
                {"group": "bonds", "weight": 0.4, "period_return": 0.01},
            ]
        ),
        {"attribution": [("fixture_gap", "benchmark_weights")]},
    ),
    "basket_weights_not_one": (
        _basket(
            [
                ("SYN-ETF-A", 0.4),
                ("SYN-ETF-B", 0.2),
                ("SYN-ETF-C", 0.2),
                ("SYN-ETF-D", 0.1),
                ("SYN-ETF-E", 0.2),
            ]
        ),
        {"analyst_basket": [("fixture_gap", "basket_weights")]},
    ),
    "duplicate_basket_symbol": (
        _basket(
            [
                ("SYN-ETF-A", 0.4),
                ("SYN-ETF-B", 0.2),
                ("SYN-ETF-C", 0.2),
                ("SYN-ETF-D", 0.1),
                ("SYN-ETF-D", 0.1),
            ]
        ),
        {"analyst_basket": [("fixture_gap", "basket_weights")]},
    ),
    "yfinance_provider": (
        _source("whatif", provider="yfinance"),
        {
            "whatif": [("provider_mismatch", "prices:yfinance")],
            "attribution": [("upstream_blocked", "whatif")],
        },
    ),
    "mixed_modes": (
        _source("analyst_basket", mode="live"),
        {"analyst_basket": [("mixed_modes", "basket")]},
    ),
    "mismatched_as_of": (
        _source("analyst_basket", as_of="2026-10-29"),
        {"analyst_basket": [("mismatched_as_of", "basket")]},
    ),
    "as_of_unknown": (
        _source("analyst_basket", as_of=None),
        {"analyst_basket": [("as_of_unknown", "basket")]},
    ),
    "no_sources": (
        _mutated(
            sources=[s for s in INPUTS["sources"] if s["section"] != "analyst_basket"]
        ),
        {"analyst_basket": [("fixture_gap", "sources")]},
    ),
    "empty_analyst_basket": (
        _mutated(analyst_basket=[]),
        {"analyst_basket": [("fixture_gap", "analyst_basket")]},
    ),
    "simulation_without_backend": (
        _simulation(None),
        {"analyst_basket": [("backend_selection_missing", "backtest:basket")]},
    ),
    "simulation_on_nautilus": (
        _simulation({**LEGACY, "backend": "nautilus", "source": "param"}),
        {"analyst_basket": [("backend_not_qualified", "backtest:basket:nautilus")]},
    ),
}


CHANGES_WHATIF = {"scenario_sells_everything"}


@pytest.mark.parametrize("case", sorted(BLOCKING))
def test_gap_or_mismatch_blocks_only_the_affected_section(client, case):
    """T03: blocked sections show codes and no values; the rest still compute."""
    body_in, expected = BLOCKING[case]
    body = _post(client, body_in)
    sections = _sections(body)
    assert body["status"] == "partial"
    got_sections = _by_section(body)
    for name, section in sections.items():
        codes = [(b["code"], b["subject"]) for b in section["blocks"]]
        assert codes == expected.get(name, []), name
        if name in expected:
            assert section["status"] == "blocked"
            assert name not in got_sections
        else:
            assert section["status"] == "ok"
            if case in CHANGES_WHATIF and name == "whatif":
                continue  # the extra trade changes the scenario itself
            for metric, triple in EXPECTED["comparisons"][name].items():
                assert got_sections[name][metric] == pytest.approx(triple, abs=1e-12)
    flat = [(b["code"], b["subject"]) for b in body["blocks"]]
    assert flat == [
        c for name in sorted(expected, key=list(sections).index) for c in expected[name]
    ]
    assert {b["code"] for b in body["blocks"]} <= set(scenario_evidence.BLOCK_CODES)
    assert body["notes"] == []


@pytest.mark.parametrize(
    "holdings",
    [
        pytest.param(
            [
                {**h, "weight": 0.2} if h["symbol"] == "SYN-DDD" else h
                for h in INPUTS["holdings"]
            ],
            id="sum_not_one",
        ),
        pytest.param(
            [h for h in INPUTS["holdings"] if h["symbol"] != "SYN-BBB"]
            + [{"symbol": "SYN-AAA", "weight": 0.25, "group": "tech"}],
            id="duplicate_symbol",
        ),
    ],
)
def test_holdings_must_be_a_portfolio(client, holdings):
    """Holdings are the one do-nothing baseline: never renormalized."""
    body = _post(client, _mutated(holdings=holdings))
    assert body["status"] == "blocked"
    assert body["comparisons"] == []
    codes = {
        name: [(b["code"], b["subject"]) for b in section["blocks"]]
        for name, section in _sections(body).items()
    }
    assert codes == {
        "whatif": [("fixture_gap", "holdings_weights")],
        "attribution": [("upstream_blocked", "whatif")],
        "analyst_basket": [("fixture_gap", "holdings_weights")],
    }


def test_whatif_and_analyst_basket_share_the_do_nothing_baseline(client):
    """Both sections' baseline concentration is the same holdings' HHI."""
    got = _by_section(_post(client, INPUTS))
    assert got["whatif"]["hhi"][0] == pytest.approx(
        got["analyst_basket"]["hhi"][0], abs=1e-12
    )


def test_legacy_backend_selection_is_recorded_not_blocked(client):
    """A simulation source with the #1358 legacy default stays visible."""
    body = _post(client, _simulation(LEGACY))
    assert body["status"] == "complete"
    basket = _sections(body)["analyst_basket"]
    recorded = [s for s in basket["sources"] if s["kind"] == "simulation"]
    assert recorded[0]["backend_selection"]["backend"] == "legacy"
    assert recorded[0]["backend_selection"]["policy_sha256"] == "0" * 64


def test_live_mode_accepts_fmp_cached_and_rejects_synthetic(client):
    """Approved live providers are fmp_cached and sec only."""
    body = copy.deepcopy(INPUTS)
    body["mode"] = "live"
    for src in body["sources"]:
        src["mode"] = "live"
        src["provider"] = "fmp_cached"
    assert _post(client, body)["status"] == "complete"
    body["sources"][0]["provider"] = "synthetic"
    out = _post(client, body)
    assert out["status"] == "partial"
    assert out["blocks"][0] == {
        "code": "provider_mismatch",
        "subject": "prices:synthetic",
    }


def test_all_sections_blocked_is_blocked_and_loud(client, caplog):
    """Loud empties (Testing Rule 3): a blocked run logs a WARNING."""
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        body = _post(client, _mutated(sources=[]))
    assert body["status"] == "blocked"
    assert body["comparisons"] == []
    warnings = [
        r
        for r in caplog.records
        if "scenario evidence blocked 3 of 3" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].getMessage().endswith(": fixture_gap=3, upstream_blocked=1")


def test_blocked_warning_logs_codes_and_counts_only(client, caplog):
    """The WARNING never names subjects (tickers, sources)."""
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _post(client, _missing_price())
    messages = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert messages == [
        "scenario evidence blocked 2 of 3 sections: "
        "fixture_gap=1, upstream_blocked=1"
    ]
    assert "SYN-" not in messages[0]


def test_complete_run_logs_no_warning(client, caplog):
    """A complete run is quiet."""
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _post(client, INPUTS)
    assert not [r for r in caplog.records if r.name == LOGGER]


def test_block_vocabulary_is_closed():
    """Unknown codes are rejected by the schema."""
    with pytest.raises(ValidationError):
        scenario_evidence.Block(code="made_up", subject="x")
    assert len(scenario_evidence.BLOCK_CODES) == 8
    with pytest.raises(ValidationError):
        scenario_evidence.Note(code="fixture_gap", subject="x")
    assert scenario_evidence.NOTE_CODES == ("zero_weight_group",)


def test_invalid_inputs_are_422(client):
    """Unknown fields and a short trade are named 422s."""
    assert client.post(URL, json=_mutated(extra=1)).status_code == 422
    short = _mutated(trades=[{"symbol": "SYN-AAA", "delta_shares": -501}])
    response = client.post(URL, json=short)
    assert response.status_code == 422
    assert "short" in response.text
