"""Net worth and balance register (#1496, AC-05).

Synthetic fixtures only: a temp SQLite sandbox (published facts and the AC-02
owner-config store) and a temp evidence store. No MySQL connection is made.

Hand-built household at 2026-11-30:

* Brokerage ****0001 (Fidelity): 160,000.00 (2026-11-28 snapshot)
* Roth IRA ****0003 (Fidelity): 80,000.00 (2026-10-31; no November snapshot)
* Checking ****0002 (BofA): running balance 7,400.50 (closing row of 2026-11-20)
* Credit card ****0004 (BofA): owed 1,000.00 at 2026-11-01 (manual anchor),
  then -200.00 (purchase) and +500.00 (payment): owed 700.00
* Home (manual asset): 500,000.00
* Mortgage ****0005 (manual terms): 300,000 at 6% over 30 years, first
  payment 2025-01-01, so 23 payments made by 2026-11-30
"""

# ruff: noqa: D103,S608
# pylint: disable=redefined-outer-name,protected-access,missing-function-docstring

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import networth, owner_config
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore

TEMPLATES = (
    Path(__file__).resolve().parents[5] / "deploy" / "docker" / "advisor-templates"
)
TOKEN = "synthetic-test-token-1496"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
AS_OF = date(2026, 11, 30)

BROKERAGE, ROTH = "Brokerage ****0001", "Roth IRA ****0003"
CHECKING, CARD = "Checking ****0002", "Credit card ****0004"
HOME, MORTGAGE = "Home", "Mortgage ****0005"


def account(label, inst, kind, tax, liability=False, cadence=31, **kw) -> dict:
    return dict(
        label=label,
        institution=inst,
        type=kind,
        tax_type=tax,
        is_liability=liability,
        in_net_worth=True,
        cadence_days=cadence,
        **kw,
    )


def household_yaml(accounts=None, manual=None) -> bytes:
    tree = {
        "schema_version": 1,
        "household": "synthetic-household",
        "as_of": "2025-01-01",
        "accounts": (
            accounts
            if accounts is not None
            else [
                account(BROKERAGE, "fidelity", "brokerage", "taxable"),
                account(ROTH, "fidelity", "retirement", "tax_free", cadence=7),
                account(CHECKING, "bofa", "checking", "taxable"),
                account(CARD, "bofa", "credit_card", "none", liability=True),
            ]
        ),
        "manual_balances": (
            manual
            if manual is not None
            else [
                {
                    "label": HOME,
                    "category": "asset",
                    "type": "home",
                    "balance": 500000.0,
                    "balance_date": "2025-01-01",
                    "cadence_days": 3660,
                },
                {
                    "label": MORTGAGE,
                    "category": "liability",
                    "type": "mortgage",
                    "loan_amount": 300000.0,
                    "annual_rate_pct": 6.0,
                    "term_years": 30,
                    "first_payment_date": "2025-01-01",
                },
                {
                    "label": CARD,
                    "category": "liability",
                    "type": "credit_card",
                    "balance": 1000.0,
                    "balance_date": "2026-11-01",
                },
            ]
        ),
    }
    return yaml.safe_dump(tree, sort_keys=False).encode()


@pytest.fixture
def wizard(tmp_path: Path, monkeypatch) -> Wizard:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    target = sandbox_target(str(tmp_path / "ev" / "staging" / "s.sqlite"))
    return Wizard(store, target)


def accept_config(wizard: Wizard, data: bytes, doc_type: str = "config_yaml") -> None:
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner",
            doc_type=doc_type,
            filename="c.yaml" if doc_type == "config_yaml" else "m.csv",
            data=data,
            as_of=date(2025, 1, 1),
        )
    )
    state = wizard.process(upload_id)
    assert state["state"] == "blocked", state.get("reason")
    wizard.accept(upload_id)


def execute(wizard: Wizard, sql: str, rows: list[tuple]) -> None:
    conn = wizard.target._connect()
    try:
        conn.executemany(sql, rows)
        conn.commit()
    finally:
        conn.close()


def seed_facts(wizard: Wizard) -> None:
    execute(
        wizard,
        "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol, "
        "current_value) VALUES (?, ?, ?, ?)",
        [
            ("2026-10-31", BROKERAGE, "VTI", 100000.0),
            ("2026-10-31", BROKERAGE, "BND", 50000.0),
            ("2026-11-28", BROKERAGE, "VTI", 105000.0),
            ("2026-11-28", BROKERAGE, "BND", 55000.0),
            ("2026-10-31", ROTH, "VXUS", 80000.0),
            # an older account-wide MAX must never hide the per-account latest
            ("2026-09-30", ROTH, "VXUS", 1.0),
        ],
    )
    bank = [
        ("checking", CHECKING, "2026-10-15", "-10.00", "5000.00"),
        # newest-first within the day: file order alone would pick 7,500.25
        ("checking", CHECKING, "2026-11-20", "-99.75", "7400.50"),
        ("checking", CHECKING, "2026-11-20", "100.00", "7500.25"),
        ("credit_card", CARD, "2026-11-10", "-200.00", None),
        ("credit_card", CARD, "2026-11-25", "500.00", None),
        ("credit_card", CARD, "2026-12-02", "-50.00", None),
    ]
    execute(
        wizard,
        "INSERT INTO bank_transactions (institution, account_type, account_name, "
        "posted_date, amount, running_balance, txn_fingerprint, source_file_sha256, "
        "source_line, import_receipt_id, importer, importer_version) "
        "VALUES ('bofa', ?, ?, ?, ?, ?, ?, 'sha', ?, 'r', 'bofa', '1')",
        [(*row, f"fp{i}", i) for i, row in enumerate(bank)],
    )


@pytest.fixture
def household(wizard: Wizard) -> Wizard:
    accept_config(wizard, household_yaml())
    seed_facts(wizard)
    return wizard


def mortgage_balance(payments: int) -> float:
    """Closed-form remaining balance after ``payments`` (independent of the code)."""
    p, r, n = 300000.0, 0.06 / 12, 360
    m = p * r * (1 + r) ** n / ((1 + r) ** n - 1)
    return p * (1 + r) ** payments - m * ((1 + r) ** payments - 1) / r


def by_label(result: networth.NetWorth) -> dict[str, networth.Line]:
    return {line.label: line for line in result.lines}


# -- acceptance -------------------------------------------------------------------
def test_net_worth_equals_the_hand_total(household: Wizard) -> None:
    result = networth.compute(household.target, AS_OF)
    owed_mortgage = mortgage_balance(23)
    hand = 160000.0 + 80000.0 + 7400.50 + 500000.0 - 700.0 - owed_mortgage
    assert result.net_worth == pytest.approx(hand, abs=0.01)
    assert result.liquid_cash == pytest.approx(7400.50, abs=0.005)
    assert result.invested == pytest.approx(240000.0, abs=0.005)
    assert result.liabilities == pytest.approx(700.0 + owed_mortgage, abs=0.01)
    lines = by_label(result)
    assert lines[MORTGAGE].value == pytest.approx(owed_mortgage, abs=0.01)
    assert result.status == "ok"


def test_card_balance_is_a_liability(household: Wizard) -> None:
    lines = by_label(networth.compute(household.target, AS_OF))
    card = lines[CARD]
    assert card.is_liability and card.value == pytest.approx(700.0, abs=0.005)
    assert card.signed == pytest.approx(-700.0, abs=0.005)
    # the manual anchor feeds the card; it is not counted a second time
    assert sum(1 for line in lines.values() if line.label == CARD) == 1


def test_account_scope_cash_keeps_cash_and_cards_only(household: Wizard) -> None:
    result = networth.compute(household.target, AS_OF, scope="cash")
    assert {line.label for line in result.lines} == {CHECKING, CARD}
    assert result.net_worth == pytest.approx(7400.50 - 700.0, abs=0.005)
    assert result.invested == 0.0 and result.liquid_cash == pytest.approx(7400.50)
    with pytest.raises(ValueError):
        networth.compute(household.target, AS_OF, scope="nonsense")


def test_missing_month_carries_forward_flagged_stale(household: Wizard) -> None:
    months = networth.history(household.target, AS_OF, months=3)
    assert [m.as_of.isoformat() for m in months] == [
        "2026-09-30",
        "2026-10-31",
        "2026-11-30",
    ]
    sep, octo, nov = (by_label(m) for m in months)
    assert octo[ROTH].status == "fresh" and octo[ROTH].value == 80000.0
    assert nov[ROTH].status == "stale" and nov[ROTH].value == 80000.0
    assert nov[ROTH].data_date == "2026-10-31"
    assert nov[BROKERAGE].status == "fresh" and nov[BROKERAGE].value == 160000.0
    # September: the brokerage had no snapshot yet (unknown, not zero)
    assert sep[BROKERAGE].status == "unknown" and sep[BROKERAGE].value is None
    assert sep[ROTH].value == 1.0  # its own older snapshot, never a global MAX
    # the Roth and the Home (valued 2025-01-01, carried forward) are stale
    assert nov[HOME].status == "stale"
    assert months[2].stale == 2 and months[0].unknown >= 1


def test_per_account_latest_snapshot_not_one_global_max(household: Wizard) -> None:
    # Brokerage has a later snapshot (11-28) than the Roth (10-31); a global
    # MAX(snapshot_date) would drop the Roth entirely.
    lines = by_label(networth.compute(household.target, AS_OF))
    assert lines[ROTH].value == 80000.0 and lines[ROTH].data_date == "2026-10-31"


def test_unknown_zero_stale_unavailable_stay_distinct(
    wizard: Wizard, monkeypatch
) -> None:
    accept_config(
        wizard,
        household_yaml(
            accounts=[
                account(BROKERAGE, "fidelity", "brokerage", "taxable"),
                account("Savings ****0007", "bofa", "savings", "taxable"),
                account("Empty ****0008", "bofa", "checking", "taxable"),
            ],
            manual=[],
        ),
    )
    execute(
        wizard,
        "INSERT INTO bank_transactions (institution, account_type, account_name, "
        "posted_date, amount, running_balance, txn_fingerprint, source_file_sha256, "
        "source_line, import_receipt_id, importer, importer_version) "
        "VALUES ('bofa', 'checking', ?, '2026-11-29', '-5.00', '0.00', 'z', 'sha', 1,"
        " 'r', 'bofa', '1')",
        [("Empty ****0008",)],
    )
    lines = by_label(networth.compute(wizard.target, AS_OF))
    assert lines[BROKERAGE].status == "unknown" and lines[BROKERAGE].value is None
    assert lines["Savings ****0007"].status == "unknown"
    assert lines["Empty ****0008"].status == "fresh"
    assert lines["Empty ****0008"].value == 0.0  # a real zero balance
    result = networth.compute(wizard.target, AS_OF)
    assert result.status == "partial" and result.unknown == 2
    real = wizard.target.read_rows

    def bank_down(sql: str, params=()):  # the sandbox recreates dropped tables
        if "bank_transactions" in sql:
            raise RuntimeError("source down")
        return real(sql, params)

    monkeypatch.setattr(wizard.target, "read_rows", bank_down)
    down = by_label(networth.compute(wizard.target, AS_OF))
    assert down["Empty ****0008"].status == "unavailable"
    assert down["Empty ****0008"].value is None


def test_card_without_an_anchor_is_unknown(wizard: Wizard) -> None:
    accept_config(
        wizard,
        household_yaml(
            accounts=[account(CARD, "bofa", "credit_card", "none", liability=True)],
            manual=[],
        ),
    )
    seed_facts(wizard)
    result = networth.compute(wizard.target, AS_OF)
    assert by_label(result)[CARD].status == "unknown"
    assert result.net_worth is None and result.status == "unknown"


def test_no_configuration_is_unknown_not_zero(wizard: Wizard) -> None:
    result = networth.compute(wizard.target, AS_OF)
    assert result.net_worth is None and result.status == "unknown"
    cards = networth.kpi_cards(result)
    assert cards[0]["value"] == "unknown"


def test_savings_rate_is_unknown_without_cash_flow(household: Wizard) -> None:
    cards = {
        c["label"]: c
        for c in networth.kpi_cards(networth.compute(household.target, AS_OF))
    }
    assert cards["Savings rate (12m)"]["value"] == "unknown"
    assert all("as_of" in c and "coverage" in c for c in cards.values())


def test_labels_leave_masked(wizard: Wizard) -> None:
    line = networth.Line(
        label="Acct 1234-5678-9012", source="manual", kind="other", is_liability=False
    )
    assert networth.public_label(line.label) == "Account (****9012)"
    row = networth.coverage_rows([line])[0]
    assert "1234" not in row["account"] and row["account"].endswith("9012)")


def test_logs_carry_counts_only(household: Wizard, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="portfolio_utils.import_wizard")
    networth.history(household.target, AS_OF, months=2)
    text = caplog.text
    for secret in ("7400", "160000", "80000", "Brokerage", "Checking", "****"):
        assert secret not in text


# -- manual balances: template and import -----------------------------------------
def test_manual_balances_template_imports_through_the_wizard(wizard: Wizard) -> None:
    accept_config(wizard, household_yaml(manual=[]))
    data = (TEMPLATES / "manual_balances.csv").read_bytes()
    accept_config(wizard, data, doc_type="manual_balances_csv")
    result = networth.compute(wizard.target, AS_OF)
    kinds = {line.kind for line in result.lines if line.source == "manual"}
    assert "mortgage" in kinds and "home" in kinds


@pytest.mark.parametrize(
    "entry, reason",
    [
        ({"label": "X", "category": "asset"}, "needs balance and balance_date"),
        (
            {"label": "X", "category": "liability", "loan_amount": 1.0},
            "mortgage terms",
        ),
        (
            {
                "label": "X",
                "category": "debt",
                "balance": 1.0,
                "balance_date": "2026-01-01",
            },
            "",
        ),
        (
            {
                "label": "Acct 1234-5678",
                "category": "asset",
                "balance": float("nan"),
                "balance_date": "2026-01-01",
            },
            "",
        ),
    ],
)
def test_bad_manual_balances_are_rejected(entry: dict, reason: str) -> None:
    item = {"kind": "manual_balance", "key": "x", "payload": entry}
    problem = owner_config.check(owner_config.KIND_SCHEMAS["manual_balance"], entry)
    problem = problem or owner_config.check_merged([item])
    assert problem and reason in problem
    assert "1234" not in problem


# -- routes -----------------------------------------------------------------------
def test_routes_are_token_gated(household: Wizard, monkeypatch) -> None:
    client = TestClient(create_app(household))
    for path in ("/advisor/networth/kpis", "/advisor/networth/history"):
        assert client.get(path).status_code == 403
        bad = {"Authorization": "Bearer wrong"}
        assert client.get(path, headers=bad).status_code == 403
        assert client.get(path, headers=AUTH).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    blocked = client.get("/advisor/networth/kpis", headers=AUTH)
    assert blocked.status_code == 503


def test_kpi_and_history_routes(household: Wizard) -> None:
    client = TestClient(create_app(household))
    cards = client.get(
        "/advisor/networth/kpis",
        params={"as_of": "2026-11-30", "account_scope": "cash"},
        headers=AUTH,
    ).json()
    assert cards[0]["label"].startswith("Net worth")
    assert cards[0]["value"] == pytest.approx(6700.50, abs=0.005)
    assert {c["account"] for c in cards[0]["coverage"]} == {CHECKING, CARD}
    fig = client.get(
        "/advisor/networth/history",
        params={"as_of": "2026-11-30", "months": 3},
        headers=AUTH,
    ).json()
    trace = fig["data"][0]
    assert trace["x"] == ["2026-09-30", "2026-10-31", "2026-11-30"]
    assert trace["y"][2] == pytest.approx(
        160000.0 + 80000.0 + 7400.50 + 500000.0 - 700.0 - mortgage_balance(23), abs=0.01
    )
    assert "stale" in trace["text"][2]
    for bad in ({"months": "0"}, {"months": "61"}, {"account_scope": "x"}):
        resp = client.get("/advisor/networth/history", params=bad, headers=AUTH)
        assert resp.status_code == 422


def test_mortgage_counts_only_payments_already_due() -> None:
    terms = {
        "label": MORTGAGE,
        "category": "liability",
        "loan_amount": 300000.0,
        "annual_rate_pct": 6.0,
        "term_years": 30,
        "first_payment_date": "2025-01-15",
    }
    line = networth.Line(MORTGAGE, "manual", "mortgage", True)
    networth._manual(line, terms, date(2026, 11, 10))  # the 23rd is not due yet
    assert line.value == pytest.approx(mortgage_balance(22), abs=0.01)
    networth._manual(line, terms, date(2024, 12, 31))  # before the first payment
    assert line.value == 300000.0


# -- review fixes -------------------------------------------------------------------
def test_unknown_sub_totals_are_unknown_not_zero(wizard: Wizard) -> None:
    # F1: checking with no bank rows, card with no anchor, brokerage snapshot
    accept_config(
        wizard,
        household_yaml(
            accounts=[
                account(BROKERAGE, "fidelity", "brokerage", "taxable"),
                account(CHECKING, "bofa", "checking", "taxable"),
                account(CARD, "bofa", "credit_card", "none", liability=True),
            ],
            manual=[],
        ),
    )
    execute(
        wizard,
        "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol, "
        "current_value) VALUES (?, ?, ?, ?)",
        [("2026-11-28", BROKERAGE, "VTI", 160000.0)],
    )
    execute(
        wizard,
        "INSERT INTO bank_transactions (institution, account_type, account_name, "
        "posted_date, amount, running_balance, txn_fingerprint, source_file_sha256, "
        "source_line, import_receipt_id, importer, importer_version) "
        "VALUES ('bofa', 'credit_card', ?, '2026-11-10', '-200.00', NULL, 'c', "
        "'sha', 1, 'r', 'bofa', '1')",
        [(CARD,)],
    )
    result = networth.compute(wizard.target, AS_OF)
    assert result.status == "partial"
    assert result.liquid_cash is None and result.liabilities is None
    assert result.invested == pytest.approx(160000.0)
    cards = {c["label"]: c for c in networth.kpi_cards(result)}
    assert cards["Liquid cash"]["value"] == "unknown"
    assert cards["Liabilities"]["value"] == "unknown"
    assert cards["Invested"]["value"] == pytest.approx(160000.0)
    assert "Net worth (partial)" in cards


def test_partial_sub_total_is_marked_on_its_own_kpi(wizard: Wizard) -> None:
    # F1: one liquid account unknown, one known -> Liquid cash is partial
    accept_config(
        wizard,
        household_yaml(
            accounts=[
                account(BROKERAGE, "fidelity", "brokerage", "taxable"),
                account(CHECKING, "bofa", "checking", "taxable"),
                account("Savings ****0007", "bofa", "savings", "taxable"),
            ],
            manual=[],
        ),
    )
    seed_facts(wizard)
    cards = {
        c["label"]: c
        for c in networth.kpi_cards(networth.compute(wizard.target, AS_OF))
    }
    assert cards["Liquid cash (partial)"]["value"] == pytest.approx(7400.50)
    assert "Invested" in cards and "Invested (partial)" not in cards
    assert "Liabilities" in cards  # no liabilities registered: a true empty sum


def test_carried_forward_manual_balance_is_stale_in_history(wizard: Wizard) -> None:
    # F2: a home value dated 2026-06-30 is stale at the 2026-11-30 month-end
    home = {
        "label": HOME,
        "category": "asset",
        "type": "home",
        "balance": 500000.0,
        "balance_date": "2026-06-30",
        "cadence_days": 3660,
    }
    accept_config(wizard, household_yaml(accounts=[], manual=[home]))
    months = networth.history(wizard.target, AS_OF, months=6)
    june, nov = by_label(months[0])[HOME], by_label(months[-1])[HOME]
    assert june.status == "fresh" and june.value == 500000.0
    assert nov.status == "stale" and nov.value == 500000.0
    assert months[-1].stale == 1


def test_template_labels_carry_at_most_four_digits() -> None:
    text = (TEMPLATES / "manual_balances.csv").read_text(encoding="utf-8")
    for row in text.splitlines()[1:]:
        label = row.split(",", 1)[0]
        assert sum(ch.isdigit() for ch in label) <= 4, label
