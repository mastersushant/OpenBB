"""Advisor cash flow and obligations (#1497). Synthetic data only.

The DB is replaced by a fake ``load_transactions``; no MySQL connection is made.
"""

# ruff: noqa: D103
# pylint: disable=redefined-outer-name,protected-access,missing-function-docstring

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_portfolio import (
    access,
    advisor_cashflow as ac,
)

TOKEN = "synthetic-test-token-1497"  # noqa: S105
AS_OF = "2026-12-05"
ROOT = Path(__file__).resolve().parents[4]
TEMPLATES = ROOT / "deploy" / "docker" / "advisor-templates"

CHK, SAVG, CARD = (
    "BofA Checking (****1111)",
    "BofA Savings (****2222)",
    "BofA Card (****3333)",
)


def row(account, atype, day, payee, amount, desc=""):
    return {
        "account_name": account,
        "account_type": atype,
        "posted_date": day,
        "payee": payee,
        "description": desc or payee,
        "amount": amount,
    }


def synthetic_rows():
    rows = []
    for month in ("2026-09", "2026-10", "2026-11"):
        rows += [
            row(CHK, "checking", f"{month}-01", "", -2000.00, "ACME PROPERTIES RENT"),
            row(CHK, "checking", f"{month}-02", "", 5000.00, "EMPLOYER PAYROLL"),
            row(CHK, "checking", f"{month}-10", "", -300.00, "GROCERY MART #12"),
            row(
                CHK,
                "checking",
                f"{month}-20",
                "",
                -1000.00,
                "BANK OF AMERICA CREDIT CARD PAYMENT",
            ),
            row(CARD, "credit_card", f"{month}-21", "PAYMENT - THANK YOU", 1000.00),
            row(CARD, "credit_card", f"{month}-15", "SHOP ONLINE", -150.00),
            row(
                CHK,
                "checking",
                f"{month}-25",
                "",
                -500.00,
                "ONLINE BANKING TRANSFER TO SAVG 2222",
            ),
            row(
                SAVG,
                "savings",
                f"{month}-26",
                "",
                500.00,
                "ONLINE BANKING TRANSFER FROM CHK 1111",
            ),
        ]
    rows.append(row(CARD, "credit_card", "2026-11-18", "SHOP ONLINE", 150.00, "RETURN"))
    return rows


@pytest.fixture()
def rows():
    return synthetic_rows()


def by_month(txns, month_rows=None):
    return {r["month"]: r for r in ac.monthly_cashflow(txns, date.fromisoformat(AS_OF))}


def classified(rows, rules=None):
    return ac.classify(ac.to_txns(rows), rules or ac.DEFAULT_RULES)


def test_card_repayment_excluded_from_both_sides(rows):
    nov = by_month(classified(rows))["2026-11"]
    assert nov["inflow"] == 5000.00
    assert nov["outflow"] == 2300.00 + 150.00  # rent + groceries + card spend
    assert nov["card_payments_excluded"] == 1000.00
    assert nov["transfers_excluded"] == 500.00
    assert nov["refunds"] == 150.00
    assert nov["net"] == 5000.00 - 2450.00


def test_linked_accounts_pair_without_pattern():
    rows = [
        row(CHK, "checking", "2026-11-03", "", -1000.00, "MYSTERY DEBIT"),
        row(CARD, "credit_card", "2026-11-05", "", 1000.00, "MYSTERY CREDIT"),
    ]
    rules = {**ac.DEFAULT_RULES, "linked_accounts": [[CHK, CARD]]}
    txns = classified(rows, rules)
    assert {t.category for t in txns} == {ac.CARD_PAYMENT}
    assert all(t.reason == "paired" for t in txns)
    # a gap beyond the window is NOT a pair: debit is spending, card credit a refund
    rows[1]["posted_date"] = "2026-11-09"
    assert {t.category for t in classified(rows, rules)} == {ac.SPENDING, ac.REFUND}


def test_same_account_equal_amounts_do_not_pair():
    rows = [
        row(CHK, "checking", "2026-11-03", "", -40.00, "DEBIT A"),
        row(CHK, "checking", "2026-11-03", "", 40.00, "SOMETHING ELSE"),
    ]
    assert {t.category for t in classified(rows)} == {ac.SPENDING, ac.INCOME}


def test_owner_rule_can_force_income():
    rows = [
        row(CHK, "checking", "2026-11-03", "", -75.00, "OUT"),
        row(SAVG, "savings", "2026-11-03", "", 75.00, "ZELLE FROM ROOMMATE"),
    ]
    linked = {**ac.DEFAULT_RULES, "linked_accounts": [[CHK, SAVG]]}
    assert {t.category for t in classified(rows, linked)} == {ac.TRANSFER}
    rules = {
        **linked,
        "payee_rules": [
            {
                "id": "x",
                "category": "income",
                "direction": "credit",
                "contains": ["roommate"],
            }
        ]
        + ac.DEFAULT_RULES["payee_rules"],
    }
    cats = {t.text: t.category for t in classified(rows, rules)}
    assert cats["ZELLE FROM ROOMMATE"] == ac.INCOME
    assert cats["OUT"] == ac.SPENDING


def test_no_data_month_is_omitted_not_zero(rows):
    months = by_month(classified(rows))
    assert "2026-08" not in months and "2026-12" not in months
    assert ac.monthly_cashflow([], date(2026, 12, 5)) == []


def test_current_month_is_partial(rows):
    rows.append(row(CHK, "checking", "2026-12-02", "", -10.0, "COFFEE"))
    months = by_month(classified(rows))
    assert months["2026-12"]["state"] == "partial"
    assert months["2026-11"]["state"] == "complete"
    assert months["2026-12"]["data_through"] == "2026-12-02"


def test_detected_rent_recurs_and_owner_blank_amount_is_unknown(rows, tmp_path):
    csv_path = tmp_path / "obligations.csv"
    csv_path.write_text(
        "item,account,frequency,due_day,due_date,amount,note\n"
        "Water bill,Checking (****1111),monthly,12,,,varies\n"
        "Insurance,,annual,,2026-12-20,1200.00,\n",
        encoding="utf-8",
    )
    txns = classified(rows)
    out = ac.obligations(txns, date(2026, 11, 20), 60, ac.DEFAULT_RULES, str(csv_path))
    water = [r for r in out if r["item"] == "Water bill"]
    assert water and all(r["amount"] is None and r["state"] == "unknown" for r in water)
    assert {r["source"] for r in water} == {"owner"}
    assert [r for r in out if r["item"] == "Insurance"][0]["amount"] == 1200.00
    rent = [r for r in out if "Acme" in r["item"]]
    assert len(rent) == 1 and rent[0]["source"] == "detected"
    assert rent[0]["due"] == "2026-12-01"
    assert rent[0]["amount"] == 2000.00 and rent[0]["state"] == "estimated"
    # card payments / transfers are never detected as bills
    assert not [r for r in out if "Payment" in r["item"] or "Transfer" in r["item"]]


def test_detected_item_yields_to_matching_owner_item(rows, tmp_path):
    csv_path = tmp_path / "o.csv"
    csv_path.write_text(
        "item,account,frequency,due_day,due_date,amount,note\n"
        "Acme Properties,,monthly,1,,2000,\n",
        encoding="utf-8",
    )
    out = ac.obligations(
        classified(rows), date(2026, 11, 20), 30, ac.DEFAULT_RULES, str(csv_path)
    )
    assert [r["source"] for r in out if "Acme" in r["item"]] == ["owner"]


def test_two_occurrences_are_not_recurring(rows):
    kept = [
        r
        for r in rows
        if not (r["description"].startswith("ACME") and r["posted_date"] < "2026-10")
    ]
    out = ac.obligations(classified(kept), date(2026, 12, 5), 60, ac.DEFAULT_RULES, "")
    assert not [r for r in out if "Acme" in r["item"]]


def test_mask_label_masks_long_digit_runs():
    assert ac.mask_label("Checking 123456789012") == "Checking ****9012"
    assert ac.mask_label("Card (****3333)") == "Card (****3333)"


def test_templates_match_defaults_and_load():
    loaded = ac.load_rules(str(TEMPLATES / "cashflow_rules.yaml"))
    assert loaded["payee_rules"] == ac.DEFAULT_RULES["payee_rules"]
    assert loaded["pairing"] == ac.DEFAULT_RULES["pairing"]
    assert loaded["recurring"] == ac.DEFAULT_RULES["recurring"]
    items = ac.owner_obligations(
        str(TEMPLATES / "obligations.csv"), date(2026, 12, 1), date(2027, 2, 1)
    )
    assert any(r["amount"] is None and r["state"] == "unknown" for r in items)


def test_bad_rules_file_is_rejected(tmp_path):
    bad = tmp_path / "r.yaml"
    bad.write_text(
        "payee_rules:\n  - {category: bogus, contains: [X]}\n", encoding="utf-8"
    )
    with pytest.raises(ValueError):
        ac.load_rules(str(bad))
    with pytest.raises(ValueError):
        ac.load_rules(str(tmp_path / "missing.yaml"))


@pytest.fixture()
def client(monkeypatch, rows):
    monkeypatch.delenv(access.TOKEN_ENV, raising=False)
    monkeypatch.delenv(access.TOKEN_FILE_ENV, raising=False)
    monkeypatch.delenv(ac.RULES_ENV, raising=False)
    monkeypatch.delenv(ac.OBLIGATIONS_ENV, raising=False)
    monkeypatch.setattr(ac, "load_transactions", lambda owner, since: rows)
    app = FastAPI()
    app.include_router(ac.router)
    return TestClient(app)


ROUTES = ("/advisor/cashflow/monthly", "/advisor/obligations")


@pytest.mark.parametrize("route", ROUTES)
def test_blocked_without_server_token(client, route):
    assert client.get(route).status_code == 403


@pytest.mark.parametrize("route", ROUTES)
def test_missing_and_wrong_token_are_403(client, monkeypatch, route):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    assert client.get(route).status_code == 403
    assert (
        client.get(route, headers={"Authorization": "Bearer nope"}).status_code == 403
    )


def test_routes_serve_with_token(client, monkeypatch):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    res = client.get(
        "/advisor/cashflow/monthly", params={"snapshot_date": AS_OF}, headers=auth
    )
    assert res.status_code == 200
    assert [r["month"] for r in res.json()] == ["2026-09", "2026-10", "2026-11"]
    res = client.get(
        "/advisor/obligations",
        params={"snapshot_date": AS_OF, "days": 60},
        headers=auth,
    )
    assert res.status_code == 200
    assert any(r["source"] == "detected" for r in res.json())


def test_db_failure_is_503_and_logs_no_values(client, monkeypatch, caplog):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)

    def boom(owner, since):
        raise RuntimeError("secret-host-name 5000.00")

    monkeypatch.setattr(ac, "load_transactions", boom)
    with caplog.at_level(logging.INFO, logger="openbb_portfolio"):
        res = client.get(
            "/advisor/cashflow/monthly", headers={"Authorization": f"Bearer {TOKEN}"}
        )
    assert res.status_code == 503
    assert "secret-host-name" not in caplog.text and "5000" not in caplog.text


def test_successful_request_logs_counts_only(client, monkeypatch, caplog):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    with caplog.at_level(logging.INFO, logger="openbb_portfolio"):
        client.get(
            "/advisor/cashflow/monthly",
            params={"snapshot_date": AS_OF},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert "ACME" not in caplog.text and "5000" not in caplog.text


# --------------------------------------------------------------------------- #
#  Review findings (masking, schema validation, pairing, suppression)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("Acct 1234-5678", "Acct ****5678"),
        ("Acct 1234 5678 9012", "Acct ****9012"),
        ("Acct 1234.5678", "Acct ****5678"),
        ("Checking 123456789012", "Checking ****9012"),
        ("Card (****3333)", "Card (****3333)"),
        ("Unit 4321", "Unit 4321"),
        ("", ""),
        ("Acct 1234-5678-9012", "Acct ****9012"),
        ("12-34-56-78", "****5678"),
        ("1.234.567", "****4567"),
        ("4111 1111 1111 1111", "****1111"),
        # Digits are counted over the WHOLE label, not per separated run.
        ("Acct 12/34/56/78", "Acct ****5678"),
        ("Acct 1234 / 5678", "Acct ****5678"),
        ("Pay 12 ref 345 id 678", "Pay ****5678"),
    ],
)
def test_mask_label_counts_digits_after_separators(raw, masked):
    assert ac.mask_label(raw) == masked


@pytest.mark.parametrize(
    "raw",
    [
        "Acct 1234-5678-9012",
        "12-34-56-78",
        "1.234.567",
        "4111 1111 1111 1111",
        "Acct 12/34/56/78",
        "Acct 1234 / 5678",
        "Pay 12 ref 345 id 678",
    ],
)
def test_mask_label_never_shows_more_than_last_four_digits(raw):
    out = ac.mask_label(raw)
    digits = "".join(ch for ch in out if ch.isdigit())
    assert digits == "".join(ch for ch in raw if ch.isdigit())[-4:]


def test_owner_csv_note_account_and_item_are_masked(tmp_path):
    path = tmp_path / "o.csv"
    path.write_text(
        "item,account,frequency,due_day,due_date,amount,note\n"
        "Loan 9876-5432-1098,Acct 1234-5678,monthly,5,,100,pay from 1111 2222 3333\n",
        encoding="utf-8",
    )
    out = ac.owner_obligations(str(path), date(2026, 12, 1), date(2026, 12, 31))
    blob = str(out)
    for leaked in ("9876", "5432", "1234", "1111", "2222"):
        assert leaked not in blob
    assert "****1098" in blob and "****5678" in blob and "****3333" in blob


def write_rules(tmp_path, text):
    path = tmp_path / "rules.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


BAD_RULES = {
    "pairing_scalar": "pairing: 3\n",
    "pairing_missing_window": "pairing: {}\n",
    "window_text": "pairing: {window_days: abc}\n",
    "window_bool": "pairing: {window_days: true}\n",
    "window_negative": "pairing: {window_days: -1}\n",
    "lookback_text": "refund_lookback_days: soon\n",
    "recurring_scalar": "recurring: 5\n",
    "recurring_partial": "recurring: {min_occurrences: 3}\n",
    "recurring_cadence": (
        "recurring: {min_occurrences: 3, amount_tolerance_pct: 15,"
        " cadence_days: [40, 20], lookback_months: 7}\n"
    ),
    "recurring_text": (
        "recurring: {min_occurrences: x, amount_tolerance_pct: 15,"
        " cadence_days: [26, 35], lookback_months: 7}\n"
    ),
    "empty_pattern": "payee_rules:\n  - {category: transfer, contains: ['']}\n",
    "blank_pattern": "payee_rules:\n  - {category: transfer, contains: ['  ']}\n",
    "non_string_pattern": "payee_rules:\n  - {category: transfer, contains: [5]}\n",
    "rules_not_list": "payee_rules: nope\n",
    "unknown_key": "surprise: 1\n",
    "linked_not_pairs": "linked_accounts: [[a, b, c]]\n",
    "linked_scalar": "linked_accounts: x\n",
    "alias": "a: &x [1]\nb: *x\n",
    "deep": "x: " + "[" * 40 + "]" * 40 + "\n",
    "empty_file": "",
}


@pytest.mark.parametrize("name", sorted(BAD_RULES))
def test_partial_or_malformed_rules_are_rejected(tmp_path, name):
    with pytest.raises(ValueError):
        ac.load_rules(write_rules(tmp_path, BAD_RULES[name]))


def test_oversized_rules_file_is_rejected(tmp_path):
    big = "# " + "x" * (ac.MAX_FILE_BYTES + 10) + "\nversion: 1\n"
    with pytest.raises(ValueError, match="too large"):
        ac.load_rules(write_rules(tmp_path, big))


def test_valid_linked_accounts_load(tmp_path):
    rules = ac.load_rules(
        write_rules(tmp_path, f"linked_accounts:\n  - ['{CHK}', '{CARD}']\n")
    )
    assert rules["linked_accounts"] == [[CHK, CARD]]


@pytest.mark.parametrize(
    "name", ["pairing_scalar", "recurring_partial", "empty_pattern"]
)
def test_invalid_rules_file_is_503_not_500(client, monkeypatch, tmp_path, name):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    monkeypatch.setenv(ac.RULES_ENV, write_rules(tmp_path, BAD_RULES[name]))
    auth = {"Authorization": f"Bearer {TOKEN}"}
    for route in ROUTES:
        res = client.get(route, params={"snapshot_date": AS_OF}, headers=auth)
        assert res.status_code == 503
        assert "cash-flow rule" in res.json()["detail"]


BAD_CSV = {
    "amount_text": "X,,monthly,5,,abc,\n",
    "amount_nan": "X,,monthly,5,,NaN,\n",
    "due_day_text": "X,,monthly,xx,,10,\n",
    "due_date_bad": "X,,annual,,2027-99-99,10,\n",
    "frequency_bad": "X,,weekly,5,,10,\n",
    "no_schedule": "X,,annual,,,10,\n",
}


@pytest.mark.parametrize("name", sorted(BAD_CSV))
def test_invalid_obligations_csv_is_503_not_500(client, monkeypatch, tmp_path, name):
    path = tmp_path / "o.csv"
    path.write_text(
        "item,account,frequency,due_day,due_date,amount,note\n" + BAD_CSV[name],
        encoding="utf-8",
    )
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    monkeypatch.setenv(ac.OBLIGATIONS_ENV, str(path))
    res = client.get(
        "/advisor/obligations",
        params={"snapshot_date": AS_OF},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert res.status_code == 503
    assert "obligations file" in res.json()["detail"]
    assert "abc" not in res.text


def test_unrelated_equal_amounts_are_not_paired():
    rows = [
        row(CHK, "checking", "2026-11-03", "", -50.00, "CORNER STORE"),
        row(SAVG, "savings", "2026-11-04", "", 50.00, "FRIEND PAYBACK"),
    ]
    assert {t.category for t in classified(rows)} == {ac.SPENDING, ac.INCOME}


def test_linked_accounts_pair_only_the_declared_accounts():
    rows = [
        row(CHK, "checking", "2026-11-03", "", -1000.00, "MYSTERY DEBIT"),
        row(CARD, "credit_card", "2026-11-05", "", 1000.00, "MYSTERY CREDIT"),
    ]
    linked = {**ac.DEFAULT_RULES, "linked_accounts": [[CARD, CHK]]}
    txns = classified(rows, linked)
    assert {t.category for t in txns} == {ac.CARD_PAYMENT}
    other = {**ac.DEFAULT_RULES, "linked_accounts": [[CHK, SAVG]]}
    assert {t.category for t in classified(rows, other)} == {ac.SPENDING, ac.REFUND}


def test_pattern_on_one_leg_still_pairs():
    rows = [
        row(CHK, "checking", "2026-11-25", "", -500.00, "ONLINE BANKING TRANSFER TO X"),
        row(SAVG, "savings", "2026-11-26", "", 500.00, "DEPOSIT"),
    ]
    assert {t.category for t in classified(rows)} == {ac.TRANSFER}


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("Rent", "Parent Care", False),
        ("Parent Care", "Rent", False),
        ("Acme Properties", "Acme Properties Rent", True),
        ("rent", "RENT", True),
        ("Car", "Carpet Co", False),
        ("", "Rent", False),
    ],
)
def test_same_item_matches_whole_tokens(a, b, same):
    assert ac._same_item(a, b) is same
