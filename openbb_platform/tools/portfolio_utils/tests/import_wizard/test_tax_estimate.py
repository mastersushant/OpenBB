"""Tax year status, estimate and contributions (#1505, AC-14). Synthetic only.

The publish target is a SQLite sandbox in ``tmp_path``; nothing here touches
MySQL. The hand-computed return below is worked out in the comments from the
cited 2026 tables (Rev. Proc. 2025-32, Notice 2025-67, Rev. Proc. 2025-19).
"""

# ruff: noqa: D103, F811
# pylint: disable=redefined-outer-name

from __future__ import annotations

import logging
from datetime import date
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import owner_config, tax_estimate, tax_tables
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.widgets import widgets_manifest

from .test_tax_lots import (  # noqa: F401  # pylint: disable=unused-import
    AUTH,
    FIX,
    OWNER,
    TAXABLE,
    TEMPLATES,
    TOKEN,
    activity,
    publish,
    realized,
    wizard,
)

AS_OF = date(2026, 11, 30)
YEAR_END = date(2026, 12, 31)
WIDGETS = (
    "adv_tax_kpis",
    "adv_tax_compare",
    "adv_tax_missing",
    "adv_tax_brackets",
    "adv_tax_payments",
    "adv_tax_contrib",
)
ROUTES = tuple(f"/advisor/tax/{r}" for r in tax_estimate.ROUTES)

INPUTS_2026 = {
    "wages": 180_000,
    "taxable_interest": 2_000,
    "ordinary_dividends": 6_000,
    "qualified_dividends": 4_000,
    "other_income": 0,
    "adjustments": 0,
    "federal_withholding": 20_000,
    "state_withholding": 0,
    "estimated_federal_q1": 1_000,
    "estimated_federal_q2": 1_000,
}
FILED_2025 = {"filed_wages": 170_000, "filed_federal_tax": 24_000}


def tax_tree(
    inputs: dict[str, float] | None = None,
    profile: dict[str, Any] | None = None,
    contributions: list[dict[str, Any]] | None = None,
    filed: dict[str, float] | None = None,
) -> dict[str, Any]:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    vals = dict(INPUTS_2026 if inputs is None else inputs)
    tree["tax_inputs"] = [
        {"year": 2026, "field": k, "value": v} for k, v in vals.items()
    ] + [
        {"year": 2025, "field": k, "value": v}
        for k, v in (FILED_2025 if filed is None else filed).items()
    ]
    tree["tax_profiles"] = [
        profile or {"year": 2026, "filing_status": "mfj", "state": "TX"}
    ]
    tree["tax_contributions"] = (
        contributions
        if contributions is not None
        else [
            {
                "year": 2026,
                "member_role": "Owner",
                "plan": "401k_deferral",
                "amount": 20_000,
                "age_band": "60_63",
            },
            {
                "year": 2026,
                "member_role": "Spouse",
                "plan": "ira",
                "amount": 7_500,
                "age_band": "50_54",
            },
            {
                "year": 2026,
                "member_role": "Owner",
                "plan": "hsa",
                "amount": 5_000,
                "age_band": "55_59",
                "coverage": "family",
            },
        ]
    )
    return tree


def config(wizard: Wizard, tree: dict[str, Any]) -> None:
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner",
            doc_type="config_yaml",
            filename="c.yaml",
            data=yaml.safe_dump(tree, sort_keys=False).encode(),
        )
    )
    state = wizard.process(upload_id)
    assert state["state"] == "blocked", state.get("reason")
    wizard.accept(upload_id)


def gains(wizard: Wizard) -> None:
    publish(
        wizard,
        realized_lots=[
            realized("Short", "3000.00", "2026-03-02"),
            realized("Long", "10000.00", "2026-04-02"),
        ],
        account_activity=[
            activity(TAXABLE, "sell", date(2026, 4, 2)),
            activity(TAXABLE, "dividend", date(2026, 11, 20), amount="40.00"),
            # Keeps the realized-gains import fresh on YEAR_END.
            activity(TAXABLE, "sell", date(2026, 12, 20)),
        ],
    )


def call(wizard: Wizard, name: str, as_of: date = AS_OF) -> Any:
    fn = getattr(tax_estimate, name)
    return fn(wizard.target, owner=OWNER, account="", as_of=as_of, household="")


def kpis(wizard: Wizard, as_of: date = AS_OF) -> dict[str, dict[str, Any]]:
    return {m["label"]: m for m in call(wizard, "status", as_of)}


# ---------------------------------------------------------------------------
# Acceptance
# ---------------------------------------------------------------------------


def test_synthetic_return_reproduces_hand_computed_federal_tax(wizard: Wizard):
    # MFJ 2026. Income: wages 180,000 + interest 2,000 + dividends 6,000
    # + net gains 13,000 (ST 3,000 + LT 10,000) = AGI 201,000.
    # Taxable = 201,000 - 32,200 standard deduction = 168,800.
    # Preferential = qualified 4,000 + LT 10,000 = 14,000; ordinary 154,800.
    # Ordinary tax = 11,600 + 22% x (154,800 - 100,800) = 23,480.
    # Preferential: all above the 98,900 zero-rate amount -> 15% = 2,100.
    # Total = 25,580 (regular tax on 168,800 would be 26,560).
    config(wizard, tax_tree())
    gains(wizard)
    fed = kpis(wizard, YEAR_END)[tax_estimate.LABELS["federal"]]
    assert fed["status"] == "ok", fed
    assert abs(fed["amount"] - 25_580) <= 1
    assert "not tax or filing advice" in fed["note"]
    assert "YTD" not in fed["note"]
    compare = {r["line"]: r for r in call(wizard, "compare", YEAR_END)}
    assert compare["Taxable income"]["estimate"] == 168_800
    assert compare["Adjusted gross income"]["estimate"] == 201_000
    assert compare["Federal tax"]["filed"] == 24_000
    assert compare["Wages (W-2)"]["filed"] == 170_000
    assert compare["Federal tax"]["scenario"] is None


def test_capital_loss_is_limited_and_reduces_ordinary_income(wizard: Wizard):
    # Single 2026, wages 60,000, interest/dividends 0, net ST loss 5,000.
    # Loss limit 3,000 -> AGI 57,000; taxable = 57,000 - 16,100 = 40,900.
    # Tax = 1,240 + 12% x (40,900 - 12,400) = 4,660.
    inputs = {
        "wages": 60_000,
        "taxable_interest": 0,
        "ordinary_dividends": 0,
        "qualified_dividends": 0,
        "other_income": 0,
        "adjustments": 0,
    }
    profile = {"year": 2026, "filing_status": "single", "state": "FL"}
    config(wizard, tax_tree(inputs, profile))
    publish(wizard, realized_lots=[realized("Short", "-5000.00", "2026-03-02")])
    fed = kpis(wizard)[tax_estimate.LABELS["federal"]]
    assert abs(fed["amount"] - 4_660) <= 1, fed


def test_missing_w2_makes_the_estimate_incomplete_and_listed(wizard: Wizard):
    inputs = {k: v for k, v in INPUTS_2026.items() if k != "wages"}
    config(wizard, tax_tree(inputs))
    gains(wizard)
    fed = kpis(wizard)[tax_estimate.LABELS["federal"]]
    assert fed["status"] == "incomplete" and fed["amount"] is None
    assert fed["value"] != "$0.00"
    missing = call(wizard, "missing")
    assert any(r["input"].startswith("W-2 wages") for r in missing), missing
    assert kpis(wizard)[tax_estimate.LABELS["missing"]]["amount"] >= 1


def test_unknown_gains_make_the_estimate_incomplete(wizard: Wizard):
    config(wizard, tax_tree())
    fed = kpis(wizard)[tax_estimate.LABELS["federal"]]
    assert fed["status"] == "incomplete"
    assert any("Realized" in r["input"] for r in call(wizard, "missing"))


def test_optional_input_missing_is_partial_not_zero(wizard: Wizard):
    inputs = {k: v for k, v in INPUTS_2026.items() if k != "adjustments"}
    config(wizard, tax_tree(inputs))
    gains(wizard)
    fed = kpis(wizard)[tax_estimate.LABELS["federal"]]
    assert fed["status"] == "partial" and fed["amount"] is not None
    compare = {r["line"]: r for r in call(wizard, "compare")}
    assert compare["Adjustments"]["estimate"] is None
    assert compare["Adjustments"]["status"] == "unknown"


def test_no_profile_and_no_config_are_unknown(wizard: Wizard):
    assert kpis(wizard)[tax_estimate.LABELS["federal"]]["status"] == "incomplete"
    rows = call(wizard, "contributions")
    assert rows[0]["status"] == "unknown"
    assert rows[0]["used"] is None


def test_year_without_table_is_unavailable(wizard: Wizard):
    tree = tax_tree()
    for item in tree["tax_inputs"] + tree["tax_profiles"]:
        item["year"] = 2027 if item["year"] == 2026 else item["year"]
    for item in tree["tax_contributions"]:
        item["year"] = 2027
    config(wizard, tree)
    later = date(2027, 3, 1)
    fed = kpis(wizard, later)[tax_estimate.LABELS["federal"]]
    assert fed["status"] == "unavailable" and fed["amount"] is None
    rows = call(wizard, "contributions", later)
    assert all(r["status"] == "unavailable" and r["limit"] is None for r in rows)
    assert call(wizard, "brackets", later)[0]["status"] == "unavailable"


def test_state_without_table_is_unavailable_and_no_tax_state_is_zero(wizard):
    config(wizard, tax_tree())
    gains(wizard)
    state = kpis(wizard)[tax_estimate.LABELS["state"]]
    assert state["status"] == "zero" and state["amount"] == 0
    profile = {"year": 2026, "filing_status": "mfj", "state": "CA"}
    config(wizard, tax_tree(profile=profile))
    state = kpis(wizard)[tax_estimate.LABELS["state"]]
    assert state["status"] == "unavailable" and state["amount"] is None


def test_contribution_limits_are_versioned_by_year():
    assert set(tax_tables.LIMITS) >= {2025, 2026}
    assert tax_tables.LIMITS[2025].deferral_401k != tax_tables.LIMITS[2026].ira
    assert tax_tables.LIMITS[2026].deferral_401k == 24_500
    assert tax_tables.LIMITS[2025].deferral_401k == 23_500
    for year in (2025, 2026):
        assert "Notice" in tax_tables.LIMITS[year].source
        assert "Rev. Proc." in tax_tables.FEDERAL[year].source
    assert tax_tables.limits(2099) is None and tax_tables.federal(2099) is None


def test_contribution_room_uses_catch_up_bands(wizard: Wizard):
    config(wizard, tax_tree())
    rows = {(r["member"], r["plan"]): r for r in call(wizard, "contributions")}
    k401 = rows[("Owner", "401(k)/403(b) deferral")]
    assert (k401["limit"], k401["room"]) == (35_750, 15_750)  # 24,500 + 11,250
    ira = rows[("Spouse", "IRA (traditional + Roth)")]
    assert (ira["limit"], ira["room"]) == (8_600, 1_100)
    hsa = rows[("Owner", "HSA")]
    assert (hsa["limit"], hsa["room"]) == (9_750, 4_750)
    assert all(r["status"] == "ok" for r in rows.values())


def test_hsa_without_coverage_is_unknown(wizard: Wizard):
    contrib = [
        {
            "year": 2026,
            "member_role": "Owner",
            "plan": "hsa",
            "amount": 100,
            "age_band": "under_50",
        }
    ]
    config(wizard, tax_tree(contributions=contrib))
    row = call(wizard, "contributions")[0]
    assert row["limit"] is None and row["status"] == "unknown"


def test_payments_keep_unknown_and_zero_distinct(wizard: Wizard):
    config(wizard, tax_tree())
    rows = {r["type"]: r for r in call(wizard, "payments")}
    assert rows["Federal withholding"]["amount"] == 20_000
    assert rows["State withholding"]["status"] == "zero"
    assert rows["Federal estimated Q3"]["status"] == "unknown"
    assert rows["Federal estimated Q3"]["amount"] is None
    paid = kpis(wizard)[tax_estimate.LABELS["paid"]]
    assert paid["amount"] == 22_000 and paid["status"] == "partial"


def test_brackets_show_the_marginal_rate(wizard: Wizard):
    config(wizard, tax_tree())
    gains(wizard)
    rows = call(wizard, "brackets")
    marginal = [r for r in rows if r["marginal"]]
    assert [r["rate"] for r in marginal] == ["22%"]
    assert rows[0]["filled"] == 24_800 and rows[0]["fill_pct"] == 100.0
    assert "Rev. Proc. 2025-32" in rows[0]["source"]


def test_stale_config_marks_the_estimate_stale(wizard: Wizard):
    tree = tax_tree()
    tree["as_of"] = "2025-01-01"
    tree["review_every_days"] = 30
    config(wizard, tree)
    gains(wizard)
    assert kpis(wizard)[tax_estimate.LABELS["federal"]]["status"] == "stale"


# ---------------------------------------------------------------------------
# Owner inputs: schema, templates
# ---------------------------------------------------------------------------


def test_bad_tax_profile_is_rejected(wizard: Wizard):
    tree = tax_tree(profile={"year": 2026, "filing_status": "joint", "state": "TX"})
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner",
            doc_type="config_yaml",
            filename="c.yaml",
            data=yaml.safe_dump(tree).encode(),
        )
    )
    state = wizard.process(upload_id)
    assert state["state"] == "quarantined" or "filing_status" in str(state), state


def test_templates_parse_with_the_owner_config_schema():
    tree = yaml.safe_load((TEMPLATES / "tax_inputs.yaml").read_text())
    assert tree["schema_version"] == owner_config.SCHEMA_VERSION
    assert owner_config.check(owner_config.TOP_SCHEMA, tree) == ""
    fields = {i["field"] for i in tree["tax_inputs"]}
    assert set(tax_estimate.REQUIRED_FIELDS) <= fields
    csv_head = (TEMPLATES / "tax_inputs.csv").read_text().splitlines()[0]
    assert csv_head == "year,field,value"


def test_unknown_tax_input_fields_are_reported_not_used(wizard: Wizard):
    config(wizard, tax_tree({**INPUTS_2026, "wagez": 1}))
    gains(wizard)
    assert any("wagez" in r["input"] for r in call(wizard, "missing"))


# ---------------------------------------------------------------------------
# HTTP: token gate, manifest, logs
# ---------------------------------------------------------------------------


@pytest.fixture
def client(wizard: Wizard, monkeypatch) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    return TestClient(create_app(wizard))


@pytest.mark.parametrize("route", ROUTES)
def test_tax_year_routes_are_token_gated(client: TestClient, monkeypatch, route):
    assert client.get(route).status_code == 403
    assert client.get(route, headers={"Authorization": "Bearer x"}).status_code == 403
    assert client.get(route, headers=AUTH).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    blocked = client.get(route, headers=AUTH)
    assert blocked.status_code == 503 and "not configured" in blocked.json()["detail"]


def test_routes_pass_the_header_context(client: TestClient, wizard: Wizard):
    config(wizard, tax_tree())
    gains(wizard)
    params = {"owner": OWNER, "snapshot_date": AS_OF.isoformat()}
    rows = client.get("/advisor/tax/status", params=params, headers=AUTH).json()
    fed = {m["label"]: m for m in rows}[tax_estimate.LABELS["federal"]]
    assert abs(fed["amount"] - 25_580) <= 1


def test_manifest_serves_the_six_real_widgets():
    served = widgets_manifest()
    for wid in WIDGETS:
        assert served[wid]["endpoint"].startswith("advisor/tax/")
        assert "MOCK" not in served[wid]["name"]
        names = {p["paramName"] for p in served[wid]["params"]}
        assert {"owner", "account", "snapshot_date", "household_id"} <= names
    assert "estimate" in served["adv_tax_kpis"]["description"].lower()


def test_logs_carry_counts_only(wizard: Wizard, caplog):
    caplog.set_level(logging.DEBUG, logger="portfolio_utils.import_wizard")
    config(wizard, tax_tree())
    gains(wizard)
    for name in tax_estimate.ROUTES:
        call(wizard, name)
    text = " ".join(r.getMessage() for r in caplog.records if "tax" in r.getMessage())
    for secret in ("180000", "180,000", "25580", "25,580", "20000", "TX", OWNER):
        assert secret not in text


def test_interest_and_dividends_fall_back_to_activity_as_partial(wizard: Wizard):
    inputs = {
        k: v
        for k, v in INPUTS_2026.items()
        if k not in ("taxable_interest", "ordinary_dividends")
    }
    config(wizard, tax_tree(inputs))
    gains(wizard)
    compare = {r["line"]: r for r in call(wizard, "compare")}
    assert compare["Ordinary dividends"]["estimate"] == 40.0
    assert compare["Ordinary dividends"]["status"] == "partial"
    assert compare["Taxable interest"]["estimate"] == 0.0
    fed = kpis(wizard)[tax_estimate.LABELS["federal"]]
    assert fed["status"] == "partial" and fed["amount"] is not None


# ---------------------------------------------------------------------------
# Review fixes (#1505)
# ---------------------------------------------------------------------------


def _store_down(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("store down")


def test_config_store_error_is_unavailable_not_unknown(wizard: Wizard, monkeypatch):
    config(wizard, tax_tree())
    monkeypatch.setattr(tax_estimate.tax_lots, "config_in_force", _store_down)
    rows = call(wizard, "payments")
    assert {r["status"] for r in rows} == {"unavailable"}, rows
    bracket = call(wizard, "brackets")
    assert [r["status"] for r in bracket] == ["unavailable"], bracket
    assert "cannot be read" in bracket[0]["source"]


def test_ytd_estimate_is_labelled_partial_before_year_end(wizard: Wizard):
    config(wizard, tax_tree())
    gains(wizard)
    fed = kpis(wizard)[tax_estimate.LABELS["federal"]]
    assert fed["status"] == "partial", fed
    assert "tax on YTD income (not annualised)" in fed["note"]
    # Not annualised: the YTD amount is the same full-year computation.
    assert abs(fed["amount"] - 25_580) <= 1
    assert kpis(wizard, YEAR_END)[tax_estimate.LABELS["federal"]]["status"] == "ok"


def test_age_and_blind_deductions_are_listed_not_computed(wizard: Wizard):
    config(wizard, tax_tree())
    gains(wizard)
    inputs = " | ".join(r["input"] for r in call(wizard, "missing"))
    assert "65+/blind additional standard deduction" in inputs
    assert "senior deduction" in inputs and "OBBBA" in inputs
    note = kpis(wizard)[tax_estimate.LABELS["federal"]]["note"]
    assert "65+/blind" in note and "senior deduction" in note


def test_family_hsa_shares_one_limit_across_members(wizard: Wizard):
    def hsa(member: str, amount: int, coverage: str) -> dict[str, Any]:
        return {
            "year": 2026,
            "member_role": member,
            "plan": "hsa",
            "amount": amount,
            "age_band": "under_50",
            "coverage": coverage,
        }

    config(
        wizard,
        tax_tree(
            contributions=[
                hsa("Owner", 5_000, "family"),
                hsa("Spouse", 4_000, "family"),
            ]
        ),
    )
    rows = call(wizard, "contributions")
    # 2026 family limit 8,750 shared: 5,000 + 4,000 = 9,000 used -> -250 room.
    assert [(r["limit"], r["room"]) for r in rows] == [(8_750, -250)] * 2, rows
    assert all(r["status"] == "over_limit" for r in rows)
    config(
        wizard,
        tax_tree(
            contributions=[hsa("Owner", 4_000, "self"), hsa("Spouse", 4_000, "self")]
        ),
    )
    rows = call(wizard, "contributions")
    assert [(r["limit"], r["room"]) for r in rows] == [(4_400, 400)] * 2, rows


def test_safe_harbor_target_uses_prior_year_filed_values(wizard: Wizard):
    # Current 25,580 x 90% = 23,022; prior 20,000 x 110% (AGI 160,000 > 150,000)
    # = 22,000, the lesser.
    filed = {"filed_federal_tax": 20_000, "filed_agi": 160_000}
    config(wizard, tax_tree(filed=filed))
    gains(wizard)
    rows = {r["line"]: r for r in call(wizard, "compare", YEAR_END)}
    target = rows["Safe-harbor payment target"]
    assert target["estimate"] == 22_000 and target["status"] == "ok", target
    # Prior AGI at or below 150,000: 100% of prior-year tax.
    config(wizard, tax_tree(filed={**filed, "filed_agi": 150_000}))
    rows = {r["line"]: r for r in call(wizard, "compare", YEAR_END)}
    assert rows["Safe-harbor payment target"]["estimate"] == 20_000
    # Current year lower: 90% of the current estimate.
    config(wizard, tax_tree(filed={**filed, "filed_federal_tax": 30_000}))
    rows = {r["line"]: r for r in call(wizard, "compare", YEAR_END)}
    assert abs(rows["Safe-harbor payment target"]["estimate"] - 23_022) <= 1


def test_safe_harbor_without_prior_year_is_unknown_and_listed(wizard: Wizard):
    config(wizard, tax_tree(filed={"filed_wages": 170_000}))
    gains(wizard)
    rows = {r["line"]: r for r in call(wizard, "compare", YEAR_END)}
    target = rows["Safe-harbor payment target"]
    assert target["estimate"] is None and target["status"] == "unknown"
    assert any("Safe-harbor" in r["input"] for r in call(wizard, "missing"))


def test_niit_warning_when_agi_exceeds_threshold(wizard: Wizard):
    # AGI 201,000: over the 200,000 single threshold, under the 250,000 MFJ one.
    config(
        wizard,
        tax_tree(profile={"year": 2026, "filing_status": "single", "state": "TX"}),
    )
    gains(wizard)
    niit = [r for r in call(wizard, "missing") if "NIIT" in r["effect"]]
    assert [r["effect"] for r in niit] == ["NIIT may apply; not computed"]
    config(wizard, tax_tree())
    assert not [r for r in call(wizard, "missing") if "NIIT" in r["effect"]]
