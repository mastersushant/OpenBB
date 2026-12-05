"""Account register, coverage, reconciliation and refresh log (#1492, AC-01).

Synthetic fixtures only. The publish target is a temp SQLite sandbox and the
evidence store a temp dir; no MySQL connection is made.
"""

# ruff: noqa: D103,S608
# pylint: disable=redefined-outer-name,protected-access,missing-function-docstring

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import account_register, advisor_accounts
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore

FIX = Path(__file__).parent / "fixtures"
TEMPLATE = (
    Path(__file__).resolve().parents[5]
    / "deploy/docker/advisor-templates/account_register.csv"
)
TOKEN = "synthetic-test-token-1492"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
AS_OF = "2026-12-01"

REGISTER = """label,institution,account_type,tax_type,owner_role,is_liability,in_net_worth,cadence_days
Synth Brokerage (****0001),fidelity,brokerage,taxable,primary,false,true,7
Synth Checking (****5678),bofa,checking,none,joint,false,true,31
Synth Card (****9876),bofa,credit_card,none,primary,true,true,31
Synth HSA (****4444),fidelity,hsa,hsa,primary,false,false,30
Synth Old (****5555),fidelity,brokerage,taxable,primary,false,true,7
"""


def fidelity_with_account(number: str, name: str) -> bytes:
    text = (FIX / "fidelity_positions_synthetic.csv").read_text(encoding="utf-8")
    return (
        text.replace("Z99990001", number).replace("SYNTHETIC Individual", name).encode()
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    target = sandbox_target(str(tmp_path / "ev" / "staging" / "s.sqlite"))
    wizard = Wizard(store, target)
    return wizard, TestClient(create_app(wizard))


def load_register(wizard: Wizard, text: str = REGISTER) -> None:
    parsed = account_register.parse_register(text)
    assert not parsed.errors
    conn = wizard.target._connect()
    try:
        for row in parsed.rows:
            conn.execute(
                f"INSERT OR REPLACE INTO {account_register.TABLE} "
                f"({', '.join(account_register.COLUMNS)}) VALUES (?,?,?,?,?,?,?,?)",
                account_register.row_values(row),
            )
        conn.commit()
    finally:
        conn.close()


def accept(wizard: Wizard, data: bytes, institution: str, doc_type: str, **kw) -> dict:
    upload_id = wizard.submit(
        UploadRequest(
            institution=institution,
            doc_type=doc_type,
            filename="x.csv",
            data=data,
            **kw,
        )
    )
    state = wizard.process(upload_id)
    assert state["state"] == "blocked", state["messages"]
    return wizard.accept(upload_id)


def bank_csv(ending: str = "2,850.00") -> bytes:
    text = (FIX / "bofa_checking_synthetic.csv").read_text(encoding="utf-8")
    return text.replace('"2,850.00"\n\nDate', f'"{ending}"\n\nDate', 1).encode()


def seed(wizard: Wizard, ending: str = "2,850.00") -> dict:
    """2 Fidelity receipts + 1 BofA receipt; returns the bank receipt."""
    kw = {"owner": "Synth Owner"}
    # snapshot dates come from the file footer, else the wizard's as-of
    from datetime import date as _d  # noqa: PLC0415

    accept(
        wizard,
        fidelity_with_account("Z00000001", "Synth Brokerage"),
        "fidelity",
        "positions",
        as_of=_d(2026, 11, 30),
        **kw,
    )
    accept(
        wizard,
        fidelity_with_account("Z00000002", "Synth Other"),
        "fidelity",
        "positions",
        as_of=_d(2026, 11, 30),
        **kw,
    )
    return accept(
        wizard,
        bank_csv(ending),
        "bofa",
        "checking",
        account_label="Synth Checking 12345678",
        **kw,
    )


# -- register ----------------------------------------------------------------
def test_template_parses_and_register_rejects_bad_rows() -> None:
    parsed = account_register.parse_register(TEMPLATE.read_text(encoding="utf-8"))
    assert len(parsed.rows) == 4 and not parsed.errors
    assert {r["account_type"] for r in parsed.rows} >= {"brokerage", "credit_card"}
    bad = (
        "label,institution,account_type,tax_type,owner_role,is_liability,in_net_worth,cadence_days\n"
        "Acct 123456789,fidelity,brokerage,taxable,primary,false,true,7\n"
        "A (1),bofa,nonsense,none,joint,false,true,7\n"
        "B (2),bofa,checking,none,joint,maybe,true,0\n"
        "B (2),bofa,checking,none,joint,false,true,5\n"
        "B (2),bofa,checking,none,joint,false,true,5\n"
    )
    result = account_register.parse_register(bad)
    assert len(result.rows) == 1 and len(result.errors) == 4
    reasons = " ".join(r for _, r in result.errors)
    assert "last 4 digits" in reasons and "123456789" not in reasons
    assert "duplicate label" in reasons
    assert account_register.parse_register("a,b\n1,2").errors[0][0] == 1


def test_register_cli_dry_run_changes_nothing(capsys) -> None:
    def boom(_db: str):
        raise AssertionError("dry run must not connect")

    assert (
        account_register.run(["--database", "d", "--csv", str(TEMPLATE)], connect=boom)
        == 0
    )
    out = capsys.readouterr().out
    assert (
        "dry run" in out
        and "CREATE TABLE IF NOT EXISTS advisor_account_register" in out
    )
    assert "valid: 4" in out


# -- token gate --------------------------------------------------------------
ROUTES = ("health", "coverage", "reconciliation", "refresh_log")


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_token_gated(env, route: str, monkeypatch) -> None:
    _, client = env
    url = f"/advisor/accounts/{route}"
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(url, headers=AUTH).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


# -- acceptance --------------------------------------------------------------
def test_synthetic_register_counts_and_freshness(env) -> None:
    wizard, client = env
    load_register(wizard)
    seed(wizard)
    cards = {
        c["label"]: c["value"]
        for c in client.get(
            f"/advisor/accounts/health?snapshot_date={AS_OF}", headers=AUTH
        ).json()
    }
    assert cards["Registered accounts"] == 5
    # Brokerage + Checking are fresh; HSA, Card and Old have no data: unknown.
    assert cards["Fresh"] == 2 and cards["Stale"] == 0 and cards["Unknown"] == 3
    assert cards["Reconciliation breaks"] == 0
    md = client.get(
        f"/advisor/accounts/coverage?snapshot_date={AS_OF}", headers=AUTH
    ).json()
    assert "Included in net worth: 4" in md and "Excluded by the register: 1" in md
    assert "Synth HSA (****4444)" in md and "not zero" in md


def test_missing_refresh_beyond_cadence_is_stale_not_zero(env) -> None:
    wizard, client = env
    load_register(wizard)
    seed(wizard)
    # Brokerage cadence is 7 days; 14 days after the snapshot it is stale.
    cards = {
        c["label"]: c["value"]
        for c in client.get(
            "/advisor/accounts/health?snapshot_date=2026-12-14", headers=AUTH
        ).json()
    }
    assert cards["Stale"] == 1 and cards["Fresh"] == 1 and cards["Unknown"] == 3
    md = client.get(
        "/advisor/accounts/coverage?snapshot_date=2026-12-14", headers=AUTH
    ).json()
    assert "Stale: 1 (Synth Brokerage (****0001) (14 days))" in md


def test_as_of_ignores_later_data_and_account_scope(env) -> None:
    wizard, client = env
    load_register(wizard)
    seed(wizard)
    cards = {
        c["label"]: c["value"]
        for c in client.get(
            "/advisor/accounts/health?snapshot_date=2026-10-01", headers=AUTH
        ).json()
    }
    assert cards["Fresh"] == 0 and cards["Unknown"] == 5
    scoped = client.get(
        f"/advisor/accounts/health?snapshot_date={AS_OF}&account=Synth Checking (****5678)",
        headers=AUTH,
    ).json()
    assert {c["label"]: c["value"] for c in scoped}["Registered accounts"] == 1


def test_planted_five_dollar_mismatch_shows_with_receipt(env) -> None:
    wizard, client = env
    load_register(wizard)
    receipt = seed(wizard, ending="2,845.00")  # statement is $5 short of the rows
    rows = client.get(
        f"/advisor/accounts/reconciliation?snapshot_date={AS_OF}", headers=AUTH
    ).json()
    breaks = [r for r in rows if r["status"] == "break"]
    assert len(breaks) == 1
    assert breaks[0]["delta"] == -5.0
    assert breaks[0]["evidence"] == f'receipt {receipt["receipt_id"][:16]}'
    assert breaks[0]["account"].startswith("Synth Checking")
    cards = {
        c["label"]: c["value"]
        for c in client.get(
            f"/advisor/accounts/health?snapshot_date={AS_OF}", headers=AUTH
        ).json()
    }
    assert cards["Reconciliation breaks"] == 1


def test_matching_statement_and_penny_tolerance(env) -> None:
    wizard, client = env
    load_register(wizard)
    seed(wizard)
    rows = client.get("/advisor/accounts/reconciliation", headers=AUTH).json()
    assert rows == []  # reconciled receipts are not listed
    receipt = {
        "accounts": ["Synth Checking (****5678)"],
        "period": {"start": "2026-11-03", "end": "2026-11-20"},
        "reconciliation": {"kind": "bank", "statement_net": "1850.01"},
    }
    assert (
        advisor_accounts.reconcile_receipt(wizard.target, receipt)["status"]
        == "reconciled"
    )
    receipt["reconciliation"]["statement_net"] = "1850.02"
    assert (
        advisor_accounts.reconcile_receipt(wizard.target, receipt)["status"] == "break"
    )


def test_receipt_without_statement_total_is_unverified(env) -> None:
    wizard, client = env
    load_register(wizard)
    accept(
        wizard,
        (FIX / "bofa_credit_card_synthetic.csv").read_bytes(),
        "bofa",
        "credit_card",
        account_label="Card 12349876",
        owner="Synth Owner",
    )
    rows = client.get("/advisor/accounts/reconciliation", headers=AUTH).json()
    assert len(rows) == 1
    assert rows[0]["status"] == "unverified" and rows[0]["delta"] is None


def test_refresh_log_has_no_values_and_lists_states(env) -> None:
    wizard, client = env
    seed(wizard)
    wizard.submit(
        UploadRequest(
            institution="bofa",
            doc_type="checking",
            filename="x.csv",
            data=b"x",
            account_label="Secret 99999999",
        )
    )
    rows = client.get("/advisor/accounts/refresh_log", headers=AUTH).json()
    states = [r["state"] for r in rows]
    assert states.count("completed") == 3 and "queued" in states
    assert "99999999" not in json.dumps(rows)
    assert any("rows published" in r["detail"] for r in rows)


def test_unavailable_register_is_not_zero(env) -> None:
    wizard, client = env
    cards = client.get("/advisor/accounts/health", headers=AUTH).json()
    assert cards[0]["value"] == "unknown"  # empty register: not 0
    conn = wizard.target._connect()
    conn.execute(f"DROP TABLE {account_register.TABLE}")
    conn.commit()
    conn.close()
    # The sandbox recreates its tables on connect; simulate a broken source.
    wizard.target.read_rows = lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    cards = client.get("/advisor/accounts/health", headers=AUTH).json()
    assert cards == [{"label": "Account register", "value": "unavailable"}]


def test_widgets_are_served_without_mock_labels(env) -> None:
    _, client = env
    served = client.get("/widgets.json").json()
    for wid in (
        "adv_acct_kpis",
        "adv_ov_coverage",
        "adv_acct_recon",
        "adv_acct_refresh_log",
    ):
        assert wid in served and not served[wid]["name"].startswith("MOCK")
    assert served["adv_acct_kpis"]["type"] == "metric"
    assert served["adv_ov_coverage"]["type"] == "markdown"
    assert client.get("/options/accounts", headers=AUTH).json()[0]["value"] == ""
    assert client.get("/options/accounts").status_code == 403


def test_parse_as_of_defaults() -> None:
    today = date(2026, 12, 1)
    assert advisor_accounts.parse_as_of("", today) == today
    assert advisor_accounts.parse_as_of("junk", today) == today
    assert advisor_accounts.parse_as_of("2026-11-30T10:00", today) == date(2026, 11, 30)


def test_one_unreadable_source_marks_accounts_unavailable_not_unknown(env) -> None:
    wizard, client = env
    load_register(wizard)
    seed(wizard)
    real = wizard.target.read_rows

    def flaky(sql, params=()):
        if "bank_transactions" in sql and "account_name IN" not in sql:
            raise OSError("bank source down")
        return real(sql, params)

    wizard.target.read_rows = flaky
    cards = {
        c["label"]: c["value"]
        for c in client.get(
            f"/advisor/accounts/health?snapshot_date={AS_OF}", headers=AUTH
        ).json()
    }
    # Accounts with data stay fresh; those without data cannot be called unknown.
    assert cards["Unavailable"] == 4 and cards["Unknown"] == 0
    md = client.get(
        f"/advisor/accounts/coverage?snapshot_date={AS_OF}", headers=AUTH
    ).json()
    assert "Unavailable (source unreadable)" in md


# -- review findings (masking, ragged rows, dateless rows) --------------------
HEADER = "label,institution,account_type,tax_type,owner_role,is_liability,in_net_worth,cadence_days\n"


@pytest.mark.parametrize(
    "label",
    ["Visa 4111-1111-1111-1111", "Visa 4111 1111 1111 1111", "A 12 34 5"],
)
def test_separated_digit_runs_are_rejected(label: str) -> None:
    result = account_register.parse_register(
        HEADER + f"{label},bofa,checking,none,joint,false,true,7\n"
    )
    assert not result.rows and len(result.errors) == 1
    assert "4111" not in result.errors[0][1]
    ok = account_register.parse_register(
        HEADER + "Visa (****1111),bofa,checking,none,joint,false,true,7\n"
    )
    assert len(ok.rows) == 1


def test_unmasked_register_row_is_never_emitted(env) -> None:
    wizard, client = env
    load_register(wizard)
    conn = wizard.target._connect()
    try:  # a row written around the loader
        conn.execute(
            f"INSERT INTO {account_register.TABLE} VALUES "
            "('Visa 4111-1111-1111-1111','bofa','credit_card','none','primary',1,1,7,'')"
        )
        conn.commit()
    finally:
        conn.close()
    for route in (
        "/options/accounts",
        f"/advisor/accounts/coverage?snapshot_date={AS_OF}",
    ):
        text = client.get(route, headers=AUTH).text
        assert "4111" not in text and "1111-1111" not in text
    assert "Synth Brokerage" in client.get("/options/accounts", headers=AUTH).text


def test_receipt_label_is_masked_when_account_has_digit_run() -> None:
    label = advisor_accounts._label({"accounts": ["Visa 4111-1111-1111-9999"]})
    assert "4111" not in label and "9999" in label


def test_row_with_extra_cells_is_a_line_error_not_a_crash() -> None:
    text = (
        HEADER
        + "Ok (****0001),bofa,checking,none,joint,false,true,7\n"
        + "Bad (****0002),bofa,checking,none,joint,false,true,7,SECRETEXTRA\n"
    )
    result = account_register.parse_register(text)
    assert len(result.rows) == 1
    assert result.errors == [(3, "too many columns")]


def test_dateless_row_does_not_define_period_start() -> None:
    wiz = Wizard.__new__(Wizard)
    wiz.target = type("T", (), {"name": "t"})()

    def rec(day: str) -> dict:
        return {"values": {"posted_date": day, "account_name": "A (****1)"}}

    state = {
        "upload_id": "u",
        "owner": "o",
        "sha256": "x",
        "size": 1,
        "ext": ".csv",
        "institution": "bofa",
        "doc_type": "checking",
        "importer": "i",
        "counts": {},
        "reconciliation": {},
        "records": [rec(""), rec("garbage"), rec("2026-11-03"), rec("2026-11-05")],
    }
    assert wiz._receipt(state, "r", {}, "o")["period"] == {
        "start": "2026-11-03",
        "end": "2026-11-05",
    }
    state["records"] = state["records"][:2]
    assert wiz._receipt(state, "r", {}, "o")["period"] == {}


def test_statement_period_is_used_and_empty_period_is_unavailable(env) -> None:
    wizard, _ = env
    receipt = seed(wizard)
    assert receipt["period"] == {"start": "2026-11-01", "end": "2026-11-30"}
    broken = {
        "accounts": ["Synth Checking (****5678)"],
        "period": {"start": "", "end": "x"},
        "reconciliation": {"kind": "bank", "statement_net": "1850.00"},
    }
    out = advisor_accounts.reconcile_receipt(wizard.target, broken)
    assert out["status"] == advisor_accounts.UNAVAILABLE


def test_register_reads_the_owner_config_store_when_configured(env) -> None:
    wizard, _client = env
    load_register(wizard)  # legacy table rows must be ignored once a config exists
    data = (FIX / "household_config_synthetic.yaml").read_bytes()
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner", doc_type="config_yaml", filename="c.yaml", data=data
        )
    )
    assert wizard.process(upload_id)["state"] == "blocked"
    wizard.accept(upload_id)
    rows = advisor_accounts.register_rows(wizard.target, date(2026, 3, 1))
    assert rows and {r[0] for r in rows} >= {"Brokerage ****0001", "Checking ****0002"}
    assert not {r[0] for r in rows} & {"Synth Brokerage (****0001)"}
    # before the config's as_of nothing is in force: fall back to the table
    early = advisor_accounts.register_rows(wizard.target, date(2025, 1, 1))
    assert early and {r[0] for r in early} >= {"Synth Brokerage (****0001)"}
