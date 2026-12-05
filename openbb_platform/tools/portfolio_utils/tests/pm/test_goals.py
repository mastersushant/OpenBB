"""Tests for goals, funding progress and Monte Carlo projections (#1504, AC-13).

Synthetic fixtures only. The publish target is an isolated SQLite sandbox
under ``tmp_path``; nothing here touches MySQL (the package conftest also
installs the DB guard).
"""

# ruff: noqa: D102, D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import logging
import math
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import config_store, owner_config
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.validate import validate
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import goals, projection
from portfolio_utils.pm.projection import CannotProject
from portfolio_utils.pm.widgets import GOAL_WIDGETS

TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
HOUSEHOLD = "synthetic-household"
SNAPSHOT = "2026-06-30"
AS_OF = "2026-07-01"
BROKERAGE = "Brokerage ****0001"
TEMPLATES = (
    Path(__file__).resolve().parents[5] / "deploy" / "docker" / "advisor-templates"
)

POSITIONS = [
    ("Brokerage (****0001)", "VTI", 10, 600.0),  # Retirement
    ("Brokerage (****0001)", "BND", 10, 400.0),  # Retirement
    ("Brokerage (****0001)", "AAPL", 2, 200.0),  # Home (no target date)
    ("Brokerage (****0001)", "FUNDX", 5, 0.0),  # Travel: value unknown
]


# -- pure projection ------------------------------------------------------------
def test_zero_volatility_equals_closed_form_checked_by_hand() -> None:
    # 1% a month: (1.01 ** 12 - 1) annual. By hand over 12 months:
    # 1000 * 1.01**12 = 1126.83 and 100 * (1.01**12 - 1) / 0.01 = 1268.25,
    # so the future value is 2395.08.
    annual = 1.01**12 - 1
    proj = projection.simulate(
        present=1000.0,
        monthly_contribution=100.0,
        annual_return=annual,
        annual_volatility=0.0,
        months=12,
        target=2395.0,
    )
    for p in (10, 50, 90):
        assert proj.bands[p][-1] == pytest.approx(2395.08, abs=0.01)
    assert projection.future_value(1000.0, 100.0, annual, 12) == pytest.approx(
        2395.08, abs=0.01
    )
    assert proj.success_probability == 1.0
    # A zero return: 1000 + 50 * 24 = 2200 exactly, short of 2200.01.
    flat = projection.simulate(
        present=1000.0,
        monthly_contribution=50.0,
        annual_return=0.0,
        annual_volatility=0.0,
        months=24,
        target=2200.01,
    )
    assert flat.bands[50] == [1600.0, 2200.0]
    assert flat.band_months == [12, 24]
    assert flat.success_probability == 0.0


def test_fixed_seed_is_reproducible_and_pinned() -> None:
    kwargs: dict[str, Any] = {
        "present": 100_000.0,
        "monthly_contribution": 500.0,
        "annual_return": 0.06,
        "annual_volatility": 0.12,
        "months": 120,
        "target": 250_000.0,
        "key": "Retirement",
    }
    first = projection.simulate(**kwargs)
    again = projection.simulate(**kwargs)
    assert first.bands == again.bands
    assert first.success_probability == again.success_probability
    # Pinned regression values for seed 1504 / key "Retirement".
    assert first.at_horizon() == PINNED_HORIZON
    assert first.success_probability == PINNED_SUCCESS
    other = projection.simulate(**kwargs, seed=7)
    assert other.bands != first.bands
    # Bands are ordered and the median sits near the closed form.
    h = first.at_horizon()
    assert h["p10"] < h["p50"] < h["p90"]
    closed = projection.future_value(100_000.0, 500.0, 0.06, 120)
    assert h["p50"] == pytest.approx(closed, rel=0.08)


PINNED_HORIZON = {"p10": 170517.87, "p50": 250489.38, "p90": 365244.74}
PINNED_SUCCESS = 0.505


def test_portfolio_params_from_mix_by_hand() -> None:
    assume = projection.assumptions([])
    ret, vol = projection.portfolio_params({"equity": 60, "bonds": 40}, assume)
    # r = .6*7% + .4*4% = 5.8%; var = .36*.16^2 + .16*.06^2 + 2*.6*.4*.2*.16*.06
    assert ret == pytest.approx(0.058)
    assert vol == pytest.approx(math.sqrt(0.009216 + 0.000576 + 0.0009216))
    assert assume.source == "default"
    assert assume.version == projection.ASSUMPTIONS_VERSION
    owned = projection.assumptions(
        [{"asset_class": "equity", "expected_return_pct": 5, "volatility_pct": 20}],
        config_version=3,
    )
    assert owned.source == "owner" and owned.owner_classes == ("equity",)
    assert owned.version.startswith("owner-config-v3")
    assert projection.portfolio_params({"equity": 100}, owned) == (
        pytest.approx(0.05),
        pytest.approx(0.20),
    )
    with pytest.raises(CannotProject):
        projection.portfolio_params({"equity": 0}, assume)


@pytest.mark.parametrize(
    ("months", "sims"),
    [(0, 100), (projection.MAX_HORIZON_MONTHS + 1, 100), (12, 2001), (12, 0)],
)
def test_caps_refuse_long_horizons_and_too_many_paths(months, sims) -> None:
    with pytest.raises(CannotProject):
        projection.simulate(
            present=1.0,
            monthly_contribution=0.0,
            annual_return=0.05,
            annual_volatility=0.1,
            months=months,
            simulations=sims,
        )


def test_months_between() -> None:
    assert goals.months_between("2026-07-01", "2027-07-01") == 12
    assert goals.months_between("2026-07-15", "2027-07-01") == 11
    assert goals.months_between("2026-07-01", "2026-06-30") == -1


# -- sandbox fixtures ------------------------------------------------------------
def _item(kind: str, payload: dict) -> dict:
    return {
        "kind": kind,
        "key": owner_config.item_key(kind, payload),
        "schema_version": owner_config.SCHEMA_VERSION,
        "payload": payload,
    }


GOALS = [
    {
        "name": "Retirement",
        "priority": 1,
        "target_amount": 5000.0,
        "target_date": "2036-07-01",
        "monthly_contribution": 10.0,
        "profile": "Balanced",
        "funding_assets": ["Old plan ****0006"],
        "retirement": True,
    },
    {
        "name": "College",
        "priority": 2,
        "target_amount": 3000.0,
        "target_date": "2034-07-01",
        "funding_buckets": ["College"],
        "funding_assets": ["529 plan ****0007"],
    },
    {
        "name": "Boat",
        "priority": 3,
        "target_amount": 900.0,
        "target_date": "2030-01-01",
    },
    {"name": "Home", "priority": 4, "target_amount": 900.0},
    {
        "name": "Travel",
        "priority": 5,
        "target_amount": 100.0,
        "target_date": "2028-01-01",
    },
]


def config_items(goal_list=None, extra=()) -> list[dict]:
    goal_list = goal_list or GOALS
    names = {g["name"] for g in goal_list}
    hmap = [
        {"symbol": "VTI", "goal": "Retirement"},
        {"symbol": "BND", "goal": "Retirement"},
        {"symbol": "AAPL", "goal": "Home"},
        {"symbol": "FUNDX", "goal": "Travel"},
    ]
    return (
        [
            _item(
                "account",
                {
                    "label": BROKERAGE,
                    "institution": "fidelity",
                    "type": "brokerage",
                    "tax_type": "taxable",
                    "cadence_days": 30,
                },
            ),
            _item(
                "profile",
                {"name": "Balanced", "mix": {"equity": 60, "bonds": 40, "cash": 0}},
            ),
            _item("asset_class_target", {"asset_class": "equity", "target_pct": 50}),
            _item("asset_class_target", {"asset_class": "bonds", "target_pct": 50}),
            _item(
                "manual_balance",
                {
                    "label": "Old plan ****0006",
                    "category": "asset",
                    "balance": 1000.0,
                    "balance_date": "2026-06-01",
                },
            ),
            _item(
                "manual_balance",
                {
                    "label": "529 plan ****0007",
                    "category": "asset",
                    "balance": 800.0,
                    "balance_date": "2026-06-01",
                },
            ),
        ]
        + [_item("goal", g) for g in goal_list]
        + [_item("holding_map", m) for m in hmap if m["goal"] in names]
        + list(extra)
    )


def publish(target, items=None, as_of="2026-01-01") -> None:
    items = items or config_items()
    config_store.publish_config(
        target,
        household=HOUSEHOLD,
        as_of=as_of,
        review_every_days=365,
        covered=sorted({i["kind"] for i in items}),
        new_items=items,
        receipt_id=f"r-{as_of}",
        source_sha256="0" * 64,
    )


def add_positions(target, rows=POSITIONS) -> None:
    conn = target.connect()
    conn.executemany(
        "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol, "
        "quantity, current_value) VALUES (?, ?, ?, ?, ?)",
        [(SNAPSHOT, a, s, q, v) for a, s, q, v in rows],
    )
    conn.commit()
    conn.close()


@pytest.fixture
def target(tmp_path: Path):
    return sandbox_target(str(tmp_path / "sandbox.sqlite"))


@pytest.fixture
def loaded(target):
    publish(target)
    add_positions(target)
    return target


def view(target, name: str, **params) -> Any:
    params.setdefault("as_of", AS_OF)
    return goals.render(target, name, {k: str(v) for k, v in params.items()})


def _by_goal(rows: list[dict]) -> dict[str, dict]:
    return {r["goal"]: r for r in rows}


# -- goals over the rollup ---------------------------------------------------------
def test_goal_rows_fund_from_buckets_and_assets(loaded) -> None:
    rows = _by_goal(view(loaded, "goals"))
    ret = rows["Retirement"]
    # goal bucket 600 + 400 plus the linked manual asset 1000.
    assert ret["current"] == 2000.0 and ret["funded_pct"] == 40.0
    assert ret["mix_source"] == "profile" and ret["horizon_months"] == 120
    assert ret["expected_return_pct"] == 5.8
    assert ret["p10"] < ret["p50"] < ret["p90"]
    assert 0 <= ret["success_pct"] <= 100
    assert ret["contribution_source"] == "owner"
    assert ret["assumptions_version"] == projection.ASSUMPTIONS_VERSION
    assert ret["basis"] == goals.NOT_ADVICE
    # Funded only by a linked asset; mix from the household targets; no
    # planned contribution is said, not hidden.
    college = rows["College"]
    assert college["current"] == 800.0 and college["mix_source"] == (
        "asset-class targets"
    )
    assert college["contribution_source"] == "none configured"
    assert "1 funding source(s) not found" in college["reason"]


def test_unfunded_unknown_and_cannot_project_never_invent_zero(loaded) -> None:
    rows = _by_goal(view(loaded, "goals"))
    boat = rows["Boat"]
    assert boat["status"] == goals.UNFUNDED
    assert boat["current"] is None and boat["funded_pct"] is None
    assert boat["p50"] is None and boat["success_pct"] is None
    assert boat["on_track"] is None
    home = rows["Home"]
    assert home["status"] == goals.CANNOT and "no target date" in home["reason"]
    assert home["current"] == 200.0 and home["p50"] is None
    travel = rows["Travel"]
    assert travel["status"] == goals.CANNOT
    assert travel["current"] is None and "unknown" in travel["reason"]


def test_on_track_flags_follow_success_probability(target) -> None:
    easy = dict(GOALS[0], target_amount=100.0)
    publish(target, config_items([easy]))
    add_positions(target)
    (row,) = view(target, "goals")
    assert row["status"] == "funded" and row["on_track"] is True
    publish(target, config_items([dict(GOALS[0], target_amount=1e9)]), "2026-02-01")
    (row,) = view(target, "goals")
    assert row["status"] == "behind" and row["on_track"] is False
    assert row["success_pct"] == 0.0


def test_goal_without_allocation_cannot_project(target) -> None:
    items = [i for i in config_items() if i["kind"] != "asset_class_target"]
    publish(target, items)
    add_positions(target)
    college = _by_goal(view(target, "goals"))["College"]
    assert college["status"] == goals.CANNOT
    assert "no allocation" in college["reason"]


def test_owner_assumptions_override_and_version(target) -> None:
    extra = [
        _item(
            "market_assumption",
            {"asset_class": "equity", "expected_return_pct": 10, "volatility_pct": 0},
        ),
        _item(
            "market_assumption",
            {"asset_class": "bonds", "expected_return_pct": 10, "volatility_pct": 0},
        ),
    ]
    publish(target, config_items(extra=extra))
    add_positions(target)
    ret = _by_goal(view(target, "goals"))["Retirement"]
    assert ret["expected_return_pct"] == 10.0 and ret["volatility_pct"] == 0.0
    assert ret["assumptions_version"].startswith("owner-config-v1")
    # Zero volatility end to end: the bands collapse onto the closed form.
    closed = projection.future_value(2000.0, 10.0, 0.10, 120)
    assert ret["p10"] == ret["p50"] == ret["p90"] == pytest.approx(closed, abs=0.01)


def test_account_scope_limits_bucket_funding(loaded) -> None:
    rows = _by_goal(view(loaded, "goals", account_scope="retirement"))
    # No retirement-scope holdings: only the linked asset funds Retirement.
    assert rows["Retirement"]["current"] == 1000.0


def test_no_configuration_has_no_rows(target) -> None:
    assert view(target, "goals") == []
    fig = view(target, "retirement_projection")
    assert fig["data"] == [] and "no retirement goal" in fig["layout"]["title"]["text"]


def test_charts(loaded) -> None:
    prog = view(loaded, "goal_progress")
    assert prog["data"][0]["y"] == ["Retirement", "College", "Home"]
    assert "Boat" in prog["layout"]["title"]["text"]  # named, not drawn as 0
    fan = view(loaded, "goal_fan", goal="Retirement")
    names = [t["name"] for t in fan["data"]]
    assert names == ["P90", "P10", "P50 (median)", "Target"]
    assert fan["data"][0]["x"][0] == "2027-07" and fan["data"][0]["x"][-1] == "2036-07"
    assert "not advice" in fan["layout"]["title"]["text"]
    assert view(loaded, "retirement_projection")["data"][0] == fan["data"][0]
    missing = view(loaded, "goal_fan", goal="Nope")
    assert missing["data"] == [] and "goal not found" in (
        missing["layout"]["title"]["text"]
    )
    cannot = view(loaded, "goal_fan", goal="Boat")
    assert cannot["data"] == [] and goals.UNFUNDED in cannot["layout"]["title"]["text"]
    success = view(loaded, "goal_success")
    assert success["data"][0]["x"] == ["Retirement", "College"]
    assert "Travel" in success["layout"]["title"]["text"]


def test_goal_names_are_masked(target) -> None:
    named = dict(GOALS[2], name="Goal 1234-5678")
    publish(target, config_items([named]))
    (row,) = view(target, "goals")
    assert row["goal"] == "Account (****5678)"
    assert "1234" not in str(view(target, "goal_progress"))


def test_logs_carry_counts_only(loaded, caplog) -> None:
    with caplog.at_level(logging.DEBUG, logger="portfolio_utils.pm"):
        view(loaded, "goals")
    text = caplog.text
    assert "pm goals: 5 goals" in text
    assert "Retirement" not in text and "2000" not in text and "0006" not in text


def test_bad_params(loaded) -> None:
    with pytest.raises(ValueError):
        view(loaded, "goals", account_scope="nope")
    with pytest.raises(ValueError):
        view(loaded, "goals", as_of="x")
    with pytest.raises(KeyError):
        view(loaded, "nope")


# -- owner inputs -------------------------------------------------------------------
@pytest.fixture
def wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    tgt = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, tgt)


def _upload(wizard: Wizard, data: bytes, doc_type: str, name: str) -> dict:
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner",
            doc_type=doc_type,
            filename=name,
            data=data,
            as_of=date(2026, 3, 1),
        )
    )
    return wizard.process(upload_id)


def test_templates_import_through_the_wizard(wizard) -> None:
    for doc_type, name in (
        # The goals' funding_assets must already be defined manual balances.
        ("manual_balances_csv", "manual_balances.csv"),
        ("config_yaml", "household_config.yaml"),
        ("goals_csv", "goals.csv"),
        ("market_assumptions_csv", "market_assumptions.csv"),
    ):
        state = _upload(wizard, (TEMPLATES / name).read_bytes(), doc_type, name)
        assert state["state"] == "blocked", (name, state.get("reason"))
        wizard.accept(state["upload_id"])
    version = config_store.versions(wizard.target, "household")[0]
    assert {"goal", "market_assumption"} <= set(version["kinds"])
    items = config_store.items(wizard.target, version["id"])
    (ret,) = [
        i["payload"]
        for i in items
        if i["kind"] == "goal" and i["payload"]["name"] == "Retirement"
    ]
    assert ret["retirement"] is True and ret["funding_assets"] == ["Old plan ****0006"]
    assert ret["monthly_contribution"] == 2000


def test_bad_goal_inputs_are_quarantined(wizard) -> None:
    bad = b"name,target_date,funding_buckets\nBoat,2030-01-01,Nowhere\n"
    state = _upload(wizard, bad, "goals_csv", "g.csv")
    assert state["quarantined"] and "funding bucket" in state["reason"]
    wild = b"asset_class,expected_return_pct,volatility_pct\nequity,90,16\n"
    state = _upload(wizard, wild, "market_assumptions_csv", "m.csv")
    assert state["state"] == "failed" and state["quarantined"]


def test_yaml_sections_validate() -> None:
    tree = {
        "schema_version": 1,
        "goals": [{"name": "Boat", "monthly_contribution": 10, "retirement": False}],
        "market_assumptions": [
            {"asset_class": "cash", "expected_return_pct": 2, "volatility_pct": 1}
        ],
    }
    checked = validate(yaml.safe_dump(tree).encode(), "c.yaml")
    result = owner_config.extract_config("config_yaml", checked, None)
    assert not result.problem, result.problem
    assert not owner_config.check_merged([r.values for r in result.records])


def _funding_items(*goal_list: dict) -> list[dict]:
    ira = {
        "label": "IRA ****0001",
        "category": "asset",
        "balance": 10.0,
        "balance_date": "2026-01-01",
    }
    return [_item("manual_balance", ira)] + [_item("goal", g) for g in goal_list]


@pytest.mark.parametrize(
    "goal_list",
    [
        # The review case: an asset claimed by two goals (and bucket B twice,
        # since goal B funds from its own-name bucket by default).
        (
            {"name": "A", "funding_buckets": ["B"], "funding_assets": ["IRA ****0001"]},
            {"name": "B", "funding_assets": ["IRA ****0001"]},
        ),
        # An asset only.
        (
            {"name": "A", "funding_assets": ["IRA ****0001"]},
            {"name": "B", "funding_assets": ["IRA ****0001"]},
        ),
        # A bucket only: B's explicit claim on A's default own-name bucket.
        ({"name": "A"}, {"name": "B", "funding_buckets": ["A"]}),
    ],
)
def test_a_funding_source_cannot_fund_two_goals(goal_list) -> None:
    reason = owner_config.check_merged(_funding_items(*goal_list))
    assert "more than one goal" in reason, reason


def test_distinct_funding_sources_pass() -> None:
    ok = _funding_items(
        {"name": "A", "funding_buckets": ["B"], "funding_assets": ["IRA ****0001"]},
        {"name": "B", "funding_buckets": ["A"]},
    )
    assert not owner_config.check_merged(ok)


@pytest.mark.parametrize("field", ["funding_buckets", "funding_assets"])
def test_duplicate_funding_entries_are_rejected(field) -> None:
    reason = owner_config.check(
        owner_config.KIND_SCHEMAS["goal"], {"name": "A", field: ["X", "X"]}
    )
    assert "duplicate" in reason, reason


def test_unknown_funding_asset_rejected_without_any_manual_asset() -> None:
    items = [_item("goal", {"name": "A", "funding_assets": ["IRA ****0001"]})]
    assert "undefined manual-balance asset" in owner_config.check_merged(items)


def test_zero_target_amount_is_rejected() -> None:
    schema = owner_config.KIND_SCHEMAS["goal"]
    assert "above" in owner_config.check(schema, {"name": "A", "target_amount": 0})
    assert not owner_config.check(schema, {"name": "A", "target_amount": 0.01})


# -- HTTP and manifest ----------------------------------------------------------------
@pytest.fixture
def client(tmp_path: Path, monkeypatch, loaded) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    return TestClient(create_app(Wizard(store, loaded)))


ROUTES = [
    "/advisor/goals",
    "/advisor/goal_progress",
    "/advisor/retirement_projection",
    "/pm/goal_fan",
    "/pm/goal_success",
]


@pytest.mark.parametrize("url", ROUTES)
def test_routes_are_token_gated(client: TestClient, monkeypatch, url) -> None:
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(url, headers=AUTH, params={"as_of": AS_OF}).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


def test_http_goals_and_bad_params(client: TestClient) -> None:
    rows = client.get("/advisor/goals", headers=AUTH, params={"as_of": AS_OF}).json()
    assert rows[0]["goal"] == "Retirement" and rows[0]["current"] == 2000.0
    bad = client.get("/advisor/goals", headers=AUTH, params={"as_of": "x"})
    assert bad.status_code == 422
    scope = client.get("/pm/goal_success", headers=AUTH, params={"account_scope": "z"})
    assert scope.status_code == 422


def test_manifest_serves_the_five_goal_widgets() -> None:
    served = widgets_manifest()
    assert set(GOAL_WIDGETS) == {
        "adv_plan_goals",
        "adv_plan_goal_chart",
        "adv_plan_retirement",
        "pm_bk_fan",
        "pm_rk_mc",
    }
    endpoints = {wid: served[wid]["endpoint"] for wid in GOAL_WIDGETS}
    assert endpoints == {
        "adv_plan_goals": "advisor/goals",
        "adv_plan_goal_chart": "advisor/goal_progress",
        "adv_plan_retirement": "advisor/retirement_projection",
        "pm_bk_fan": "pm/goal_fan",
        "pm_rk_mc": "pm/goal_success",
    }
    for wid in GOAL_WIDGETS:
        assert "MOCK" not in served[wid]["name"]
        names = {p["paramName"] for p in served[wid]["params"]}
        assert {"household_id", "account_scope", "as_of"} <= names
    assert "goal" in {p["paramName"] for p in served["pm_bk_fan"]["params"]}
    assert "not advice" in served["adv_plan_retirement"]["description"]
