"""Tax lots, gains budget and harvest candidates (#1506, AC-15). Synthetic only.

The publish target is a SQLite sandbox in ``tmp_path``; nothing here touches
MySQL (the package conftest also installs the DB guard). Rows are published
through ``SqlTarget.publish`` exactly as an accepted import would write them.
"""

# ruff: noqa: D103

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import tax_lots
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.importers import (
    ACTIVITY_TABLE,
    OPEN_LOTS_TABLE,
    REALIZED_TABLE,
)
from portfolio_utils.import_wizard.publish import HISTORY_COLUMNS, sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest

FIX = Path(__file__).parent / "fixtures"
TEMPLATES = (
    Path(__file__).resolve().parents[5] / "deploy" / "docker" / "advisor-templates"
)
AS_OF = date(2026, 11, 30)
OWNER = "Synthetic Owner"
TAXABLE = "Individual (****0011)"
ROTH = "ROTH IRA (****0022)"
OTHER = "Joint (****0033)"
TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
_seq = iter(range(1, 10_000))


@pytest.fixture
def wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    target = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, target)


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


def lot(account: str = TAXABLE, **kw: Any) -> dict[str, Any]:
    values = {
        "snapshot_date": AS_OF.isoformat(),
        "account_name": account,
        "account_type": "taxable",
        "symbol": "STMK",
        "description": "SYNTHETIC TOTAL MARKET ETF",
        "date_acquired": "2026-03-02",
        "quantity": "5",
        "cost_basis": "1550.00",
        "cost_per_share": "310.00",
        "current_value": "1500.00",
        "unrealized_gain": "-50.00",
        "term": "ST",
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
        "symbol": "STMK",
        "quantity": "1.5",
        "amount": "-450.00",
    }
    values.update(kw)
    return _row(ACTIVITY_TABLE, **values)


def realized(term: str, gain: str | None, sold: str, **kw: Any) -> dict[str, Any]:
    values = {
        "account_name": TAXABLE,
        "account_type": "taxable",
        "symbol": "SGRO",
        "quantity": "1",
        "date_acquired": "2025-01-02",
        "date_sold": sold,
        "proceeds": "100.00",
        "cost_basis": None if gain is None else "50.00",
        "gain": gain,
        "term": term,
    }
    values.update(kw)
    return _row(REALIZED_TABLE, **values)


def publish(wizard: Wizard, owners: tuple[str, ...] = (TAXABLE, ROTH), **history):
    links = [(acct, OWNER) for acct in owners]
    wizard.target.publish([], [], links, {k: v for k, v in history.items()})


def config(wizard: Wizard, budget: float | None = 15000.0, **extra: Any) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    if budget is not None:
        tree["tax_inputs"] = [{"year": 2026, "field": "gains_budget", "value": budget}]
    tree.update(extra)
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


def candidates(wizard: Wizard, **kw: Any) -> list[dict[str, Any]]:
    params = {"owner": OWNER, "account": "", "as_of": AS_OF, "household": ""}
    params.update(kw)
    return tax_lots.harvest_candidates(wizard.target, **params)


def budget(wizard: Wizard, **kw: Any) -> dict[str, dict[str, Any]]:
    params = {"owner": OWNER, "account": "", "as_of": AS_OF, "household": ""}
    params.update(kw)
    return {m["label"]: m for m in tax_lots.gains_budget(wizard.target, **params)}


def full_activity(account: str) -> dict[str, Any]:
    """Return an old activity row, so the account's history covers the window."""
    return activity(account, "dividend", AS_OF - timedelta(days=90), quantity="0")


def full_window(account: str) -> list[dict[str, Any]]:
    """Activity rows on both sides of the +/-30 day wash window."""
    after = activity(account, "dividend", AS_OF + timedelta(days=31), quantity="0")
    return [full_activity(account), after]


# ---------------------------------------------------------------------------
# Acceptance
# ---------------------------------------------------------------------------


def test_reinvestment_in_another_account_ten_days_before_flags_wash_sale(
    wizard: Wizard,
) -> None:
    """Acceptance 1: a loss lot plus a reinvestment 10 days earlier elsewhere."""
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "reinvestment", AS_OF - timedelta(days=10)),
        ],
    )
    (row,) = candidates(wizard)
    assert row["symbol"] == "STMK" and row["loss"] == pytest.approx(-50.0)
    assert row["wash_sale_flag"] is True
    assert row["wash_sale"].startswith("flagged: reinvestment")
    assert row["wash_sale_account"] == ROTH
    assert row["wash_sale_buy_date"] == (AS_OF - timedelta(days=10)).isoformat()
    assert row["basis_status"] == "known"


def test_missing_basis_shows_basis_unknown_and_links_the_document(
    wizard: Wizard,
) -> None:
    """Acceptance 2: a lot without basis is listed as basis unknown."""
    publish(
        wizard,
        open_lots=[lot(cost_basis=None, cost_per_share=None, unrealized_gain=None)],
        account_activity=[full_activity(TAXABLE), full_activity(ROTH)],
    )
    (row,) = candidates(wizard)
    assert row["basis_status"] == "basis unknown"
    assert row["loss"] is None and row["cost_basis"] is None  # never a made-up 0
    assert "Unrealized gain/loss by lot" in row["missing_document"]
    assert row["document_link"] == "import-wizard:fidelity/unrealized_lots"


# ---------------------------------------------------------------------------
# Wash-sale matching
# ---------------------------------------------------------------------------


def test_no_buys_in_window_is_clear(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "reinvestment", AS_OF - timedelta(days=31)),
            activity(ROTH, "dividend", AS_OF - timedelta(days=5), quantity="0"),
        ],
    )
    (row,) = candidates(wizard)
    assert row["wash_sale_flag"] is False
    assert row["wash_sale"].startswith("clear")


def test_window_edge_thirty_days_is_included(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "buy", AS_OF - timedelta(days=30)),
        ],
    )
    assert candidates(wizard)[0]["wash_sale_flag"] is True


def test_the_lots_own_purchase_does_not_flag_it(wizard: Wizard) -> None:
    bought = AS_OF - timedelta(days=12)
    publish(
        wizard,
        open_lots=[lot(date_acquired=bought.isoformat())],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(TAXABLE, "buy", bought),
        ],
    )
    assert candidates(wizard)[0]["wash_sale_flag"] is False


def test_substring_symbols_never_match(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "buy", AS_OF - timedelta(days=3), symbol="STMKX"),
            activity(ROTH, "buy", AS_OF - timedelta(days=3), symbol="TMK"),
        ],
    )
    assert candidates(wizard)[0]["wash_sale_flag"] is False


def test_substantially_identical_only_via_the_owner_map(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "buy", AS_OF - timedelta(days=4), symbol="SIDX"),
        ],
    )
    assert candidates(wizard)[0]["wash_sale_flag"] is False  # no map: not identical
    config(
        wizard,
        tlh_replacements=[
            {"symbol": "STMK", "replacements": ["SALT"], "identical": ["SIDX"]}
        ],
    )
    (row,) = candidates(wizard)
    assert row["wash_sale_flag"] is True
    assert row["replacement"] == "SALT"


def test_identical_mapping_is_symmetric(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "buy", AS_OF - timedelta(days=4), symbol="SIDX"),
        ],
    )
    config(
        wizard,
        tlh_replacements=[
            {"symbol": "SIDX", "replacements": ["SALT"], "identical": ["STMK"]}
        ],
    )
    assert candidates(wizard)[0]["wash_sale_flag"] is True


def test_accounts_of_other_owners_do_not_count(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(OTHER, "buy", AS_OF - timedelta(days=2)),
        ],
    )
    wizard.target.publish([], [], [(OTHER, "Other Owner")], {})
    assert candidates(wizard)[0]["wash_sale_flag"] is False


def test_account_scope_still_checks_every_owner_account(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "reinvestment", AS_OF - timedelta(days=10)),
        ],
    )
    (row,) = candidates(wizard, account=TAXABLE)
    assert row["wash_sale_flag"] is True


def test_uncovered_accounts_make_the_check_unknown(wizard: Wizard) -> None:
    publish(wizard, open_lots=[lot()], account_activity=[full_activity(TAXABLE)])
    (row,) = candidates(wizard)
    assert row["wash_sale_flag"] is None
    assert row["wash_sale"].startswith("unknown")


# ---------------------------------------------------------------------------
# Candidate selection and states
# ---------------------------------------------------------------------------


def test_gains_and_tax_advantaged_lots_are_not_candidates(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[
            lot(unrealized_gain="500.00", current_value="3000.00", cost_basis="2500"),
            lot(account=ROTH, account_type="tax_free"),
        ],
        account_activity=[full_activity(TAXABLE), full_activity(ROTH)],
    )
    (row,) = candidates(wizard)
    assert row["status"] == "zero" and row["loss"] is None


def test_no_lots_imported_is_unknown(wizard: Wizard) -> None:
    publish(wizard, account_activity=[full_activity(TAXABLE)])
    (row,) = candidates(wizard)
    assert row["status"] == "unknown"
    assert row["document_link"] == "import-wizard:fidelity/unrealized_lots"


def test_unreadable_tables_are_unavailable(wizard: Wizard, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr(wizard.target, "query", boom)
    (row,) = candidates(wizard)
    assert row["status"] == "unavailable"
    kpis = budget(wizard)
    assert {m["status"] for m in kpis.values()} == {"unavailable"}


def test_old_snapshot_is_stale(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot(snapshot_date="2026-10-01")],
        account_activity=[full_activity(TAXABLE), full_activity(ROTH)],
    )
    (row,) = candidates(wizard)
    assert row["status"] == "stale"


def test_latest_snapshot_per_account_wins(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[
            lot(snapshot_date="2026-11-01", symbol="SOLD"),
            lot(snapshot_date=AS_OF.isoformat()),
        ],
        account_activity=[full_activity(TAXABLE), full_activity(ROTH)],
    )
    assert [r["symbol"] for r in candidates(wizard)] == ["STMK"]


def test_wizard_lots_doc_positions_are_a_fallback_and_zero_basis_is_unknown(
    wizard: Wizard,
) -> None:
    position = {
        "snapshot_date": AS_OF.isoformat(),
        "account_name": TAXABLE,
        "basket_name": "",
        "symbol": "SLOT",
        "description": "SYNTHETIC LOT CORP",
        "acquired": "2026-02-01",
        "term": "Short",
        "total_gain_loss": 0.0,
        "pct_gain_loss": 0.0,
        "current_value": 900.0,
        "quantity": 3.0,
        "avg_cost_basis": 0.0,
        "cost_basis_total": 0.0,
        "transfer_avail_date": None,
        "share_source": "",
        "grant_date": None,
    }
    loss = dict(position, symbol="SLOS", cost_basis_total=1000.0, total_gain_loss=-100)
    wizard.target.publish([position, loss], [], [(TAXABLE, OWNER)])
    rows = {r["symbol"]: r for r in candidates(wizard)}
    assert rows["SLOS"]["loss"] == pytest.approx(-100.0)
    assert rows["SLOS"]["term"] == "ST"
    assert rows["SLOT"]["basis_status"] == "basis unknown"
    assert rows["SLOT"]["document_link"] == "import-wizard:fidelity/lots"


def test_account_labels_are_masked_on_the_way_out(wizard: Wizard) -> None:
    long_label = "Brokerage 1234-5678-9012"
    publish(
        wizard,
        owners=(long_label,),
        open_lots=[lot(account=long_label)],
        account_activity=[full_activity(long_label)],
    )
    (row,) = candidates(wizard)
    assert sum(ch.isdigit() for ch in row["account"]) <= 4
    assert "****9012" in row["account"]


def test_unmapped_owner_is_unknown(wizard: Wizard) -> None:
    publish(wizard, open_lots=[lot()])
    (row,) = candidates(wizard, owner="Nobody")
    assert row["status"] == "unknown"


# ---------------------------------------------------------------------------
# Gains budget KPIs
# ---------------------------------------------------------------------------


def test_budget_from_realized_ytd_and_owner_config(wizard: Wizard) -> None:
    publish(
        wizard,
        realized_lots=[
            realized("ST", "1240.00", "2026-03-01"),
            realized("LT", "8910.00", "2026-06-01"),
            realized("LT", "999.00", "2025-12-31"),  # last year: not YTD
            realized("ST", "77.00", "2026-04-01", account_name=ROTH,
                     account_type="tax_free"),  # fmt: skip
        ],
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(TAXABLE, "sell", AS_OF - timedelta(days=3), quantity="-1"),
        ],
    )
    config(wizard)
    kpis = budget(wizard)
    assert kpis["Realized ST gains YTD"]["amount"] == pytest.approx(1240.0)
    assert kpis["Realized LT gains YTD"]["amount"] == pytest.approx(8910.0)
    assert kpis["Harvestable losses"]["amount"] == pytest.approx(-50.0)
    assert kpis["Gains budget left"]["amount"] == pytest.approx(15000 - 10150)
    assert kpis["Gains budget left"]["status"] == "ok"


def test_budget_not_configured_is_unknown_not_zero(wizard: Wizard) -> None:
    publish(wizard, realized_lots=[realized("ST", "10.00", "2026-03-01")])
    config(wizard, budget=None)
    left = budget(wizard)["Gains budget left"]
    assert left["status"] == "unknown" and left["amount"] is None
    assert budget(wizard, household="nope")["Gains budget left"]["amount"] is None


def test_no_sales_in_imported_activity_is_a_real_zero(wizard: Wizard) -> None:
    publish(
        wizard,
        account_activity=[
            activity(TAXABLE, "dividend", date(2026, 1, 5), quantity="0"),
            activity(TAXABLE, "buy", AS_OF - timedelta(days=2)),
        ],
    )
    st = budget(wizard)["Realized ST gains YTD"]
    assert st["status"] == "zero" and st["amount"] == 0


def test_nothing_imported_is_unknown(wizard: Wizard) -> None:
    publish(wizard)
    kpis = budget(wizard)
    assert kpis["Realized ST gains YTD"]["status"] == "unknown"
    assert kpis["Realized ST gains YTD"]["amount"] is None
    assert kpis["Harvestable losses"]["status"] == "unknown"


def test_sales_without_realized_import_are_unknown(wizard: Wizard) -> None:
    publish(
        wizard,
        account_activity=[
            activity(TAXABLE, "sell", AS_OF - timedelta(days=3), quantity="-1"),
        ],
    )
    assert budget(wizard)["Realized LT gains YTD"]["status"] == "unknown"


def test_realized_basis_unknown_is_partial(wizard: Wizard) -> None:
    publish(
        wizard,
        realized_lots=[
            realized("ST", "100.00", "2026-03-01"),
            realized("ST", None, "2026-11-20"),
        ],
    )
    st = budget(wizard)["Realized ST gains YTD"]
    assert st["status"] == "partial" and st["amount"] == pytest.approx(100.0)
    assert "basis unknown" in st["note"]


def test_old_realized_data_is_stale(wizard: Wizard) -> None:
    publish(wizard, realized_lots=[realized("ST", "100.00", "2026-03-01")])
    assert budget(wizard)["Realized ST gains YTD"]["status"] == "stale"


def test_wash_flagged_losses_are_not_harvestable(wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "reinvestment", AS_OF - timedelta(days=10)),
        ],
    )
    harvest = budget(wizard)["Harvestable losses"]
    assert harvest["amount"] == 0 and harvest["status"] == "zero"


# ---------------------------------------------------------------------------
# Owner inputs: templates and CSV import
# ---------------------------------------------------------------------------


def test_tlh_replacements_csv_template_imports(wizard: Wizard) -> None:
    config(wizard)
    data = (TEMPLATES / "tlh_replacements.csv").read_bytes()
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner",
            doc_type="tlh_replacements_csv",
            filename="tlh_replacements.csv",
            data=data,
            as_of=date(2026, 2, 1),
        )
    )
    state = wizard.process(upload_id)
    assert state["state"] == "blocked", state.get("reason")
    assert {r["values"]["kind"] for r in state["records"]} == {"tlh_replacement"}
    wizard.accept(upload_id)
    cfg = tax_lots.load_config(wizard.target, "", AS_OF)
    assert cfg.status == "ok" and cfg.replacements
    assert cfg.budget == pytest.approx(15000.0)  # carried over from v1


def test_tax_inputs_csv_template_imports(wizard: Wizard) -> None:
    config(wizard, budget=None)
    data = (TEMPLATES / "tax_inputs.csv").read_bytes()
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner",
            doc_type="tax_inputs_csv",
            filename="tax_inputs.csv",
            data=data,
            as_of=date(2026, 2, 1),
        )
    )
    state = wizard.process(upload_id)
    assert state["state"] == "blocked", state.get("reason")
    wizard.accept(upload_id)
    assert tax_lots.load_config(wizard.target, "", AS_OF).budget is not None


# ---------------------------------------------------------------------------
# HTTP: token gate, manifest, logs
# ---------------------------------------------------------------------------


@pytest.fixture
def client(wizard: Wizard, monkeypatch) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    return TestClient(create_app(wizard))


@pytest.mark.parametrize(
    "route", ["/pm/tax/gains_budget", "/pm/tax/harvest_candidates"]
)
def test_tax_routes_are_token_gated(client: TestClient, monkeypatch, route: str):
    assert client.get(route).status_code == 403
    assert client.get(route, headers={"Authorization": "Bearer x"}).status_code == 403
    assert client.get(route, headers=AUTH).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    blocked = client.get(route, headers=AUTH)
    assert blocked.status_code == 503 and "not configured" in blocked.json()["detail"]


def test_routes_pass_the_header_context(client: TestClient, wizard: Wizard) -> None:
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "reinvestment", AS_OF - timedelta(days=10)),
        ],
    )
    params = {"owner": OWNER, "snapshot_date": AS_OF.isoformat()}
    rows = client.get("/pm/tax/harvest_candidates", params=params, headers=AUTH)
    assert rows.json()[0]["wash_sale_flag"] is True
    kpis = client.get("/pm/tax/gains_budget", params=params, headers=AUTH).json()
    assert [k["label"] for k in kpis] == list(tax_lots.KPI_LABELS)


def test_manifest_serves_real_tax_widgets() -> None:
    served = widgets_manifest()
    for wid, endpoint in (
        ("pm_tx_kpis", "pm/tax/gains_budget"),
        ("pm_tx_tlh", "pm/tax/harvest_candidates"),
    ):
        assert served[wid]["endpoint"] == endpoint
        assert "MOCK" not in served[wid]["name"]
        names = {p["paramName"] for p in served[wid]["params"]}
        assert {"owner", "account", "snapshot_date", "household_id"} <= names


def test_logs_carry_counts_only(wizard: Wizard, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="portfolio_utils.import_wizard")
    publish(
        wizard,
        open_lots=[lot()],
        account_activity=[
            *full_window(TAXABLE),
            *full_window(ROTH),
            activity(ROTH, "reinvestment", AS_OF - timedelta(days=10)),
        ],
    )
    caplog.clear()
    candidates(wizard)
    budget(wizard)
    for secret in ("STMK", "0011", "0022", "1550", "Synthetic Owner"):
        assert secret not in caplog.text


def test_group_by_account_orders_rows_by_account(wizard: Wizard) -> None:
    publish(
        wizard,
        owners=(TAXABLE, OTHER),
        open_lots=[
            lot(account=TAXABLE, unrealized_gain="-10.00"),
            lot(account=OTHER, unrealized_gain="-90.00"),
        ],
    )
    params = {"owner": OWNER, "account": "", "as_of": AS_OF, "household": ""}
    by_loss = tax_lots.harvest_candidates(wizard.target, **params)
    assert [r["account"] for r in by_loss] == [OTHER, TAXABLE]
    by_account = tax_lots.harvest_candidates(
        wizard.target, **params, group_by="account"
    )
    assert [r["account"] for r in by_account] == [TAXABLE, OTHER]


# ---------------------------------------------------------------------------
# Review fixes (#1506): window end, tax types, missing-basis count, unknowns
# ---------------------------------------------------------------------------

IRA = "Rollover IRA ****0044"


def test_activity_ending_inside_the_window_is_never_clear(wizard: Wizard) -> None:
    as_of = date(2026, 6, 30)
    rows = []
    for acct in (TAXABLE, ROTH):
        rows.append(activity(acct, "dividend", date(2026, 3, 1), quantity="0"))
        rows.append(activity(acct, "dividend", date(2026, 7, 5), quantity="0"))
    publish(
        wizard,
        open_lots=[lot(snapshot_date=as_of.isoformat())],
        account_activity=rows,
    )
    (row,) = candidates(wizard, as_of=as_of)
    assert row["wash_sale_flag"] is None
    assert not row["wash_sale"].startswith("clear")
    assert row["wash_sale"].startswith("partial through 2026-07-05")


def _ira_config(wizard: Wizard) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    ira = dict(tree["accounts"][0], label=IRA, tax_type="tax_deferred")
    config(wizard, accounts=[*tree["accounts"], ira])


def test_realized_gains_in_configured_tax_deferred_accounts_are_excluded(
    wizard: Wizard,
) -> None:
    publish(
        wizard,
        owners=(TAXABLE, ROTH, IRA),
        realized_lots=[
            realized("ST", "100.00", "2026-11-20"),
            realized("ST", "5000.00", "2026-11-21", account_name=IRA,
                     account_type="unknown"),  # fmt: skip
        ],
    )
    _ira_config(wizard)
    st = budget(wizard)["Realized ST gains YTD"]
    assert st["amount"] == pytest.approx(100.0)
    assert st["note"].startswith("1 sales YTD")


def test_sells_in_configured_tax_deferred_accounts_are_not_taxable_sales(
    wizard: Wizard,
) -> None:
    publish(
        wizard,
        owners=(TAXABLE, ROTH, IRA),
        account_activity=[
            activity(TAXABLE, "dividend", date(2026, 11, 1), quantity="0"),
            activity(IRA, "sell", date(2026, 11, 20), quantity="-1",
                     account_type="unknown"),  # fmt: skip
        ],
    )
    _ira_config(wizard)
    st = budget(wizard)["Realized ST gains YTD"]
    assert st["status"] == "zero" and st["amount"] == 0


def test_missing_lt_basis_does_not_make_the_st_card_partial(wizard: Wizard) -> None:
    publish(
        wizard,
        realized_lots=[
            realized("ST", "100.00", "2026-11-20"),
            realized("LT", None, "2026-11-21"),
        ],
    )
    kpis = budget(wizard)
    assert kpis["Realized ST gains YTD"]["status"] == "ok"
    assert "basis unknown" not in kpis["Realized ST gains YTD"]["note"]
    assert kpis["Realized LT gains YTD"]["status"] == "partial"


def test_unknown_term_counts_as_missing_on_both_cards(wizard: Wizard) -> None:
    publish(
        wizard,
        realized_lots=[
            realized("ST", "100.00", "2026-11-20"),
            realized("LT", "200.00", "2026-11-20"),
            realized("", "50.00", "2026-11-21"),
        ],
    )
    kpis = budget(wizard)
    assert kpis["Realized ST gains YTD"]["status"] == "partial"
    assert kpis["Realized LT gains YTD"]["status"] == "partial"


def test_unknown_wash_status_losses_are_not_harvestable(wizard: Wizard) -> None:
    publish(wizard, open_lots=[lot()], account_activity=[full_activity(TAXABLE)])
    harvest = budget(wizard)["Harvestable losses"]
    assert harvest["amount"] == 0
    assert harvest["status"] == "partial"
    assert "1 wash-sale unknown" in harvest["note"]
