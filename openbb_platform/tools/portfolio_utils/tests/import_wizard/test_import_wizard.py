"""Tests for the document import wizard (#1488). Synthetic fixtures only.

No test touches MySQL: the publish target is an isolated SQLite sandbox in
``tmp_path`` (and the package conftest installs the DB guard).
"""

# ruff: noqa: D103

from __future__ import annotations

import base64
import io
import json
import logging
import os
import sqlite3
import zipfile
from datetime import date
from pathlib import Path

import pytest
from portfolio_utils.import_wizard import importers, service
from portfolio_utils.import_wizard.importers import Context, extract
from portfolio_utils.import_wizard.migrate_bank_transactions import (
    BANK_TRANSACTIONS_DDL,
    run as migrate_run,
)
from portfolio_utils.import_wizard.publish import BANK_COLUMNS, sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard, WizardError
from portfolio_utils.import_wizard.store import EvidenceStore, StoreError
from portfolio_utils.import_wizard.validate import Limits, validate

FIX = Path(__file__).parent / "fixtures"
# Values from the synthetic fixtures that must never reach a log line.
SENSITIVE = (
    "99990001",
    "99990002",
    "SYNTHETIC",
    "Individual",
    "2,000.00",
    "500.00",
    "-5.00",
    "24000000000000000000001",
)


def fixture(name: str) -> bytes:
    return (FIX / name).read_bytes()


def rows_of(name: str) -> list[list[str]]:
    result = validate(fixture(name), name)
    assert result.ok, result.reason
    return result.rows


@pytest.fixture
def wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    target = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, target)


def sandbox_rows(wizard: Wizard, table: str) -> int:
    path = wizard.target._connect  # noqa: SLF001 - test reads the sandbox
    conn = path()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
    finally:
        conn.close()


def run_upload(
    wizard: Wizard, name: str, institution: str, doc_type: str, **kw
) -> dict:
    upload_id = wizard.submit(
        UploadRequest(
            institution=institution,
            doc_type=doc_type,
            filename=name,
            data=kw.pop("data", None) or fixture(name),
            **kw,
        )
    )
    return wizard.process(upload_id)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_csv_fixtures_validate() -> None:
    for name in (
        "fidelity_positions_synthetic.csv",
        "bofa_checking_synthetic.csv",
        "bofa_credit_card_synthetic.csv",
    ):
        result = validate(fixture(name), name)
        assert result.ok and result.kind == "csv" and result.encoding == "utf-8-sig"


def test_csv_injection_is_rejected() -> None:
    result = validate(fixture("injection_synthetic.csv"), "x.csv")
    assert not result.ok and "formula-like" in result.reason


@pytest.mark.parametrize("name", ["x.exe", "x.xlsm", "x.xls", "x", "../x.csv.sh"])
def test_extension_allow_list(name: str) -> None:
    assert not validate(b"a,b\n1,2\n", name).ok


def test_oversize_is_rejected() -> None:
    data = b"a,b\n" + b"1,2\n" * 100
    result = validate(data, "x.csv", Limits(max_bytes=64))
    assert not result.ok and "limit" in result.reason


def test_extension_must_match_content() -> None:
    assert "does not match" in validate(b"%PDF-1.4 hello", "x.csv").reason
    assert "does not match" in validate(b"a,b\n1,2\n", "x.xlsx").reason


def _zip(members: dict[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_macro_workbook_is_rejected() -> None:
    data = _zip(
        {
            "[Content_Types].xml": b"<Types>application/vnd.ms-excel.sheet.macroEnabled</Types>",
            "xl/workbook.xml": b"<workbook/>",
            "xl/vbaProject.bin": b"\x00macro",
        }
    )
    result = validate(data, "statement.xlsx")
    assert not result.ok and "macros" in result.reason


def test_external_link_workbook_is_rejected() -> None:
    data = _zip(
        {
            "[Content_Types].xml": b"<Types/>",
            "xl/externalLinks/externalLink1.xml": b"<externalLink/>",
        }
    )
    assert "external links" in validate(data, "x.xlsx").reason


def test_xlsx_values_only_and_formulas_not_evaluated(tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in importers_rows_bofa_card():
        ws.append(row)
    ws.append(["11/20/2026", "R9", "SYNTHETIC SHOP", "", "=1+1"])
    path = tmp_path / "card.xlsx"
    wb.save(path)
    result = validate(path.read_bytes(), "card.xlsx")
    assert result.ok and result.kind == "xlsx"
    assert any("formulas" in w for w in result.warnings)
    # No cached value was saved, so the formula cell reads as empty: never evaluated.
    assert result.rows[-1][-1] == ""


def importers_rows_bofa_card() -> list[list[str]]:
    return rows_of("bofa_credit_card_synthetic.csv")


def test_zip_slip_is_rejected() -> None:
    data = _zip({"../evil.csv": fixture("bofa_credit_card_synthetic.csv")})
    result = validate(data, "export.zip")
    assert not result.ok and "unsafe path" in result.reason


def test_zip_absolute_and_backslash_paths_rejected() -> None:
    assert "unsafe path" in validate(_zip({"/etc/x.csv": b"a\n"}), "e.zip").reason
    assert "unsafe path" in validate(_zip({"a\\..\\x.csv": b"a\n"}), "e.zip").reason


def test_zip_bomb_ratio_is_rejected() -> None:
    data = _zip({"big.csv": b"a," * 2_000_000})
    result = validate(data, "export.zip")
    assert not result.ok and "compression ratio" in result.reason


def test_nested_archive_is_rejected() -> None:
    inner = _zip({"a.csv": b"a,b\n1,2\n"})
    assert "nested" in validate(_zip({"inner.zip": inner}), "x.zip").reason


def test_zip_with_single_csv_is_imported() -> None:
    data = _zip({"card.csv": fixture("bofa_credit_card_synthetic.csv")})
    result = validate(data, "export.zip")
    assert result.ok and result.kind == "csv" and len(result.rows) == 4


def test_pdf_active_content_is_rejected() -> None:
    assert (
        "active content"
        in validate(b"%PDF-1.7 /OpenAction /JavaScript", "s.pdf").reason
    )
    ok = validate(b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj", "s.pdf")
    assert ok.ok and ok.kind == "pdf"


# ---------------------------------------------------------------------------
# Importers
# ---------------------------------------------------------------------------


def test_fidelity_positions_extract_and_mask() -> None:
    out = extract(
        rows_of("fidelity_positions_synthetic.csv"), Context("fidelity", "positions")
    )
    assert not out.problem
    assert [r.values["symbol"] for r in out.records] == ["SPAXX", "AAA", "BBB", "CCC"]
    assert out.skipped_rows == 1  # Pending Activity
    assert out.records[1].values["snapshot_date"] == "2026-11-30 00:00:00"
    assert out.records[1].values["account_name"] == "SYNTHETIC Individual (****0001)"
    assert out.records[1].values["cost_basis_total"] == 400.0
    blob = json.dumps([[r.values, r.source] for r in out.records])
    assert "99990001" not in blob and "99990002" not in blob


def test_fidelity_lots_need_acquired_and_flag_corrections() -> None:
    rows = rows_of("fidelity_lots_synthetic.csv")
    out = extract(rows, Context("fidelity", "lots", as_of=date(2026, 11, 30)))
    assert [r.values["acquired"] for r in out.records][:2] == [
        "2024-01-15",
        "2026-06-01",
    ]
    assert any("cost basis total" in t for _, t in out.records[2].flags)
    no_date = extract(rows, Context("fidelity", "lots"))
    assert "as-of" in no_date.problem
    positions = extract(
        rows_of("bofa_checking_synthetic.csv"), Context("fidelity", "lots")
    )
    assert positions.problem


def test_bofa_checking_extract() -> None:
    ctx = Context("bofa", "checking", account_label="Checking 0000-1234")
    out = extract(rows_of("bofa_checking_synthetic.csv"), ctx)
    assert not out.problem
    assert len(out.records) == 5 and out.skipped_rows == 1
    assert out.records[0].values["account_name"] == "Checking (****1234)"
    assert out.records[0].values["amount"] == "2000.00"
    fps = {r.values["txn_fingerprint"] for r in out.records}
    assert len(fps) == 5  # two identical coffees keep distinct fingerprints
    assert not any(k == "correction" for r in out.records for k, _ in r.flags)


def test_bofa_card_and_layout_mismatch() -> None:
    card = extract(
        rows_of("bofa_credit_card_synthetic.csv"),
        Context("bofa", "credit_card", account_label="Card 9876"),
    )
    assert len(card.records) == 3 and card.records[0].values["amount"] == "-25.99"
    wrong = extract(
        rows_of("bofa_credit_card_synthetic.csv"),
        Context("bofa", "checking", account_label="Checking 1"),
    )
    assert "does not match" in wrong.problem


def test_extraction_is_deterministic() -> None:
    ctx = Context("bofa", "checking", account_label="Checking 1234")
    a = extract(rows_of("bofa_checking_synthetic.csv"), ctx)
    b = extract(rows_of("bofa_checking_synthetic.csv"), ctx)
    assert [r.values for r in a.records] == [r.values for r in b.records]


# ---------------------------------------------------------------------------
# Service: quarantine, duplicates, idempotent accept, receipts, logging
# ---------------------------------------------------------------------------


def test_quarantine_never_reaches_extraction(wizard: Wizard, monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(service, "extract", lambda *a, **k: calls.append(1))
    for name, data in (
        ("x.csv", fixture("injection_synthetic.csv")),
        ("x.zip", _zip({"../evil.csv": b"a,b\n1,2\n"})),
        ("x.xlsx", _zip({"[Content_Types].xml": b"<T/>", "xl/vbaProject.bin": b"m"})),
    ):
        state = run_upload(
            wizard, name, "bofa", "credit_card", data=data, account_label="Card 1"
        )
        assert state["state"] == "failed" and state["quarantined"]
    assert calls == []
    quarantined = wizard.store.list_quarantine()
    assert len(quarantined) == 3 and all(q["reason"] for q in quarantined)
    assert not list((wizard.store.root / "inbox").iterdir())


def test_malformed_layout_is_quarantined(wizard: Wizard) -> None:
    state = run_upload(wizard, "malformed_synthetic.csv", "fidelity", "positions")
    assert state["state"] == "failed" and state["step"] == "extract"


def test_accept_publishes_once_with_receipt(wizard: Wizard) -> None:
    state = run_upload(
        wizard,
        "fidelity_positions_synthetic.csv",
        "fidelity",
        "positions",
        owner="Synth Owner",
    )
    assert state["state"] == "blocked" and state["counts"]["staged"] == 4
    receipt = wizard.accept(state["upload_id"])
    assert receipt["tables"]["Portfolio_Positions"]["inserted"] == 4
    assert receipt["tables"]["Account_Owner"]["inserted"] == 2
    assert (
        receipt["importer"] == "fidelity.positions"
        and receipt["file_sha256"] == state["sha256"]
    )
    stored = wizard.store.read_receipt(receipt["receipt_id"])
    assert stored == receipt
    original = wizard.store.root / receipt["original"]
    assert original.is_file()
    if os.name == "posix":
        assert (original.stat().st_mode & 0o777) == 0o400
        assert (
            wizard.store.receipt_path(receipt["receipt_id"]).stat().st_mode & 0o777
        ) == 0o400
    assert sandbox_rows(wizard, "Portfolio_Positions") == 4
    assert sandbox_rows(wizard, "portfolio_basket") == 4
    # Accepting again returns the same receipt and publishes nothing.
    assert wizard.accept(state["upload_id"]) == receipt
    assert sandbox_rows(wizard, "Portfolio_Positions") == 4


def test_duplicate_upload_detected_and_retry_idempotent(wizard: Wizard) -> None:
    kw = {"account_label": "Checking 1234", "owner": "Synth Owner"}
    first = run_upload(wizard, "bofa_checking_synthetic.csv", "bofa", "checking", **kw)
    wizard.accept(first["upload_id"])
    assert sandbox_rows(wizard, "bank_transactions") == 5
    second = run_upload(wizard, "bofa_checking_synthetic.csv", "bofa", "checking", **kw)
    assert second["exact_duplicate"] and first["upload_id"] in second["duplicate_of"]
    assert second["counts"]["duplicates"] == 5
    receipt = wizard.accept(second["upload_id"])
    assert receipt["upload_id"] == first["upload_id"]  # the earlier receipt
    assert sandbox_rows(wizard, "bank_transactions") == 5
    # The identical bytes are kept once as evidence; no source was deleted.
    assert len(list((wizard.store.root / "originals").iterdir())) == 1


def test_crash_after_commit_retry_does_not_double_import(
    wizard: Wizard, monkeypatch
) -> None:
    state = run_upload(
        wizard,
        "bofa_credit_card_synthetic.csv",
        "bofa",
        "credit_card",
        account_label="Card 9876",
    )
    real = wizard.store.write_receipt

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(wizard.store, "write_receipt", boom)
    with pytest.raises(OSError):
        wizard.accept(state["upload_id"])
    assert sandbox_rows(wizard, "bank_transactions") == 3
    monkeypatch.setattr(wizard.store, "write_receipt", real)
    receipt = wizard.accept(state["upload_id"])
    assert receipt["tables"]["bank_transactions"] == {
        "inserted": 0,
        "skipped_duplicate": 3,
    }
    assert sandbox_rows(wizard, "bank_transactions") == 3


def test_positions_retry_after_crash_skips_published_rows(
    wizard: Wizard, monkeypatch
) -> None:
    state = run_upload(
        wizard, "fidelity_positions_synthetic.csv", "fidelity", "positions"
    )

    def boom(*_a, **_k):
        raise OSError("disk full")

    real = wizard.store.write_receipt
    monkeypatch.setattr(wizard.store, "write_receipt", boom)
    with pytest.raises(OSError):
        wizard.accept(state["upload_id"])
    assert sandbox_rows(wizard, "Portfolio_Positions") == 4
    monkeypatch.setattr(wizard.store, "write_receipt", real)
    receipt = wizard.accept(state["upload_id"])
    assert receipt["tables"]["Portfolio_Positions"] == {
        "inserted": 0,
        "skipped_duplicate": 4,
    }
    assert sandbox_rows(wizard, "Portfolio_Positions") == 4


def test_reject_moves_to_quarantine(wizard: Wizard) -> None:
    state = run_upload(
        wizard,
        "bofa_credit_card_synthetic.csv",
        "bofa",
        "credit_card",
        account_label="Card 1",
    )
    wizard.reject(state["upload_id"])
    assert wizard.store.load_state(state["upload_id"])["state"] == "rejected"
    with pytest.raises(WizardError):
        wizard.accept(state["upload_id"])
    assert sandbox_rows(wizard, "bank_transactions") == 0


def test_unmapped_account_is_flagged(wizard: Wizard) -> None:
    state = run_upload(
        wizard, "fidelity_positions_synthetic.csv", "fidelity", "positions"
    )
    assert state["counts"]["unmapped"] == 4


def test_existing_mapping_is_reused(wizard: Wizard) -> None:
    conn = wizard.target._connect()  # noqa: SLF001
    conn.execute(
        "INSERT INTO Account_Owner (account_name, owner) VALUES (?, ?)",
        ("SYNTHETIC Individual (Z99990001)", "Synth Owner"),
    )
    conn.commit()
    conn.close()
    state = run_upload(
        wizard, "fidelity_positions_synthetic.csv", "fidelity", "positions"
    )
    names = {r["values"]["account_name"] for r in state["records"]}
    assert "SYNTHETIC Individual (Z99990001)" in names
    assert state["counts"]["unmapped"] == 1  # only the Roth account (1 row) is new


def test_logs_carry_counts_and_hashes_only(wizard: Wizard, caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        for name, inst, doc, kw in (
            ("fidelity_positions_synthetic.csv", "fidelity", "positions", {}),
            (
                "bofa_checking_synthetic.csv",
                "bofa",
                "checking",
                {"account_label": "Chk 1234"},
            ),
            (
                "bofa_credit_card_synthetic.csv",
                "bofa",
                "credit_card",
                {"account_label": "Card 1"},
            ),
        ):
            state = run_upload(wizard, name, inst, doc, **kw)
            wizard.accept(state["upload_id"])
        run_upload(
            wizard,
            "x.csv",
            "bofa",
            "credit_card",
            data=fixture("injection_synthetic.csv"),
        )
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "completed receipt=" in text and "sha256=" in text
    for value in SENSITIVE:
        assert value not in text


def test_invalid_ids_and_choices_are_refused(wizard: Wizard) -> None:
    with pytest.raises(StoreError):
        wizard.accept("../../etc/passwd")
    with pytest.raises(WizardError):
        wizard.submit(UploadRequest("other", "positions", "x.csv", b"a"))
    with pytest.raises(WizardError):
        wizard.submit(
            UploadRequest("bofa", "checking", "x.csv", b"a", owner="<script>")
        )


# ---------------------------------------------------------------------------
# Migration and schema contract
# ---------------------------------------------------------------------------


def test_migration_is_dry_run_by_default(capsys) -> None:
    def never(_db: str):
        raise AssertionError("dry run must not connect")

    assert migrate_run(["--database", "sandbox_db"], connect=never) == 0
    assert "dry run" in capsys.readouterr().out


def test_migration_apply_creates_once() -> None:
    executed: list[str] = []

    class Cur:
        exists = False

        def execute(self, sql: str) -> None:
            executed.append(sql)
            if sql.startswith("CREATE"):
                Cur.exists = True

        def fetchone(self):
            return ("bank_transactions",) if Cur.exists else None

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
    assert sum(s.startswith("CREATE") for s in executed) == 1
    migrate_run(["--database", "d", "--apply", "--yes"], connect=lambda _: Conn())
    assert sum(s.startswith("CREATE") for s in executed) == 1


def test_bank_columns_match_ddl_and_sandbox(tmp_path: Path) -> None:
    ddl_cols = {
        line.split()[0]
        for line in BANK_TRANSACTIONS_DDL.splitlines()[1:]
        if line.strip()
        and line.split()[0].islower()
        and line.split()[0] not in ("id", "created_at")
    }
    assert ddl_cols == set(BANK_COLUMNS)
    target = sandbox_target(str(tmp_path / "s.sqlite"))
    conn = target._connect()  # noqa: SLF001
    cols = {r[1] for r in conn.execute("PRAGMA table_info(bank_transactions)")}
    conn.close()
    assert set(BANK_COLUMNS) <= cols


def test_sandbox_is_sqlite_file(tmp_path: Path) -> None:
    target = sandbox_target(str(tmp_path / "s.sqlite"))
    target.account_owners()
    assert sqlite3.connect(tmp_path / "s.sqlite").execute("SELECT 1").fetchone() == (1,)


def test_importers_doc_types_cover_ui() -> None:
    # "owner" carries the owner configuration documents (#1493).
    assert set(importers.DOC_TYPES) == {"fidelity", "bofa", "owner"}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()
