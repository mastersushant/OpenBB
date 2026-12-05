"""Deterministic importers for the document import wizard (#1488).

* Fidelity positions / lots (CSV or XLSX "Portfolio Positions" exports): reuse
  the value parsers and the account-masking rule of
  :mod:`portfolio_utils.parse_fidelity_positions` and stage rows for its
  tables (``Portfolio_Positions``, ``Account_Owner``, ``portfolio_basket``).
  Old (``Account Number`` / ``Account Name``) and current
  (``Account Name / Number``, ``Total Cost Basis`` ...) headers are accepted.
* Bank of America checking/savings (``Date,Description,Amount,Running Bal.``
  after a summary block) and credit card (``Posted Date,Reference Number,
  Payee,Address,Amount``) transaction exports, staged for the new
  ``bank_transactions`` table (see ``migrate_bank_transactions``).

Importers only see the validated rows (never the raw bytes) and are pure:
same input, same output. Account numbers are masked to the last four digits
before anything is staged, and the displayed source row is masked the same
way.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from portfolio_utils.parse_fidelity_positions import (
    mask_account_number,
    parse_currency,
    parse_date_str,
    parse_percent,
    parse_quantity,
)

# institution -> document type -> label. "statement_pdf" is evidence only.
DOC_TYPES: dict[str, dict[str, str]] = {
    "fidelity": {
        "positions": "Positions (CSV/XLSX)",
        "lots": "Positions with lots (CSV/XLSX)",
        "activity": "Account history / activity (CSV)",
        "realized_gains": "Realized gain/loss (CSV)",
        "unrealized_lots": "Unrealized gain/loss by lot (CSV)",
        "stock_plan": "Stock plan: RSU vesting / ESPP purchases (CSV)",
        "statement_pdf": "Statement (PDF, evidence only)",
    },
    "bofa": {
        "checking": "Checking transactions (CSV)",
        "savings": "Savings transactions (CSV)",
        "credit_card": "Credit card transactions (CSV)",
        "statement_pdf": "Statement (PDF, evidence only)",
    },
    # Owner configuration (#1493): see owner_config / config_store.
    "owner": {
        "config_yaml": "Household configuration (YAML)",
        "holding_map_csv": "Holding map (CSV)",
        "account_register_csv": "Account register (CSV)",
        "manual_balances_csv": "Manual balances and mortgage (CSV)",
        "asset_class_overrides_csv": "Asset-class overrides (CSV)",
        "asset_class_targets_csv": "Asset-class targets (CSV)",
        "tlh_replacements_csv": "TLH replacements (CSV)",
        "tax_inputs_csv": "Tax inputs: budget, income, payments (CSV)",
        "stress_scenarios_csv": "Stress scenarios (CSV)",
        "goals_csv": "Goals and planned contributions (CSV)",
        "market_assumptions_csv": "Capital-market assumptions (CSV)",
    },
}
INSTITUTION_LABELS = {
    "fidelity": "Fidelity",
    "bofa": "Bank of America",
    "owner": "Owner",
}

POSITIONS_TABLE = "Portfolio_Positions"
BANK_TABLE = "bank_transactions"
# Fidelity history tables (#1495); DDL in migrate_fidelity_history.
ACTIVITY_TABLE = "account_activity"
REALIZED_TABLE = "realized_lots"
OPEN_LOTS_TABLE = "open_lots"
GRANTS_TABLE = "equity_grants"
VESTS_TABLE = "equity_vests"
HISTORY_TABLES = (
    ACTIVITY_TABLE,
    REALIZED_TABLE,
    OPEN_LOTS_TABLE,
    GRANTS_TABLE,
    VESTS_TABLE,
)
CONFIG_VERSION_TABLE = "owner_config_version"
CONFIG_ITEM_TABLE = "owner_config_item"
FACT_TABLES = (POSITIONS_TABLE, BANK_TABLE, *HISTORY_TABLES, CONFIG_ITEM_TABLE)

# Flag kinds shown in the preview.
DUPLICATE, CORRECTION, UNMAPPED, NOTE = "duplicate", "correction", "unmapped", "note"

_NUMERIC = re.compile(r"^\s*[+-]?\s*\(?\s*\$?\s*[\d,]*\.?\d+\s*%?\s*\)?\s*$")
_EMPTY_VALUES = ("", "--", "n/a")
_DOWNLOADED = re.compile(
    r"date downloaded\s+([A-Za-z]{3}-\d{1,2}-\d{4}|\d{1,2}/\d{1,2}/\d{4})", re.I
)
_CASH_SUFFIX = re.compile(r"\*+$")


@dataclass
class StagedRecord:
    """One record staged for review, next to the source row it came from."""

    line: int  # 1-based line/row number in the source
    source: list[str]  # source cells (account numbers masked)
    table: str
    values: dict[str, Any]
    flags: list[tuple[str, str]] = field(default_factory=list)  # (kind, text)


@dataclass
class Extraction:
    """Result of one importer run. ``problem`` set means quarantine."""

    importer: str
    records: list[StagedRecord] = field(default_factory=list)
    problem: str = ""
    skipped_rows: int = 0
    notes: list[str] = field(default_factory=list)
    accounts: dict[str, dict[str, str]] = field(default_factory=dict)
    # Statement/export totals for the reconciliation widget (#1492). Money as
    # decimal strings; empty when the file carries nothing to reconcile to.
    reconciliation: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Context:
    """Owner choices from the wizard's first step."""

    institution: str
    doc_type: str
    owner: str = ""
    account_label: str = ""
    as_of: date | None = None


def importer_name(institution: str, doc_type: str) -> str:
    """Stable importer id used in receipts and idempotency keys."""
    return f"{institution}.{doc_type}"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _is_blank(row: list[str]) -> bool:
    return not any(c.strip() for c in row)


def _bad_number(raw: str) -> bool:
    """Non-empty text that is not a number (parse_* would silently give 0)."""
    value = (raw or "").strip()
    return _norm(value) not in _EMPTY_VALUES and not _NUMERIC.match(value)


def account_key(name: str, number: str) -> tuple[str, str]:
    """Match key for an account: (normalized name, masked number)."""
    if not number:
        return _norm(name), ""
    masked = number if number.startswith("****") else mask_account_number(number)
    return _norm(name), masked


def split_account_label(account_name: str) -> tuple[str, str]:
    """Split ``"Name (NUMBER)"`` into name and number (number may be masked)."""
    match = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", account_name or "")
    if not match:
        return account_name or "", ""
    return match.group(1), match.group(2)


# ---------------------------------------------------------------------------
# Fidelity
# ---------------------------------------------------------------------------

_FIDELITY_ALIASES: dict[str, tuple[str, ...]] = {
    "account_number": ("account number",),
    "account_name": ("account name",),
    "account_merged": ("account name / number",),
    "symbol": ("symbol",),
    "description": ("description",),
    "quantity": ("quantity",),
    "current_value": ("current value",),
    "total_gain_loss": ("total gain/loss dollar", "total gain/loss ($)"),
    "pct_gain_loss": ("total gain/loss percent", "total gain/loss (%)"),
    "cost_basis_total": ("cost basis total", "total cost basis", "cost basis"),
    "avg_cost_basis": ("average cost basis", "cost basis per share"),
    "acquired": ("acquired", "date acquired"),
    "term": ("term",),
}
_SKIP_SYMBOLS = ("pending activity", "pending activity**")


def _header_map(
    header: list[str], aliases: dict[str, tuple[str, ...]]
) -> dict[str, int]:
    found: dict[str, int] = {}
    normalized = [_norm(h) for h in header]
    for key, names in aliases.items():
        for idx, cell in enumerate(normalized):
            if cell in names:
                found[key] = idx
                break
    return found


def _find_header(rows: list[list[str]], needed: tuple[str, ...]) -> int:
    for idx, row in enumerate(rows[:50]):
        cells = {_norm(c) for c in row}
        if all(n in cells for n in needed):
            return idx
    return -1


def _snapshot_from_footer(rows: list[list[str]]) -> date | None:
    for row in rows:
        for cell in row:
            match = _DOWNLOADED.search(cell or "")
            if match:
                return parse_date_str(match.group(1))
    return None


def extract_fidelity(rows: list[list[str]], ctx: Context) -> Extraction:
    """Stage Fidelity positions (and lots when an ``Acquired`` column exists)."""
    out = Extraction(importer=importer_name(ctx.institution, ctx.doc_type))
    hdr = _find_header(rows, ("symbol", "quantity"))
    if hdr < 0:
        out.problem = "not a Fidelity positions layout (no Symbol/Quantity header)"
        return out
    cols = _header_map(rows[hdr], _FIDELITY_ALIASES)
    has_account = "account_merged" in cols or "account_number" in cols
    if not has_account or "current_value" not in cols:
        out.problem = "Fidelity layout is missing account or current value columns"
        return out
    if ctx.doc_type == "lots" and "acquired" not in cols:
        out.problem = "lots were chosen but the file has no Acquired column"
        return out
    snapshot = _snapshot_from_footer(rows) or ctx.as_of
    if snapshot is None:
        out.problem = "no as-of date in the file and none chosen in the wizard"
        return out
    if _snapshot_from_footer(rows) is None:
        out.notes.append("as-of date taken from the wizard (none in the file)")
    snapshot_value = datetime.combine(snapshot, datetime.min.time()).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    acct_col = cols.get("account_number", cols.get("account_merged"))

    def cell(row: list[str], key: str) -> str:
        idx = cols.get(key)
        return row[idx].strip() if idx is not None and idx < len(row) else ""

    seen: dict[tuple, int] = {}
    for offset, row in enumerate(rows[hdr + 1 :], start=hdr + 2):
        if _is_blank(row):
            break  # Fidelity puts disclaimers after a blank line
        symbol = _CASH_SUFFIX.sub("", cell(row, "symbol"))
        if not symbol or _norm(cell(row, "symbol")) in _SKIP_SYMBOLS:
            out.skipped_rows += 1
            continue
        if "account_merged" in cols and "account_number" not in cols:
            name, _, number = cell(row, "account_merged").rpartition(" - ")
            name = name or cell(row, "account_merged")
        else:
            name, number = cell(row, "account_name"), cell(row, "account_number")
        masked = mask_account_number(number) if number else ""
        source = list(row)
        if acct_col is not None and acct_col < len(source):
            source[acct_col] = (
                f"{name} - {masked}" if "account_number" not in cols else masked
            )
        acquired = parse_date_str(cell(row, "acquired")) if "acquired" in cols else None
        values: dict[str, Any] = {
            "snapshot_date": snapshot_value,
            "account_name": f"{name} ({masked})" if masked else name,
            "basket_name": "",
            "symbol": symbol[:20],
            "description": cell(row, "description")[:200],
            "acquired": acquired.isoformat() if acquired else None,
            "term": cell(row, "term")[:10],
            "total_gain_loss": parse_currency(cell(row, "total_gain_loss")),
            "pct_gain_loss": parse_percent(cell(row, "pct_gain_loss")),
            "current_value": parse_currency(cell(row, "current_value")),
            "quantity": parse_quantity(cell(row, "quantity")),
            "avg_cost_basis": parse_currency(cell(row, "avg_cost_basis")),
            "cost_basis_total": parse_currency(cell(row, "cost_basis_total")),
            "transfer_avail_date": None,
            "share_source": "",
            "grant_date": None,
        }
        rec = StagedRecord(offset, source, POSITIONS_TABLE, values)
        for key in ("quantity", "current_value", "cost_basis_total", "avg_cost_basis"):
            if _bad_number(cell(row, key)):
                rec.flags.append((CORRECTION, f"{key} is not a number; read as 0"))
        if _norm(cell(row, "cost_basis_total")) in _EMPTY_VALUES[1:]:
            rec.flags.append((CORRECTION, "cost basis not provided by the broker"))
        qty, avg, total = (
            values["quantity"],
            values["avg_cost_basis"],
            values["cost_basis_total"],
        )
        if qty < 0:
            rec.flags.append((CORRECTION, "negative quantity"))
        if qty and avg and total and abs(qty * avg - total) > max(0.01 * abs(total), 1):
            rec.flags.append(
                (CORRECTION, "quantity x average cost != cost basis total")
            )
        key = position_key(values)
        if key in seen:
            rec.flags.append((DUPLICATE, f"same position as source line {seen[key]}"))
        else:
            seen[key] = offset
        out.accounts.setdefault(
            values["account_name"], {"name": name, "masked": masked}
        )
        out.records.append(rec)
    if not out.records:
        out.problem = "no position rows found"
    else:
        # The file has no statement total, so the export total is the sum of
        # its own rows; reconciliation compares it with the published facts.
        out.reconciliation = {
            "kind": "positions",
            "snapshot_date": snapshot_value[:10],
            "accounts": sorted(out.accounts),
            "export_total": str(
                sum(
                    (Decimal(str(r.values["current_value"])) for r in out.records),
                    Decimal("0"),
                )
            ),
        }
    return out


def position_key(values: dict[str, Any]) -> tuple:
    """Natural key of a staged/published position row."""
    return (
        str(values["snapshot_date"])[:19],
        values["account_name"],
        values["symbol"],
        str(values.get("acquired") or "")[:10],
        round(float(values["quantity"]), 4),
    )


# ---------------------------------------------------------------------------
# Bank of America
# ---------------------------------------------------------------------------

_BOFA_DEPOSIT = ("date", "description", "amount")
_BOFA_CARD = ("posted date", "payee", "amount")


def _money(raw: str) -> Decimal | None:
    value = (raw or "").strip().replace("$", "").replace(",", "")
    negative = value.startswith("(") and value.endswith(")")
    value = value.strip("()")
    if not value:
        return None
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    return -amount if negative else amount


def bank_account_name(ctx: Context) -> str:
    """Account name for a bank import: institution, type and masked label."""
    label = (ctx.account_label or "").strip()
    kind = (
        DOC_TYPES[ctx.institution][ctx.doc_type]
        .split(" (")[0]
        .replace(" transactions", "")
    )
    digits = re.sub(r"\D", "", label)
    if digits:
        text = re.sub(r"[\d\s-]{4,}", "", label).strip(" -") or kind
        return f"{text} ({mask_account_number(digits)})"[:100]
    return f"{INSTITUTION_LABELS[ctx.institution]} {kind} - {label}"[:100]


def fingerprint(values: dict[str, Any], occurrence: int) -> str:
    """Stable id of one transaction (same row in overlapping exports -> same id)."""
    parts = [
        values["institution"],
        values["account_name"],
        values["posted_date"],
        str(values["amount"]),
        _norm(values["description"] or values["payee"]),
        values["reference_number"],
        str(occurrence),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def extract_bofa(rows: list[list[str]], ctx: Context) -> Extraction:
    """Stage Bank of America deposit-account or credit-card transactions."""
    out = Extraction(importer=importer_name(ctx.institution, ctx.doc_type))
    card = ctx.doc_type == "credit_card"
    hdr = _find_header(rows, _BOFA_CARD if card else _BOFA_DEPOSIT)
    if hdr < 0:
        other = _find_header(rows, _BOFA_DEPOSIT if card else _BOFA_CARD)
        out.problem = (
            "layout does not match the chosen document type"
            if other >= 0
            else "not a Bank of America transactions layout"
        )
        return out
    if not ctx.account_label.strip():
        out.problem = "an account label is required for bank imports"
        return out
    header = [_norm(h) for h in rows[hdr]]
    col = {name: header.index(name) for name in header if name}
    account_name = bank_account_name(ctx)
    occurrences: dict[tuple, int] = {}
    total = Decimal("0")
    for offset, row in enumerate(rows[hdr + 1 :], start=hdr + 2):
        if _is_blank(row):
            continue

        def cell(name: str, row: list[str] = row) -> str:
            idx = col.get(name)
            return row[idx].strip() if idx is not None and idx < len(row) else ""

        raw_amount = cell("amount")
        description = cell("description") if not card else ""
        if not card and not raw_amount and "beginning balance" in _norm(description):
            out.skipped_rows += 1
            continue
        posted = parse_date_str(cell("posted date" if card else "date"))
        amount = _money(raw_amount)
        rec_values: dict[str, Any] = {
            "institution": ctx.institution,
            "account_type": ctx.doc_type,
            "account_name": account_name,
            "posted_date": posted.isoformat() if posted else "",
            "description": description[:255],
            "payee": cell("payee")[:255] if card else "",
            "amount": str(amount) if amount is not None else "0",
            "running_balance": (
                str(_money(cell("running bal.")))
                if not card and _money(cell("running bal.")) is not None
                else None
            ),
            "reference_number": cell("reference number")[:64] if card else "",
            "currency": "USD",
        }
        rec = StagedRecord(offset, list(row), BANK_TABLE, rec_values)
        if posted is None:
            rec.flags.append((CORRECTION, "unreadable date; row will not publish"))
        if amount is None:
            rec.flags.append((CORRECTION, "unreadable amount; row will not publish"))
        else:
            total += amount
        key = (
            rec_values["posted_date"],
            rec_values["amount"],
            _norm(description or rec_values["payee"]),
            rec_values["reference_number"],
        )
        occurrences[key] = occurrences.get(key, 0) + 1
        if occurrences[key] > 1:
            rec.flags.append((NOTE, "same date, amount and text as an earlier row"))
        rec_values["txn_fingerprint"] = fingerprint(rec_values, occurrences[key])
        out.records.append(rec)
    out.accounts[account_name] = {"name": account_name, "masked": ""}
    if not out.records:
        out.problem = "no transaction rows found"
    elif not card:
        _check_summary(rows[:hdr], total, out)
    return out


_AS_OF = re.compile(r"as of\s+(\d{1,2}/\d{1,2}/\d{4})")


def _check_summary(summary: list[list[str]], total: Decimal, out: Extraction) -> None:
    """Compare the statement summary (begin + credits/debits = end) to the rows."""
    begin = end = None
    start_day = end_day = ""
    for row in summary:
        label = _norm(row[0]) if row else ""
        amount = _money(row[-1]) if row else None
        found = _AS_OF.search(label)
        day = parse_date_str(found.group(1)) if found else None
        if label.startswith("beginning balance"):
            begin = amount
            start_day = day.isoformat() if day else ""
        elif label.startswith("ending balance"):
            end = amount
            end_day = day.isoformat() if day else ""
    if begin is None or end is None:
        return
    out.reconciliation = {
        "kind": "bank",
        "accounts": sorted(out.accounts),
        "statement_net": str(end - begin),
        "rows_net": str(total),
    }
    if start_day and end_day and start_day <= end_day:
        out.reconciliation["period_start"] = start_day
        out.reconciliation["period_end"] = end_day
    if begin + total != end:
        out.notes.append("rows do not reconcile with the statement summary")
        for rec in out.records:
            rec.flags.append((CORRECTION, "file does not reconcile with its summary"))


def extract(rows: list[list[str]], ctx: Context) -> Extraction:
    """Dispatch to the importer for ``ctx``."""
    if ctx.institution == "fidelity":
        return extract_fidelity(rows, ctx)
    if ctx.institution == "bofa":
        return extract_bofa(rows, ctx)
    return Extraction(importer="unknown", problem="unsupported institution")
