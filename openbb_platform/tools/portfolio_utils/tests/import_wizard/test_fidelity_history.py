"""Fidelity history imports and the Income / Vesting widgets (#1495, AC-04).

Synthetic fixtures only (tests/import_wizard/fixtures/fidelity_*_synthetic.csv).
No test touches MySQL: the publish target is a SQLite sandbox in ``tmp_path``
(and the package conftest installs the DB guard).
"""

# ruff: noqa: D103

from __future__ import annotations

import json
import logging
import random
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import advisor_reads, fidelity_history
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.fidelity_history import (
    account_type_of,
    classify_action,
    extract,
    parse_amount,
    term_of,
)
from portfolio_utils.import_wizard.importers import (
    ACTIVITY_TABLE,
    GRANTS_TABLE,
    OPEN_LOTS_TABLE,
    REALIZED_TABLE,
    VESTS_TABLE,
    Context,
)
from portfolio_utils.import_wizard.migrate_fidelity_history import (
    DDL,
    ddl_columns,
    run as migrate_run,
)
from portfolio_utils.import_wizard.publish import (
    HISTORY_COLUMNS,
    PROVENANCE_COLUMNS,
    SqlTarget,
    sandbox_target,
)
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.validate import formula_like, validate
from portfolio_utils.import_wizard.widgets import preview_rows, widgets_manifest

FIX = Path(__file__).parent / "fixtures"
ACTIVITY = "fidelity_activity_synthetic.csv"
ACTIVITY_SINGLE = "fidelity_activity_single_account_synthetic.csv"
REALIZED = "fidelity_realized_synthetic.csv"
LOTS = "fidelity_unrealized_lots_synthetic.csv"
STOCK_PLAN = "fidelity_stock_plan_synthetic.csv"
AS_OF = date(2026, 11, 30)
OWNER = "Synthetic Owner"
TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# Full synthetic account / grant numbers and amounts: never in logs.
SENSITIVE = ("99990011", "99990022", "99990123", "62.25", "120.50", "1,049.95")


def rows_of(name: str, data: bytes | None = None) -> list[list[str]]:
    result = validate(data or (FIX / name).read_bytes(), name)
    assert result.ok, result.reason
    return result.rows


def ctx(doc_type: str, **kw) -> Context:
    return Context(institution="fidelity", doc_type=doc_type, **kw)


@pytest.fixture
def wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    target = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, target)


def run_upload(wizard: Wizard, name: str, doc_type: str, **kw) -> dict:
    data = kw.pop("data", None) or (FIX / name).read_bytes()
    upload_id = wizard.submit(
        UploadRequest(
            institution="fidelity",
            doc_type=doc_type,
            filename=name,
            data=data,
            **kw,
        )
    )
    return wizard.process(upload_id)


def accept(wizard: Wizard, name: str, doc_type: str, **kw) -> dict:
    state = run_upload(wizard, name, doc_type, **kw)
    assert state["state"] == "blocked", state.get("reason")
    return wizard.accept(state["upload_id"])


def count(wizard: Wizard, table: str) -> int:
    return wizard.target.query(f"SELECT COUNT(*) FROM {table}")[0][0]  # noqa: S608


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def test_parse_amount_keeps_unknown_apart_from_zero() -> None:
    assert parse_amount("$1,049.95") == (Decimal("1049.95"), False)
    assert parse_amount("-$300.00") == (Decimal("-300.00"), False)
    assert parse_amount("+$5.10") == (Decimal("5.10"), False)
    assert parse_amount("(605.38)") == (Decimal("-605.38"), False)
    assert parse_amount("$85.00 USD") == (Decimal("85.00"), False)
    assert parse_amount("0.00") == (Decimal("0.00"), False)
    assert parse_amount("") == (None, False)
    assert parse_amount("--") == (None, False)
    assert parse_amount("Processing") == (None, True)
    assert parse_amount("NaN") == (None, True)


def test_fidelity_double_dash_is_not_formula_like() -> None:
    # Fidelity writes "--" for "no value"; real formulas stay rejected.
    assert not formula_like("--") and not formula_like(" --- ")
    assert formula_like("--1+2") and formula_like("-cmd|' /C calc'!A0")
    assert formula_like("=1+2") and formula_like("+A1")


def test_action_classification() -> None:
    cases = {
        "DIVIDEND RECEIVED SYNTHETIC ETF (SDIV) (Cash)": "dividend",
        "REINVESTMENT SYNTHETIC ETF (SDIV) (Cash)": "reinvestment",
        "INTEREST EARNED SYNTHETIC MONEY MARKET (SMMKT) (Cash)": "interest",
        "LONG-TERM CAP GAIN SYNTHETIC ETF (STMK) (Cash)": "cap_gain_dist",
        "SHORT-TERM CAP GAIN SYNTHETIC ETF (STMK) (Cash)": "cap_gain_dist",
        "FOREIGN TAX PAID SYNTHETIC ETF (SDIV) (Cash)": "tax_withheld",
        "YOU BOUGHT SYNTHETIC CORP (SGRO) (Cash)": "buy",
        "YOU SOLD SYNTHETIC CORP (SGRO) (Cash)": "sell",
        "CONTRIBUTION CURRENT YEAR (Cash)": "contribution",
        "Electronic Funds Transfer Received (Cash)": "transfer",
        "NORMAL DISTRIBUTION PARTIAL (Cash)": "distribution",
        "SOMETHING NEW": "other",
    }
    for text, action in cases.items():
        assert classify_action(text) == action, text


def test_account_type_and_term() -> None:
    assert account_type_of("ROTH IRA") == "tax_free"
    assert account_type_of("Traditional IRA") == "tax_deferred"
    assert account_type_of("SYNTH 401(K) PLAN") == "tax_deferred"
    assert account_type_of("Health Savings Account") == "hsa"
    assert account_type_of("Individual") == "taxable"
    assert account_type_of("Mystery") == "unknown"
    # Held more than one year is long term; the anniversary itself is short.
    assert term_of(date(2025, 1, 10), date(2026, 1, 10)) == "ST"
    assert term_of(date(2025, 1, 10), date(2026, 1, 11)) == "LT"
    assert term_of(None, date(2026, 1, 11)) == ""


# ---------------------------------------------------------------------------
# Importers
# ---------------------------------------------------------------------------


def test_activity_extract_and_mask() -> None:
    out = extract(rows_of(ACTIVITY), ctx("activity"))
    assert not out.problem
    assert len(out.records) == 11
    assert {r.table for r in out.records} == {ACTIVITY_TABLE}
    by_text = {r.values["action_text"][:20]: r.values for r in out.records}
    buy = next(r.values for r in out.records if r.values["action"] == "buy")
    assert buy["account_name"] == "Individual (****0011)"
    assert buy["account_type"] == "taxable"
    assert buy["trade_date"] == "2026-10-15"
    assert buy["settle_date"] == "2026-10-16"
    assert (buy["quantity"], buy["price"], buy["amount"]) == (
        "10.000",
        "200.00",
        "-2000.00",
    )
    assert buy["symbol"] == "SGRO"
    sell = next(r.values for r in out.records if r.values["action"] == "sell")
    assert (sell["quantity"], sell["fees"]) == ("-5.000", "0.05")
    assert by_text["CONTRIBUTION CURRENT"]["account_type"] == "tax_free"
    # Blank optional numbers stay unknown, never 0.
    assert by_text["CONTRIBUTION CURRENT"]["price"] is None
    assert by_text["CONTRIBUTION CURRENT"]["settle_date"] is None
    for rec in out.records:
        assert not any("99990011" in c or "99990022" in c for c in rec.source)
        assert "99990" not in json.dumps(rec.values)
        assert len(rec.values["fingerprint"]) == 64
    assert len({r.values["fingerprint"] for r in out.records}) == 11


def _shuffled(name: str, seed: int) -> bytes:
    """Return the same export with its columns in another order."""
    rows = rows_of(name)
    hdr = next(i for i, r in enumerate(rows) if len(r) > 5)
    width = len(rows[hdr])
    order = list(range(width))
    random.Random(seed).shuffle(order)  # noqa: S311 - test data order
    lines = []
    for idx, row in enumerate(rows):
        if idx >= hdr and len(row) == width:
            row = [row[i] for i in order]  # noqa: PLW2901
        lines.append(",".join(f'"{c}"' if c else "" for c in row))
    return ("\n".join(lines) + "\n").encode()


@pytest.mark.parametrize(
    "name,doc_type",
    [(ACTIVITY, "activity"), (REALIZED, "realized_gains"), (LOTS, "unrealized_lots")],
)
def test_column_order_does_not_matter(name: str, doc_type: str) -> None:
    base = extract(rows_of(name), ctx(doc_type, as_of=AS_OF))
    moved = extract(rows_of(name, _shuffled(name, 7)), ctx(doc_type, as_of=AS_OF))
    assert not base.problem and not moved.problem
    assert [r.values for r in moved.records] == [r.values for r in base.records]


def test_single_account_history_needs_a_label() -> None:
    rows = rows_of(ACTIVITY_SINGLE)
    assert "account label" in extract(rows, ctx("activity")).problem
    out = extract(rows, ctx("activity", account_label="Brokerage 4444-7777"))
    assert not out.problem and len(out.records) == 3
    assert {r.values["account_name"] for r in out.records} == {"Brokerage (****7777)"}
    assert {r.values["account_type"] for r in out.records} == {"taxable"}


def test_wrong_layout_is_refused() -> None:
    assert (
        "not a Fidelity history" in extract(rows_of(REALIZED), ctx("activity")).problem
    )
    assert extract(rows_of(ACTIVITY), ctx("realized_gains")).problem
    assert extract(
        rows_of(ACTIVITY), ctx("stock_plan", account_label="Plan 1234")
    ).problem


def test_realized_extract_terms_gains_and_wash() -> None:
    out = extract(rows_of(REALIZED), ctx("realized_gains"))
    assert not out.problem
    assert out.skipped_rows == 1  # the Total row
    lots = {r.values["symbol"]: r for r in out.records}
    assert set(lots) == {"SGRO", "SOLD", "SNDQ", "SCMP"}
    sgro = lots["SGRO"].values
    assert (sgro["term"], sgro["gain"], sgro["cusip"]) == ("ST", "49.95", "000000001")
    assert (sgro["proceeds"], sgro["cost_basis"]) == ("1049.95", "1000.00")
    assert sgro["wash_disallowed"] is None  # blank: not reported, not 0
    assert (lots["SOLD"].values["term"], lots["SOLD"].values["gain"]) == (
        "LT",
        "-300.00",
    )
    sndq = lots["SNDQ"].values
    assert sndq["date_acquired"] is None  # VARIOUS
    assert (sndq["term"], sndq["wash_disallowed"]) == ("ST", "50.00")
    scmp = lots["SCMP"]
    # No ST/LT amounts: gain computed, term from the dates (> 1 year).
    assert (scmp.values["gain"], scmp.values["term"]) == ("300.00", "LT")
    assert any("computed" in t for _, t in scmp.flags)
    assert {r.values["account_name"] for r in out.records} == {"Individual (****0011)"}


def test_open_lots_extract() -> None:
    out = extract(rows_of(LOTS), ctx("unrealized_lots"))
    assert not out.problem
    assert out.skipped_rows == 1  # Pending Activity
    assert {r.values["snapshot_date"] for r in out.records} == {"2026-11-30"}
    first = out.records[0].values
    assert first["date_acquired"] == "2025-01-05"
    assert (first["term"], first["cost_basis"], first["unrealized_gain"]) == (
        "LT",
        "2500.00",
        "500.00",
    )
    sdiv = next(r for r in out.records if r.values["symbol"] == "SDIV")
    assert sdiv.values["account_name"] == "ROTH IRA (****0022)"
    assert sdiv.values["cost_basis"] == "800.00"  # 8 x $100.00
    assert sdiv.values["unrealized_gain"] == "-80.00"
    assert any("computed" in t for _, t in sdiv.flags)


def test_open_lots_need_an_as_of() -> None:
    data = b"\n".join(
        line
        for line in (FIX / LOTS).read_bytes().splitlines()
        if b"downloaded" not in line
    )
    rows = rows_of(LOTS, data)
    assert "as-of" in extract(rows, ctx("unrealized_lots")).problem
    out = extract(rows, ctx("unrealized_lots", as_of=date(2026, 11, 1)))
    assert {r.values["snapshot_date"] for r in out.records} == {"2026-11-01"}


def test_stock_plan_extract() -> None:
    rows = rows_of(STOCK_PLAN)
    assert "account label" in extract(rows, ctx("stock_plan")).problem
    out = extract(rows, ctx("stock_plan", account_label="Stock Plan 5555"))
    assert not out.problem
    grants = [r.values for r in out.records if r.table == GRANTS_TABLE]
    vests = [r.values for r in out.records if r.table == VESTS_TABLE]
    assert len(grants) == 4  # 2 RSU grants + 2 ESPP offerings
    assert len(vests) == 7
    assert {g["grant_ref"] for g in grants if g["plan_type"] == "RSU"} == {
        "****0123",
        "****0456",
    }
    rsu = next(g for g in grants if g["grant_ref"] == "****0123")
    assert (rsu["grant_date"], rsu["granted_quantity"]) == ("2025-02-15", "400")
    assert {v["account_name"] for v in vests} == {"Stock Plan (****5555)"}
    espp = [v for v in vests if v["event_type"] == "espp_purchase"]
    done = next(v for v in espp if v["status"] == "purchased")
    assert (done["event_date"], done["quantity"], done["purchase_price"]) == (
        "2026-06-30",
        "30.0",
        "85.0",
    )
    assert done["qualified_disposition_date"] == "2028-01-01"
    planned = next(v for v in espp if v["status"] == "scheduled")
    # Upcoming purchase at the offering end; shares not known yet (not 0).
    assert (planned["event_date"], planned["quantity"], planned["fmv"]) == (
        "2026-12-31",
        None,
        None,
    )
    for rec in out.records:
        assert not any("99990123" in c or "99990456" in c for c in rec.source)
    assert out.skipped_rows == 1  # Total row


def test_extraction_is_deterministic() -> None:
    for name, doc_type, label in (
        (ACTIVITY, "activity", ""),
        (REALIZED, "realized_gains", ""),
        (LOTS, "unrealized_lots", ""),
        (STOCK_PLAN, "stock_plan", "Stock Plan 5555"),
    ):
        one = extract(rows_of(name), ctx(doc_type, account_label=label))
        two = extract(rows_of(name), ctx(doc_type, account_label=label))
        assert [r.values for r in one.records] == [r.values for r in two.records]


def test_preview_summaries_cover_history_tables(wizard: Wizard) -> None:
    for name, doc_type, kw in (
        (ACTIVITY, "activity", {}),
        (REALIZED, "realized_gains", {}),
        (LOTS, "unrealized_lots", {}),
        (STOCK_PLAN, "stock_plan", {"account_label": "Stock Plan 5555"}),
    ):
        state = run_upload(wizard, name, doc_type, **kw)
        rows = preview_rows(state)
        assert len(rows) == state["counts"]["staged"]
        assert all(r["staged"] for r in rows)


# ---------------------------------------------------------------------------
# End to end through the wizard
# ---------------------------------------------------------------------------


def test_history_files_import_end_to_end(wizard: Wizard) -> None:
    receipt = accept(wizard, ACTIVITY, "activity", owner=OWNER)
    assert receipt["tables"][ACTIVITY_TABLE] == {"inserted": 11, "skipped_duplicate": 0}
    assert receipt["period"] == {"start": "2026-09-01", "end": "2026-11-20"}
    receipt = accept(wizard, REALIZED, "realized_gains", owner=OWNER)
    assert receipt["tables"][REALIZED_TABLE]["inserted"] == 4
    receipt = accept(wizard, LOTS, "unrealized_lots", owner=OWNER)
    assert receipt["tables"][OPEN_LOTS_TABLE]["inserted"] == 4
    receipt = accept(
        wizard, STOCK_PLAN, "stock_plan", owner=OWNER, account_label="Stock Plan 5555"
    )
    assert receipt["tables"][GRANTS_TABLE]["inserted"] == 4
    assert receipt["tables"][VESTS_TABLE]["inserted"] == 7
    assert count(wizard, ACTIVITY_TABLE) == 11
    assert count(wizard, REALIZED_TABLE) == 4
    assert count(wizard, OPEN_LOTS_TABLE) == 4
    # Accounts were linked to the chosen owner.
    owners = dict(wizard.target.account_owners())
    assert owners["Individual (****0011)"] == OWNER
    assert owners["Stock Plan (****5555)"] == OWNER
    # Provenance columns are filled.
    row = wizard.target.query(
        "SELECT source_file_sha256, source_line, import_receipt_id, importer "  # noqa: S608
        f"FROM {ACTIVITY_TABLE} LIMIT 1"
    )[0]
    assert len(row[0]) == 64 and row[1] > 0 and len(row[2]) == 64
    assert row[3] == "fidelity.activity"


def test_duplicate_upload_detected_and_retry_does_not_double_insert(
    wizard: Wizard,
) -> None:
    accept(wizard, ACTIVITY, "activity")
    again = run_upload(wizard, ACTIVITY, "activity")
    assert again.get("exact_duplicate") is True
    assert all(any(k == "duplicate" for k, _ in r["flags"]) for r in again["records"])
    wizard.accept(again["upload_id"])
    assert count(wizard, ACTIVITY_TABLE) == 11
    # An overlapping export (2 old rows + 1 new): only the new row lands.
    lines = (FIX / ACTIVITY).read_text(encoding="utf-8").splitlines()
    header = next(i for i, line in enumerate(lines) if line.startswith("Run Date"))
    new_row = (
        ' 11/27/2026,"Individual","Z99990011","INTEREST EARNED SYNTHETIC MONEY '
        'MARKET (SMMKT) (Cash)", SMMKT,"SYNTHETIC MONEY MARKET",Cash,,0.000,,,,2.22,'
        "Processing,"
    )
    overlap = (
        "\n".join([lines[header], new_row, *lines[header + 1 : header + 3]]) + "\n"
    )
    receipt = accept(wizard, "overlap.csv", "activity", data=overlap.encode())
    assert receipt["tables"][ACTIVITY_TABLE]["inserted"] == 1
    assert count(wizard, ACTIVITY_TABLE) == 12


def test_publish_retry_is_idempotent_at_the_target(wizard: Wizard) -> None:
    """A publish replayed after a crash inserts nothing twice (UNIQUE fingerprint)."""
    state = run_upload(wizard, REALIZED, "realized_gains")
    _positions, _bank, history = wizard._publishable(state, "r" * 64)  # noqa: SLF001
    first = wizard.target.publish([], [], [], history)
    second = wizard.target.publish([], [], [], history)
    assert first[REALIZED_TABLE] == {"inserted": 4, "skipped_duplicate": 0}
    assert second[REALIZED_TABLE] == {"inserted": 0, "skipped_duplicate": 4}


def test_rows_that_will_not_publish_are_held_back(wizard: Wizard) -> None:
    lines = (FIX / ACTIVITY).read_text(encoding="utf-8").splitlines()
    header = next(i for i, line in enumerate(lines) if line.startswith("Run Date"))
    broken = lines[header + 2].replace("62.25", "")  # income with no amount
    data = "\n".join([lines[header], broken, lines[header + 3]]) + "\n"
    state = run_upload(wizard, "broken.csv", "activity", data=data.encode())
    flags = [" ".join(t for _, t in r["flags"]) for r in state["records"]]
    assert "will not publish" in flags[0]
    receipt = wizard.accept(state["upload_id"])
    assert receipt["tables"][ACTIVITY_TABLE]["inserted"] == 1


def test_logs_carry_no_values(wizard: Wizard, caplog) -> None:
    with caplog.at_level(logging.DEBUG, logger="portfolio_utils.import_wizard"):
        accept(wizard, ACTIVITY, "activity", owner=OWNER)
        accept(wizard, STOCK_PLAN, "stock_plan", account_label="Stock Plan 5555")
        advisor_reads.income_monthly(wizard.target, as_of=AS_OF)
        advisor_reads.vesting_schedule(wizard.target, as_of=AS_OF)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert text
    for token in SENSITIVE:
        assert token not in text, token


# ---------------------------------------------------------------------------
# Income widget
# ---------------------------------------------------------------------------


def test_monthly_income_equals_the_fixture_sum(wizard: Wizard) -> None:
    accept(wizard, ACTIVITY, "activity", owner=OWNER)
    fig = advisor_reads.income_monthly(wizard.target, owner=OWNER, as_of=AS_OF)
    meta = fig["layout"]["meta"]
    assert meta["status"] == "ok"
    totals = meta["monthly_totals"]
    # Dividends + interest + capital-gain distributions; reinvestments,
    # foreign tax, buys, sells and contributions are not income.
    assert totals["2026-09"] == pytest.approx(120.50 + 4.10 + 60.00)
    assert totals["2026-10"] == pytest.approx(3.90)
    assert totals["2026-11"] == pytest.approx(15.00 + 62.25)
    # Months before the imported history are unknown, not 0.
    assert totals["2026-08"] is None and totals["2025-12"] is None
    assert len(totals) == 12
    roth = meta["by_group"]["Tax-free (Roth)"]
    assert (roth["2026-09"], roth["2026-10"], roth["2026-11"]) == (60.0, 0.0, 62.25)
    assert meta["by_group"]["Taxable"]["2026-10"] == pytest.approx(3.90)
    traces = {t["name"]: t for t in fig["data"]}
    assert set(traces) == {"Taxable", "Tax-free (Roth)"}
    assert traces["Taxable"]["y"][-1] == pytest.approx(15.0)
    assert traces["Taxable"]["y"][0] is None
    # group_by=account: one series per (masked) account.
    by_account = advisor_reads.income_monthly(
        wizard.target, as_of=AS_OF, group_by="account"
    )
    assert {t["name"] for t in by_account["data"]} == {
        "Individual (****0011)",
        "ROTH IRA (****0022)",
    }


def test_income_scope_and_states(wizard: Wizard) -> None:
    empty = advisor_reads.income_monthly(wizard.target, as_of=AS_OF)
    assert empty["layout"]["meta"]["status"] == "unknown"
    assert empty["data"] == []
    accept(wizard, ACTIVITY, "activity", owner=OWNER)
    # An owner without accounts: unknown, never zero.
    other = advisor_reads.income_monthly(wizard.target, owner="Nobody", as_of=AS_OF)
    assert other["layout"]["meta"]["status"] == "unknown"
    # One account only.
    roth = advisor_reads.income_monthly(
        wizard.target, account="ROTH IRA (****0022)", as_of=AS_OF
    )
    assert roth["layout"]["meta"]["monthly_totals"]["2026-11"] == pytest.approx(62.25)
    # History ends 2026-11-20: months after it are unknown and the chart is stale.
    later = advisor_reads.income_monthly(wizard.target, as_of=date(2027, 3, 1))
    meta = later["layout"]["meta"]
    assert meta["status"] == "stale"
    assert meta["monthly_totals"]["2027-01"] is None
    assert "stale" in later["layout"]["title"]["text"]

    def broken() -> None:
        raise OSError("down")

    down = advisor_reads.income_monthly(SqlTarget("x", broken, "sqlite"), as_of=AS_OF)
    assert down["layout"]["meta"]["status"] == "unavailable"


def test_income_zero_month_is_real_zero(wizard: Wizard) -> None:
    accept(wizard, ACTIVITY, "activity")
    fig = advisor_reads.income_monthly(
        wizard.target, account="ROTH IRA (****0022)", as_of=AS_OF
    )
    # October is inside the imported history with no Roth income: a real 0.
    assert fig["layout"]["meta"]["monthly_totals"]["2026-10"] == 0.0


# ---------------------------------------------------------------------------
# Vesting widget
# ---------------------------------------------------------------------------


def _price(
    wizard: Wizard, symbol: str, snapshot: str, qty: float, value: float
) -> None:
    wizard.target.publish(
        [
            {
                "snapshot_date": f"{snapshot} 00:00:00",
                "account_name": "Stock Plan (****5555)",
                "basket_name": "",
                "symbol": symbol,
                "description": "SYNTHETIC",
                "acquired": None,
                "term": "",
                "total_gain_loss": 0.0,
                "pct_gain_loss": 0.0,
                "current_value": value,
                "quantity": qty,
                "avg_cost_basis": 0.0,
                "cost_basis_total": 0.0,
                "transfer_avail_date": None,
                "share_source": "",
                "grant_date": None,
            }
        ],
        [],
        [],
    )


def test_vest_schedule_matches_the_fixture(wizard: Wizard) -> None:
    accept(
        wizard, STOCK_PLAN, "stock_plan", owner=OWNER, account_label="Stock Plan 5555"
    )
    _price(wizard, "SYNC", "2026-11-27", 10, 1500.0)  # last close 150.00
    rows = advisor_reads.vesting_schedule(wizard.target, owner=OWNER, as_of=AS_OF)
    got = [
        (r["event_date"], r["event"], r["plan"], r["shares"], r["est_value"])
        for r in rows
    ]
    assert got == [
        ("2026-12-31", "ESPP purchase", "ESPP", None, None),
        ("2027-02-15", "Vest", "RSU", 100.0, 15000.0),
        ("2027-05-15", "Vest", "RSU", 20.0, 3000.0),
        ("2028-02-15", "Vest", "RSU", 100.0, 15000.0),
    ]
    assert rows[0]["value_status"] == "shares unknown"
    assert rows[1]["value_status"] == "estimated at last close"
    assert rows[1]["last_close"] == 150.0 and rows[1]["price_date"] == "2026-11-27"
    assert {r["symbol"] for r in rows} == {"SYNC"}
    # A stale price is labelled, not hidden.
    stale = advisor_reads.vesting_schedule(wizard.target, as_of=date(2026, 12, 20))
    assert stale[1]["value_status"].startswith("stale price")


def test_updated_schedule_replaces_older_events(wizard: Wizard) -> None:
    accept(wizard, STOCK_PLAN, "stock_plan", account_label="Stock Plan 5555")
    text = (FIX / STOCK_PLAN).read_text(encoding="utf-8")
    updated = text.replace(
        "02/15/2025,RSU99990123,RSU,SYNC,400,02/15/2027,100,Unvested",
        "02/15/2025,RSU99990123,RSU,SYNC,400,02/15/2027,100,Forfeited",
    ).replace(
        "08/15/2026,RSU99990456,Restricted Stock Unit,SYNC,80,05/15/2027,20,Unvested",
        "08/15/2026,RSU99990456,Restricted Stock Unit,SYNC,80,05/15/2027,25,Unvested",
    )
    accept(
        wizard,
        "updated.csv",
        "stock_plan",
        data=updated.encode(),
        account_label="Stock Plan 5555",
    )
    rows = advisor_reads.vesting_schedule(wizard.target, as_of=AS_OF)
    got = {r["event_date"]: r["shares"] for r in rows}
    assert "2027-02-15" not in got  # forfeited
    assert got["2027-05-15"] == 25.0
    assert rows[-1]["value_status"] == "price unavailable"


def test_vesting_states(wizard: Wizard) -> None:
    assert advisor_reads.vesting_schedule(wizard.target, as_of=AS_OF)[0][
        "status"
    ].startswith("unknown")
    accept(wizard, STOCK_PLAN, "stock_plan", account_label="Stock Plan 5555")
    none = advisor_reads.vesting_schedule(wizard.target, as_of=date(2030, 1, 1))
    assert none[0]["status"].startswith("none upcoming")
    assert none[0]["shares"] is None
    assert advisor_reads.vesting_schedule(wizard.target, owner="Nobody", as_of=AS_OF)[
        0
    ]["status"].startswith("unknown")

    def broken() -> None:
        raise OSError("down")

    down = advisor_reads.vesting_schedule(SqlTarget("x", broken, "sqlite"), as_of=AS_OF)
    assert down[0]["status"].startswith("unavailable")


# ---------------------------------------------------------------------------
# HTTP: token gate and manifest
# ---------------------------------------------------------------------------


@pytest.fixture
def client(wizard: Wizard, monkeypatch) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    return TestClient(create_app(wizard))


ROUTES = (
    "/advisor/income/monthly",
    "/advisor/equity_comp/vesting",
    "/options/owners",
    "/options/accounts",
)


@pytest.mark.parametrize("route", ROUTES)
def test_new_routes_are_token_gated(
    client: TestClient, monkeypatch, route: str
) -> None:
    assert client.get(route).status_code == 403
    assert (
        client.get(route, headers={"Authorization": "Bearer wrong"}).status_code == 403
    )
    assert client.get(route, headers=AUTH).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    blocked = client.get(route, headers=AUTH)
    assert blocked.status_code == 503
    assert "not configured" in blocked.json()["detail"]


def test_routes_serve_the_widgets(client: TestClient, wizard: Wizard) -> None:
    accept(wizard, ACTIVITY, "activity", owner=OWNER)
    fig = client.get(
        "/advisor/income/monthly",
        params={"owner": OWNER, "snapshot_date": "2026-11-30"},
        headers=AUTH,
    ).json()
    assert fig["layout"]["meta"]["monthly_totals"]["2026-11"] == pytest.approx(77.25)
    owners = client.get("/options/owners", headers=AUTH).json()
    assert {"label": OWNER, "value": OWNER} in owners
    accounts = [
        o["value"] for o in client.get("/options/accounts", headers=AUTH).json()
    ]
    assert "Individual (****0011)" in accounts
    assert not any("99990011" in a for a in accounts)
    vest = client.get(
        "/advisor/equity_comp/vesting",
        params={"snapshot_date": "2026-11-30"},
        headers=AUTH,
    ).json()
    assert vest[0]["status"].startswith("unknown")


def test_manifest_has_the_two_real_widgets() -> None:
    manifest = widgets_manifest()
    income, vesting = manifest["pm_pf_income"], manifest["adv_plan_vesting"]
    assert income["type"] == "chart" and income["endpoint"] == "advisor/income/monthly"
    assert vesting["type"] == "table"
    assert vesting["endpoint"] == "advisor/equity_comp/vesting"
    for spec in (income, vesting):
        assert not spec["name"].startswith("MOCK")
        names = [p["paramName"] for p in spec["params"]]
        assert names[:3] == ["owner", "account", "snapshot_date"]
        # Aggregates and upcoming events: the AI sidebar may read them.
        assert not spec.get("disableRetrievalForCopilot")
    assert (income["gridData"]["w"], income["gridData"]["h"]) == (20, 10)
    assert (vesting["gridData"]["w"], vesting["gridData"]["h"]) == (16, 8)
    # The wizard's document choices include the four history types.
    form = next(
        p for p in manifest["import_wizard"]["params"] if p.get("type") == "form"
    )
    options = {o["value"] for o in form["inputParams"][0]["options"]}
    assert {
        "fidelity:activity",
        "fidelity:realized_gains",
        "fidelity:unrealized_lots",
        "fidelity:stock_plan",
    } <= options


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_history_columns_match_ddl_and_sandbox(tmp_path: Path) -> None:
    target = sandbox_target(str(tmp_path / "s.sqlite"))
    conn = target._connect()  # noqa: SLF001
    try:
        for table, ddl in DDL.items():
            cols = ddl_columns(ddl)
            assert tuple(cols) == HISTORY_COLUMNS[table]
            assert "fingerprint" in cols
            assert set(PROVENANCE_COLUMNS) <= set(cols)
            assert "UNIQUE KEY" in ddl and "(fingerprint)" in ddl
            sandbox = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            assert set(cols) <= sandbox
    finally:
        conn.close()


def test_migration_is_dry_run_by_default(capsys) -> None:
    def never(_db: str) -> None:
        raise AssertionError("dry run must not connect")

    assert migrate_run(["--database", "synthetic_db"], connect=never) == 0
    out = capsys.readouterr().out
    assert "dry run" in out
    for table in DDL:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in out


def test_migration_apply_creates_missing_tables_once() -> None:
    executed: list[str] = []
    created: set[str] = {"realized_lots"}

    class Cur:
        last = ""

        def execute(self, sql: str) -> None:
            executed.append(sql)
            if sql.startswith("CREATE TABLE IF NOT EXISTS"):
                created.add(sql.split()[5])
            Cur.last = sql

        def fetchone(self):
            name = Cur.last.split("'")[1] if "'" in Cur.last else ""
            return (name,) if name in created else None

    class Conn:
        def cursor(self):
            return Cur()

        def commit(self) -> None:
            pass

        def close(self) -> None:
            pass

    assert (
        migrate_run(["--database", "d", "--apply", "--yes"], connect=lambda _: Conn())
        == 0
    )
    creates = [s for s in executed if s.startswith("CREATE")]
    assert len(creates) == 4  # realized_lots already existed
    assert not any(s.startswith(("DROP", "ALTER")) for s in executed)


def test_header_check_cli_prints_column_names_only(capsys) -> None:
    assert (
        fidelity_history.main(
            ["--check-headers", str(FIX / ACTIVITY), "--doc-type", "activity"]
        )
        == 0
    )
    out = capsys.readouterr().out
    report = json.loads(out)
    layout = report["layouts"][0]
    assert report["ok"] and layout["missing_required"] == []
    assert layout["matched"]["amount"] == "Amount ($)"
    assert "Cash Balance ($)" in layout["ignored_columns"]
    for token in ("99990011", "62.25", "SYNTHETIC DIVIDEND"):
        assert token not in out
    # The wrong document type reports the missing columns and fails.
    assert (
        fidelity_history.main(
            ["--check-headers", str(FIX / ACTIVITY), "--doc-type", "realized_gains"]
        )
        == 1
    )
    stock = fidelity_history.header_report(rows_of(STOCK_PLAN), "stock_plan")
    assert [r["missing_required"] for r in stock] == [[], []]


def test_module_exports() -> None:
    assert set(fidelity_history.EXTRACTORS) == {
        "activity",
        "realized_gains",
        "unrealized_lots",
        "stock_plan",
    }
