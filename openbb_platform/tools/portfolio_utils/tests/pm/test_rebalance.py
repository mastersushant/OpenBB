"""Tests for the PM rebalancing proposal and next actions (#1507, AC-16).

Synthetic fixtures only: an isolated SQLite sandbox under ``tmp_path``; the
package conftest installs the DB guard, so nothing touches MySQL, FMP or a
broker. PREVIEW ONLY: the proposal never places, exports or sends an order.
"""

# ruff: noqa: D103, F811
# pylint: disable=missing-function-docstring,redefined-outer-name,unused-import

from __future__ import annotations

import itertools
import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.importers import (
    ACTIVITY_TABLE,
    OPEN_LOTS_TABLE,
    REALIZED_TABLE,
)
from portfolio_utils.import_wizard.publish import HISTORY_COLUMNS
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import rebalance

from .test_drift import (  # noqa: F401  # pytest fixtures
    AS_OF,
    AUTH,
    POSITIONS,
    TOKEN,
    _item,
    add_positions,
    config_items,
    loaded,
    publish,
    target,
)

BROKER_ACCT = "Brokerage (****0001)"
ROTH_ACCT = "Roth IRA (****0003)"
SNAP = date(2026, 6, 30)
_seq = itertools.count(1)

# Growth 660 (VTI 640 taxable + FUNDX 20 Roth) vs 60 %; Income 340 vs 40 %.
TAXABLE_MIX = [
    (BROKER_ACCT, "VTI", 10, 640.0),
    (ROTH_ACCT, "FUNDX", 1, 20.0),
    (BROKER_ACCT, "BND", 10, 340.0),
]


def _row(table: str, **values: Any) -> dict[str, Any]:
    n = next(_seq)
    base = {
        "institution": "fidelity",
        "fingerprint": f"{n:064d}",
        "source_file_sha256": "0" * 64,
        "source_line": n,
        "import_receipt_id": "synthetic-receipt",
        "importer": "fidelity.synthetic",
        "importer_version": "1",
        "currency": "USD",
        "description": "",
        "cusip": "",
        "action_text": "",
    }
    base.update(values)
    return {c: base.get(c) for c in HISTORY_COLUMNS[table]}


def lot(value: str, gain: str | None, **kw: Any) -> dict[str, Any]:
    basis = None if gain is None else f"{float(value) - float(gain):.2f}"
    values = {
        "snapshot_date": SNAP.isoformat(),
        "account_name": BROKER_ACCT,
        "account_type": "taxable",
        "symbol": "VTI",
        "date_acquired": "2024-03-02",
        "quantity": "5",
        "cost_basis": basis,
        "current_value": value,
        "unrealized_gain": gain,
        "term": "LT",
    }
    values.update(kw)
    return _row(OPEN_LOTS_TABLE, **values)


def activity(account: str, action: str, day: date, **kw: Any) -> dict[str, Any]:
    values = {
        "account_name": account,
        "account_type": "taxable",
        "trade_date": day.isoformat(),
        "action": action,
        "action_text": action.upper(),
        "symbol": "VTI",
        "quantity": "1",
        "amount": "-100.00",
    }
    values.update(kw)
    return _row(ACTIVITY_TABLE, **values)


def prefs(**fields: float) -> list[dict]:
    return [
        _item("tax_input", {"year": 2026, "field": k, "value": v})
        for k, v in fields.items()
    ]


def history(tgt, **tables: list[dict[str, Any]]) -> None:
    tgt.publish([], [], [], {k: v for k, v in tables.items()})


def plan(tgt, **params: str) -> dict[str, Any]:
    params.setdefault("as_of", AS_OF)
    params.setdefault("group_by", "goal")
    return rebalance.proposal(tgt, params)


def trades(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in doc["rows"] if r["action"].startswith(("Sell", "Buy"))]


def taxable_case(tgt, extra=(), lots=None, acts=None) -> None:
    publish(tgt, config_items(extra=list(extra)))
    add_positions(tgt, TAXABLE_MIX)
    # Two VTI lots of 320 each: gain 160 and gain 32 (the lowest-gain lot).
    lots = (
        lots if lots is not None else [lot("320.00", "160.00"), lot("320.00", "32.00")]
    )
    tables = {OPEN_LOTS_TABLE: lots}
    if acts:
        tables[ACTIVITY_TABLE] = acts
    history(tgt, **tables)


# -- acceptance -----------------------------------------------------------------------
def test_sixty_forty_proposal_restores_band_prefers_ira_and_tax_is_zero(
    loaded,
) -> None:
    doc = plan(loaded)
    sells = [r for r in trades(doc) if r["action"].startswith("Sell")]
    buys = [r for r in trades(doc) if r["action"].startswith("Buy")]
    assert [(r["account"], r["symbol"], r["amount"]) for r in sells] == [
        (ROTH_ACCT, "FUNDX", 60.0)
    ]
    assert sells[0]["est_tax"] == 0.0 and sells[0]["tax_type"] == "tax_free"
    assert [(r["account"], r["symbol"], r["amount"]) for r in buys] == [
        (ROTH_ACCT, "BND", 60.0)
    ]
    assert doc["est_tax_total"] == 0.0  # the fixture's tax: IRA only
    after = {a["group"]: a for a in doc["after"]}
    assert after["Growth"]["drift_pp"] == 0.0
    assert all(a["band_status"] == "in band" for a in doc["after"])
    assert doc["status"] == "ok"


def test_taxable_sale_takes_the_lowest_gain_lot_with_the_fixture_tax(target) -> None:
    taxable_case(target, prefs(rebalance_sell_taxable=1, ltcg_rate=15, stcg_rate=30))
    doc = plan(target)
    sells = [r for r in trades(doc) if r["action"].startswith("Sell")]
    # The IRA first (20), then 40 of the gain-32 lot: gain 4.00, tax 15 % = 0.60.
    assert [(r["account"], r["symbol"], r["amount"]) for r in sells] == [
        (ROTH_ACCT, "FUNDX", 20.0),
        (BROKER_ACCT, "VTI", 40.0),
    ]
    assert sells[1]["realized_gain"] == 4.0 and sells[1]["est_tax"] == 0.6
    assert doc["est_tax_total"] == 0.6
    buys = [r for r in trades(doc) if r["action"].startswith("Buy")]
    assert sum(r["amount"] for r in buys) == 60.0
    assert all(a["band_status"] == "in band" for a in doc["after"])


def test_taxable_sales_are_off_unless_the_owner_allows_them(target) -> None:
    taxable_case(target)
    doc = plan(target)
    sells = [r for r in trades(doc) if r["action"].startswith("Sell")]
    assert [(r["account"], r["amount"]) for r in sells] == [(ROTH_ACCT, 20.0)]
    (cannot,) = [r for r in doc["rows"] if r["action"] == "cannot propose"]
    assert cannot["amount"] == 40.0
    assert "rebalance_sell_taxable" in cannot["reason"]
    assert doc["status"] == "partial"


def test_unknown_tax_rate_leaves_the_tax_unknown_not_zero(target) -> None:
    taxable_case(target, prefs(rebalance_sell_taxable=1))
    doc = plan(target)
    taxable = [r for r in trades(doc) if r["action"] == "Sell (taxable)"]
    assert taxable[0]["est_tax"] is None and "ltcg_rate" in taxable[0]["tax_note"]
    assert doc["est_tax_total"] is None


def test_wash_sale_flagged_loss_lot_is_avoided(target) -> None:
    buy = activity(ROTH_ACCT, "buy", SNAP + timedelta(days=-9), account_type="roth")
    taxable_case(
        target,
        prefs(rebalance_sell_taxable=1, ltcg_rate=15),
        lots=[lot("320.00", "-10.00"), lot("320.00", "64.00")],
        acts=[buy],
    )
    doc = plan(target)
    taxable = [r for r in trades(doc) if r["action"] == "Sell (taxable)"]
    # The loss lot would be a wash sale (VTI bought 9 days before): skipped.
    assert [r["realized_gain"] for r in taxable] == [8.0]
    assert any("wash-sale" in n for n in doc["notes"])


def test_gains_budget_is_respected(target) -> None:
    acts = [activity(BROKER_ACCT, "dividend", date(2026, 2, 1), quantity="0")]
    taxable_case(
        target,
        prefs(rebalance_sell_taxable=1, ltcg_rate=15, gains_budget=2),
        acts=acts,
    )
    doc = plan(target)
    assert not [r for r in trades(doc) if r["action"] == "Sell (taxable)"]
    (cannot,) = [r for r in doc["rows"] if r["action"] == "cannot propose"]
    assert "gains budget" in cannot["reason"] and cannot["amount"] == 40.0


def test_new_cash_goes_first_and_avoids_sales(target) -> None:
    publish(target, config_items(extra=prefs(rebalance_new_cash=150)))
    add_positions(target)
    doc = plan(target)
    # Total 1150: Income target 460 (+120) and Growth 690 (+30): no sale at all.
    assert all(r["action"] == "Buy (new cash)" for r in trades(doc))
    assert {r["symbol"]: r["amount"] for r in trades(doc)} == {
        "BND": 120.0,
        "VTI": 30.0,
    }
    assert doc["est_tax_total"] == 0.0


@pytest.mark.parametrize(
    ("setup", "needle"),
    [
        ("no_targets", "target"),
        ("no_positions", "unknown"),
        ("unknown_value", "unknown value"),
    ],
)
def test_unknown_inputs_cannot_propose(target, setup, needle) -> None:
    if setup == "no_targets":
        publish(target, config_items(bands=[]))
        add_positions(target)
    elif setup == "no_positions":
        publish(target)
    else:
        publish(target)
        add_positions(
            target, [*POSITIONS, (BROKER_ACCT, "VXUS", 3, 0.0)]
        )  # 0 = unknown
    doc = plan(target)
    assert not trades(doc)
    (row,) = doc["rows"]
    assert row["action"] == "cannot propose" and needle in row["reason"]
    assert row["amount"] is None and row["est_tax"] is None


def test_in_band_needs_no_trade(target) -> None:
    publish(target)
    add_positions(
        target, [(BROKER_ACCT, "VTI", 10, 620.0), (ROTH_ACCT, "BND", 1, 380.0)]
    )
    doc = plan(target)
    assert not trades(doc)
    assert doc["rows"][0]["action"] == "no action"


def test_account_labels_and_groups_are_masked(target) -> None:
    long_acct = "Brokerage 1234-5678"
    publish(target)
    add_positions(target, [(long_acct, "VTI", 10, 700.0), (ROTH_ACCT, "BND", 1, 300.0)])
    text = repr(plan(target)) + repr(rebalance.next_actions(target, {"as_of": AS_OF}))
    assert "1234-5678" not in text and "12345678" not in text


def test_logs_carry_counts_only(loaded, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="portfolio_utils.pm"):
        plan(loaded)
        rebalance.next_actions(loaded, {"as_of": AS_OF})
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "rebalance" in text
    for secret in ("FUNDX", "BND", "Roth", "Growth", "60.0", "****"):
        assert secret not in text


# -- next actions ----------------------------------------------------------------------
def test_next_actions_rank_drift_basis_harvest_and_stale(target) -> None:
    publish(target)
    add_positions(target, POSITIONS, snapshot="2026-01-02")  # stale by July
    lots = [
        lot("600.00", None),  # no basis
        lot("340.00", "-25.00", symbol="BND", date_acquired="2025-01-02"),
    ]
    acts = [
        activity(BROKER_ACCT, "dividend", SNAP - timedelta(days=90), quantity="0"),
        activity(BROKER_ACCT, "dividend", SNAP + timedelta(days=31), quantity="0"),
    ]
    history(target, **{OPEN_LOTS_TABLE: lots, ACTIVITY_TABLE: acts})
    rows = rebalance.next_actions(target, {"as_of": AS_OF, "group_by": "goal"})
    rules = [r["rule"] for r in rows]
    assert rules.index("drift") < rules.index("missing basis") < rules.index("harvest")
    assert "stale" in rules
    assert [r["rank"] for r in rows] == list(range(1, len(rows) + 1))
    (drift_row,) = [r for r in rows if r["rule"] == "drift"]
    assert "Growth" in drift_row["action"] and "+6.0 pp" in drift_row["detail"]
    (harvest,) = [r for r in rows if r["rule"] == "harvest"]
    assert "BND" in harvest["action"]


def test_next_actions_unknown_when_nothing_is_known(target) -> None:
    rows = rebalance.next_actions(target, {"as_of": AS_OF})
    assert rows and all(r["status"] != "ok" for r in rows)


# -- HTTP, manifest and "no orders" -------------------------------------------------------
@pytest.fixture
def client(tmp_path: Path, monkeypatch, loaded) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    return TestClient(create_app(Wizard(store, loaded)))


@pytest.mark.parametrize("url", ["/pm/rebalance_preview", "/pm/next_actions"])
def test_routes_are_token_gated(client: TestClient, monkeypatch, url) -> None:
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    ok = client.get(url, headers=AUTH, params={"as_of": AS_OF})
    assert ok.status_code == 200 and isinstance(ok.json(), list)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


def test_http_rebalance_preview_rows(client: TestClient) -> None:
    rows = client.get(
        "/pm/rebalance_preview",
        headers=AUTH,
        params={"as_of": AS_OF, "group_by": "goal"},
    ).json()
    assert [r["action"] for r in rows if r["action"].startswith("Sell")] == [
        "Sell (tax-advantaged)"
    ]
    assert rows[-1]["action"] == "Total" and rows[-1]["est_tax"] == 0.0
    bad = client.get("/pm/rebalance_preview", headers=AUTH, params={"group_by": "nope"})
    assert bad.status_code == 422


ORDER_WORDS = re.compile(r"order|execute|submit|broker|trade(?!_preview)", re.I)


def test_no_order_endpoint_exists(client: TestClient) -> None:
    app = client.app
    paths = {(r.path, m) for r in app.routes for m in getattr(r, "methods", ())}
    assert not [p for p, _ in paths if ORDER_WORDS.search(p)]
    pm_writes = [p for p, m in paths if p.startswith("/pm") and m != "GET"]
    assert not pm_writes
    source = Path(rebalance.__file__).read_text(encoding="utf-8")
    assert not re.search(r"place_order|submit_order|\.post\(|requests\.|httpx", source)


def test_manifest_serves_the_two_widgets_without_mock() -> None:
    served = widgets_manifest()
    for wid, endpoint in (
        ("pm_al_rebal", "pm/rebalance_preview"),
        ("pm_ov_actions", "pm/next_actions"),
    ):
        spec = served[wid]
        assert spec["endpoint"] == endpoint
        assert "MOCK" not in spec["name"] and spec["type"] == "table"
        names = {p["paramName"] for p in spec["params"]}
        assert {"household_id", "account_scope", "as_of", "group_by"} <= names


def test_no_counterpart_bucket_trades_nothing(target) -> None:
    # 500 of an unmapped fund (no target): both targeted buckets are under,
    # and nothing with a target is over, so there is nothing to sell.
    publish(target)
    add_positions(target, [*POSITIONS, (BROKER_ACCT, "XYZQ", 5, 500.0)])
    doc = plan(target)
    assert not trades(doc)
    (row,) = doc["rows"]
    assert row["action"] == "cannot propose" and "counterpart" in row["reason"]
    assert row["amount"] == 500.0


# -- review fixes: wash sales on buys, tax-type pivot, bad inputs (#1507) ----------
IRA_ACCT = "Rollover IRA (****0004)"


def goal_case(tgt, extra=(), realized_rows=()) -> None:
    """College 30 / Retirement 70 (band 5).

    VTI 50 taxable (College, a loss lot) and VTI 50 in an IRA (Retirement):
    College sells 20 of VTI at a loss and Retirement buys 20.
    """
    accounts = [
        ("Brokerage ****0001", "brokerage", "taxable", "College"),
        ("Rollover IRA ****0004", "retirement", "tax_deferred", "Retirement"),
    ]
    items = (
        [
            _item(
                "account",
                {
                    "label": label,
                    "institution": "fidelity",
                    "type": kind,
                    "tax_type": tax,
                    "goal": goal,
                },
            )
            for label, kind, tax, goal in accounts
        ]
        + [_item("goal", {"name": g}) for g in ("College", "Retirement")]
        + [
            _item(
                "target_band",
                {"dimension": "goal", "bucket": g, "target_pct": pct, "band_pp": 5},
            )
            for g, pct in (("College", 30), ("Retirement", 70))
        ]
        + prefs(rebalance_sell_taxable=1, ltcg_rate=15)
        + list(extra)
    )
    publish(tgt, items)
    add_positions(tgt, [(BROKER_ACCT, "VTI", 5, 50.0), (IRA_ACCT, "VTI", 5, 50.0)])
    tables = {OPEN_LOTS_TABLE: [lot("50.00", "-10.00")]}
    if realized_rows:
        tables[REALIZED_TABLE] = list(realized_rows)
    history(tgt, **tables)


def realized(symbol: str, sold: date, gain: str, **kw: Any) -> dict[str, Any]:
    values = {
        "account_name": BROKER_ACCT,
        "account_type": "taxable",
        "symbol": symbol,
        "quantity": "1",
        "date_acquired": "2025-01-02",
        "date_sold": sold.isoformat(),
        "proceeds": "100.00",
        "cost_basis": f"{100 - float(gain):.2f}",
        "gain": gain,
        "term": "LT",
    }
    values.update(kw)
    return _row(REALIZED_TABLE, **values)


def test_buy_of_a_security_sold_at_a_loss_in_the_plan_is_flagged(target) -> None:
    goal_case(target)
    doc = plan(target)
    (sell,) = [r for r in trades(doc) if r["action"] == "Sell (taxable)"]
    assert sell["symbol"] == "VTI" and sell["realized_gain"] == -4.0
    (buy,) = [r for r in trades(doc) if r["action"] == "Buy"]
    # No replacement in the owner map: the buy stays but carries the flag.
    assert buy["symbol"] == "VTI" and buy["amount"] == 20.0
    assert buy["wash_sale"] and buy["wash_sale"].startswith("flagged")
    assert "loss sale" in buy["wash_sale"]
    assert sell["wash_sale"] and sell["wash_sale"].startswith("flagged")
    assert any("wash sale" in n for n in doc["notes"])


def test_buy_takes_the_owner_replacement_not_a_substantially_identical_one(
    target,
) -> None:
    rep = _item(
        "tlh_replacement",
        {"symbol": "VTI", "replacements": ["ITOT", "SCHB"], "identical": ["ITOT"]},
    )
    goal_case(target, extra=[rep])
    doc = plan(target)
    (buy,) = [r for r in trades(doc) if r["action"] == "Buy"]
    # ITOT is substantially identical to VTI (owner map): SCHB is bought.
    assert buy["symbol"] == "SCHB" and buy["amount"] == 20.0
    assert buy["wash_sale"] and buy["wash_sale"].startswith("avoided")
    (sell,) = [r for r in trades(doc) if r["action"] == "Sell (taxable)"]
    assert not (sell["wash_sale"] or "").startswith("flagged")


@pytest.mark.parametrize(
    ("days", "gain", "flagged"),
    [(10, "-15.00", True), (45, "-15.00", False), (10, "5.00", False)],
)
def test_buy_after_a_recent_realized_loss_sale_is_flagged(
    loaded, days, gain, flagged
) -> None:
    # The 60/40 plan buys BND in the Roth; BND was sold in the taxable account.
    sold = date.fromisoformat(AS_OF) - timedelta(days=days)
    history(loaded, **{REALIZED_TABLE: [realized("BND", sold, gain)]})
    doc = plan(loaded)
    (buy,) = [r for r in trades(doc) if r["action"] == "Buy"]
    assert buy["symbol"] == "BND"
    hit = bool(buy["wash_sale"] and buy["wash_sale"].startswith("flagged"))
    assert hit is flagged
    if flagged:
        assert "realized" in buy["wash_sale"]


def test_tax_type_pivot_cannot_propose(loaded) -> None:
    doc = plan(loaded, group_by="account")
    assert not trades(doc)
    (row,) = doc["rows"]
    assert row["action"] == "cannot propose"
    assert row["reason"] == (
        "cannot propose: the tax-type mix changes only through contributions "
        "or withdrawals"
    )


def test_non_numeric_tax_input_is_a_config_error_503(client, loaded) -> None:
    bad = _item("tax_input", {"year": 2026, "field": "ltcg_rate", "value": "abc"})
    publish(loaded, config_items(extra=[bad]), as_of="2026-02-01")
    with pytest.raises(rebalance.ConfigError):
        plan(loaded)
    res = client.get("/pm/rebalance_preview", headers=AUTH, params={"as_of": AS_OF})
    assert res.status_code == 503
    assert "ltcg_rate" in res.json()["detail"]["message"]
    assert "abc" not in res.text
