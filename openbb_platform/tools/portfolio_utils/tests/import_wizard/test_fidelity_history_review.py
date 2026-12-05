"""Review fixes for Fidelity history imports (#1495, AC-04).

Masking of the merged account column and labels, amount sign handling and
per-series income coverage. Synthetic data only; SQLite sandbox in tmp_path.
"""

# ruff: noqa: D103

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from portfolio_utils.import_wizard import advisor_reads
from portfolio_utils.import_wizard.fidelity_history import extract, parse_amount
from portfolio_utils.import_wizard.importers import Context
from portfolio_utils.import_wizard.masking import (
    digit_count,
    is_masked_ok,
    mask_label,
)
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.validate import validate
from portfolio_utils.import_wizard.widgets import preview_rows

AS_OF = date(2026, 11, 30)
HEADER = "Run Date,Account Name / Number,Action,Symbol,Amount ($)\n"
DIV = "DIVIDEND RECEIVED X (X) (Cash)"
SINGLE = "Run Date,Action,Symbol,Amount ($)\n" f" 11/20/2026,{DIV},X,15.00\n"


def csv_of(*rows: str) -> bytes:
    return (HEADER + "\n".join(rows) + "\n").encode()


def rows_of(data: bytes) -> list[list[str]]:
    result = validate(data, "x.csv")
    assert result.ok, result.reason
    return result.rows


def ctx(**kw) -> Context:
    return Context(institution="fidelity", doc_type="activity", **kw)


def digits(text: object) -> int:
    return sum(ch.isdigit() for ch in str(text))


@pytest.fixture
def wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    target = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, target)


def upload(wizard: Wizard, data: bytes) -> dict:
    upload_id = wizard.submit(
        UploadRequest(
            institution="fidelity",
            doc_type="activity",
            filename="x.csv",
            data=data,
        )
    )
    return wizard.process(upload_id)


# ---- 1. merged account column ------------------------------------------------


def test_merged_account_column_never_leaks_the_full_number(wizard: Wizard) -> None:
    data = csv_of(
        f" 11/20/2026,Individual - Z99990011,{DIV},X,5.00",
        f" 11/20/2026,Z99990022,{DIV},X,6.00",
        f" 11/20/2026,ROTH 99-99-0033,{DIV},X,7.00",
    )
    out = extract(rows_of(data), ctx())
    assert not out.problem and len(out.records) == 3
    for rec in out.records:
        assert digits(rec.values["account_name"]) <= 4, rec.values["account_name"]
        assert digits(rec.source[1]) <= 4, rec.source
    shown = json.dumps(preview_rows(upload(wizard, data)))
    for full in ("99990011", "99990022", "99-99-0033"):
        assert full not in shown


# ---- 2. label separator bypass -----------------------------------------------


@pytest.mark.parametrize(
    "label", ["Stock Plan 12.345.678", "Plan 4111-1111-1111-1111", "Z 1234 5678"]
)
def test_label_masks_separator_split_digits(label: str) -> None:
    out = extract(rows_of(SINGLE.encode()), ctx(account_label=label))
    name = out.records[0].values["account_name"]
    assert digits(name) <= 4, name
    assert "****" in name


def test_masking_helper_semantics() -> None:
    assert digit_count("1.234.567") == 7 and not is_masked_ok("1.234.567")
    assert is_masked_ok("Plan 1234")
    assert mask_label("Plan 1234") == "Plan 1234"
    assert mask_label("Stock Plan 12.345.678") == "Stock Plan ****5678"
    assert digits(mask_label("4111-1111-1111-1111")) == 4


# ---- 3. parse_amount signs ---------------------------------------------------


def test_parse_amount_signs_and_unbalanced_parentheses() -> None:
    assert parse_amount("$-12.00") == (Decimal("-12.00"), False)
    assert parse_amount("-$12.00") == (Decimal("-12.00"), False)
    assert parse_amount("($12.00)") == (Decimal("-12.00"), False)
    assert parse_amount("(12") == (None, True)
    assert parse_amount("12)") == (None, True)
    assert parse_amount("--") == (None, False)
    assert parse_amount("1,234.56") == (Decimal("1234.56"), False)
    assert parse_amount("   ") == (None, False)
    assert parse_amount("") == (None, False)
    assert parse_amount("$--5") == (None, True)


def test_unbalanced_parenthesis_amount_is_flagged_in_the_row() -> None:
    data = csv_of(" 11/20/2026,Individual - Z99990011,BUY X (X) (Cash),X,(5")
    rec = extract(rows_of(data), ctx()).records[0]
    assert rec.values["amount"] is None
    assert any("amount unreadable" in text for _, text in rec.flags)


# ---- 4. per-series income coverage -------------------------------------------


def test_income_gap_before_a_later_starting_account(wizard: Wizard) -> None:
    data = csv_of(
        f" 09/10/2026,Individual - Z99990011,{DIV},X,10.00",
        f" 10/10/2026,Individual - Z99990011,{DIV},X,11.00",
        f" 11/10/2026,Individual - Z99990011,{DIV},X,12.00",
        f" 11/12/2026,ROTH IRA - Z99990022,{DIV},X,5.00",
    )
    state = upload(wizard, data)
    wizard.accept(state["upload_id"])
    fig = advisor_reads.income_monthly(wizard.target, as_of=AS_OF, group_by="account")
    meta = fig["layout"]["meta"]
    roth = next(v for k, v in meta["by_group"].items() if k.startswith("ROTH"))
    indiv = next(v for k, v in meta["by_group"].items() if k.startswith("Individual"))
    assert roth["2026-09"] is None and roth["2026-10"] is None
    assert roth["2026-11"] == 5.0
    assert indiv["2026-09"] == 10.0
    trace = next(t for t in fig["data"] if t["name"].startswith("ROTH"))
    assert trace["y"][-3:-1] == [None, None]
    assert meta["monthly_totals"]["2026-09"] == 10.0
