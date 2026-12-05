"""Fidelity history importers for the import wizard (#1495, AC-04 of #1487).

Four document types, each a CSV download from Fidelity:

* ``activity``: Accounts History ("Activity & Orders" > History > Download).
  Buys, sells, dividends, interest, reinvestments, transfers, contributions.
  Staged for ``account_activity``.
* ``realized_gains``: Tax information > Realized Gain/Loss > Download. One row
  per closed lot. Staged for ``realized_lots``.
* ``unrealized_lots``: Positions > a holding's lot view (Unrealized Gain/Loss)
  > Download. One row per open lot. Staged for ``open_lots``.
* ``stock_plan``: NetBenefits / Stock Plan Services. An RSU (or PSU/option)
  vesting-schedule section and/or an ESPP purchase-history section. Staged
  for ``equity_grants`` and ``equity_vests``.

The expected columns are documented in
``docs_orig/specs/fidelity_history_imports.md``. They come from Fidelity's
typical exports and have NOT yet been checked against a real file: the owner
should compare a real header row with that document (headers only).

Every parser:

* finds its header row by column NAMES (aliases, case and whitespace
  insensitive, BOM and ``($)`` suffixes tolerated), so column ORDER may change;
* stops at the first blank line after the data (Fidelity's disclaimer and
  "Date downloaded" footer follow it);
* masks account numbers (and stock-plan grant ids) to the last four digits in
  both the staged values and the displayed source row;
* keeps unknown values as ``None`` (never a made-up 0) and flags unreadable
  required values so the row does not publish;
* gives each row a sha256 ``fingerprint`` over its natural key plus its
  occurrence number in the file, so overlapping exports dedupe and a retry
  never double-inserts (``UNIQUE (fingerprint)`` in every table).

Importers are pure: same rows and context, same output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from portfolio_utils.load_espp_plan import (
    parse_offering_period,
    parse_row as parse_espp_row,
)
from portfolio_utils.parse_fidelity_positions import (
    mask_account_number,
    parse_date_str,
)

from .importers import (
    ACTIVITY_TABLE,
    CORRECTION,
    GRANTS_TABLE,
    NOTE,
    OPEN_LOTS_TABLE,
    REALIZED_TABLE,
    VESTS_TABLE,
    Context,
    Extraction,
    StagedRecord,
    extract as extract_base,
    importer_name,
)
from .masking import digit_count, mask_label
from .validate import validate

WILL_NOT_PUBLISH = "row will not publish"
_EMPTY = ("", "--", "n/a", "na", "-")
_DOWNLOADED = re.compile(
    r"date downloaded\s+([A-Za-z]{3}-\d{1,2}-\d{4}|\d{1,2}/\d{1,2}/\d{4})", re.I
)
_UNIT_SUFFIX = re.compile(r"\s*\((\$|%|usd)\)\s*$")


def _norm(text: str) -> str:
    text = (text or "").replace("\ufeff", "").strip().lower()
    text = _UNIT_SUFFIX.sub("", text)
    return re.sub(r"\s+", " ", text)


def _is_blank(row: list[str]) -> bool:
    return not any((c or "").strip() for c in row)


def fingerprint(parts: list[Any], occurrence: int) -> str:
    """sha256 of a row's natural key plus its occurrence number in the file."""
    text = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(f"{text}|{occurrence}".encode()).hexdigest()


def parse_amount(raw: str) -> tuple[Decimal | None, bool]:
    """Return ``(value, bad)``: ``None`` for blank/``--``; ``bad`` if unreadable.

    Accepts ``$1,234.50``, ``-$12.00``, ``+$5.10``, ``(605.38)``,
    ``1,234.50 USD`` and plain numbers.
    """
    text = (raw or "").strip()
    if _norm(text) in _EMPTY:
        return None, False
    opens, closes = text.startswith("("), text.endswith(")")
    if opens != closes:  # unbalanced parentheses: never guess a sign
        return None, True
    body = re.sub(r"(?i)\s*usd$", "", text.strip("()").strip() if opens else text)
    prefix = body[: len(body) - len(body.lstrip(" +-$"))]
    if prefix.count("-") > 1 or (opens and "-" in prefix):
        return None, True
    negative = opens or "-" in prefix
    cleaned = body[len(prefix) :].replace(",", "").strip()
    if "_" in cleaned:
        return None, True
    try:
        value = abs(Decimal(cleaned))
    except InvalidOperation:
        return None, True
    if not value.is_finite():
        return None, True
    return (-value if negative else value), False


def _dec_text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def account_type_of(account_name: str) -> str:
    """Tax bucket of an account from its name; ``unknown`` when unclear."""
    name = _norm(account_name)
    if "hsa" in name or "health savings" in name:
        return "hsa"
    if "roth" in name:
        return "tax_free"
    if re.search(
        r"\bira\b|401|403|457|rollover|\bsep\b|simple|keogh|pension|brokeragelink",
        name,
    ):
        return "tax_deferred"
    if re.search(
        r"individual|joint|\btod\b|brokerage|trust|taxable|cash management|"
        r"stock plan",
        name,
    ):
        return "taxable"
    return "unknown"


ACCOUNT_TYPE_LABELS = {
    "taxable": "Taxable",
    "tax_deferred": "Tax-deferred",
    "tax_free": "Tax-free (Roth)",
    "hsa": "HSA",
    "unknown": "Unknown account type",
}

# ---------------------------------------------------------------------------
# Header handling
# ---------------------------------------------------------------------------

_ACCOUNT_ALIASES: dict[str, tuple[str, ...]] = {
    "account_number": ("account number", "account #", "acct number"),
    "account_name": ("account", "account name", "account type"),
    "account_merged": ("account name / number", "account name/number"),
}


def header_map(header: list[str], aliases: dict[str, tuple[str, ...]]) -> dict:
    """Map canonical keys to column indexes by alias (order-independent)."""
    normalized = [_norm(h) for h in header]
    found: dict[str, int] = {}
    for key, names in aliases.items():
        for idx, cell in enumerate(normalized):
            if cell in names and idx not in found.values():
                found[key] = idx
                break
    return found


def find_header(
    rows: list[list[str]],
    aliases: dict[str, tuple[str, ...]],
    required: tuple[str, ...],
    start: int = 0,
    limit: int = 50,
) -> int:
    """Index of the first row (from ``start``) carrying every required key."""
    for idx in range(start, min(len(rows), start + limit)):
        if all(k in header_map(rows[idx], aliases) for k in required):
            return idx
    return -1


def _snapshot_from_footer(rows: list[list[str]]) -> date | None:
    for row in rows:
        for cell in row:
            match = _DOWNLOADED.search(cell or "")
            if match:
                return parse_date_str(match.group(1))
    return None


class _Row:
    """Cell access for one data row through a header map."""

    def __init__(self, row: list[str], cols: dict[str, int]) -> None:
        self.row = row
        self.cols = cols

    def __call__(self, key: str) -> str:
        idx = self.cols.get(key)
        if idx is None or idx >= len(self.row):
            return ""
        return (self.row[idx] or "").strip()


# A digit run, possibly split by separators ("4111-1111", "1.234.567", "12 34").
_DIGIT_RUN = re.compile(r"\d+(?:[\s.\-/,_]*\d+)*")


def strip_digits(text: str | None) -> str:
    """Return ``text`` with every digit run (and its separators) removed."""
    out = _DIGIT_RUN.sub(" ", text or "")
    return re.sub(r"\s+", " ", out).strip(" -")


def _label_account(ctx: Context, default: str) -> tuple[str, str]:
    """Account name from the wizard's account label: ``(name, masked)``."""
    label = (ctx.account_label or "").strip()
    digits = re.sub(r"\D", "", label)
    if digits:
        # The owner usually types only the last 4 digits; keep at most those.
        masked = "****" + digits[-4:] if len(digits) >= 4 else "****"
        text = strip_digits(label) or default
        return f"{text} ({masked})"[:100], masked
    return (label or default)[:100], ""


def _row_account(
    cell: _Row, cols: dict[str, int], ctx: Context, default: str
) -> tuple[str, str, str]:
    """Return ``(account_name, display_name, masked)`` for a data row."""
    if "account_number" in cols or "account_merged" in cols:
        if "account_number" in cols:
            name, number = cell("account_name"), cell("account_number")
        else:
            merged = cell("account_merged")
            name, sep, number = merged.rpartition(" - ")
            if not sep:  # no separator: the whole cell is the (digit-bearing) name
                name, number = merged, merged if digit_count(merged) else ""
        if digit_count(name) > 4 or number == name:
            name = strip_digits(name)
        masked = mask_account_number(number) if number else ""
        if name or masked:
            account = f"{name} ({masked})" if masked else name
            return account[:100], name, masked
    account, masked = _label_account(ctx, default)
    return account, account, masked


def _mask_source(row: list[str], cols: dict[str, int], keys: tuple[str, ...]) -> list:
    source = list(row)
    for key in keys:
        idx = cols.get(key)
        if idx is not None and idx < len(source) and source[idx].strip():
            if key == "account_merged":
                source[idx] = mask_label(source[idx])
            else:
                source[idx] = mask_account_number(source[idx])
    return source


def _needs_label(cols: dict[str, int], ctx: Context) -> bool:
    has_account = "account_number" in cols or "account_merged" in cols
    return not has_account and not (ctx.account_label or "").strip()


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _date_cell(rec: StagedRecord, raw: str, label: str, required: bool) -> date | None:
    """Parse a date cell; flag an unreadable one (required ones block publish)."""
    if _norm(raw) in _EMPTY:
        if required:
            rec.flags.append((CORRECTION, f"{label} missing; {WILL_NOT_PUBLISH}"))
        return None
    parsed = parse_date_str(raw)
    if parsed is None:
        if required:
            rec.flags.append((CORRECTION, f"{label} unreadable; {WILL_NOT_PUBLISH}"))
        else:
            rec.flags.append((CORRECTION, f"{label} unreadable; kept as unknown"))
    return parsed


def _amount_cell(
    rec: StagedRecord, raw: str, label: str, required: bool = False
) -> Decimal | None:
    value, bad = parse_amount(raw)
    if bad:
        rec.flags.append(
            (
                CORRECTION,
                f"{label} unreadable; "
                + (WILL_NOT_PUBLISH if required else "kept as unknown"),
            )
        )
    elif value is None and required:
        rec.flags.append((CORRECTION, f"{label} missing; {WILL_NOT_PUBLISH}"))
    return value


def _occurrence(seen: dict[tuple, int], key: tuple) -> int:
    seen[key] = seen.get(key, 0) + 1
    return seen[key]


_TOTAL_CELLS = ("total", "totals", "subtotal", "grand total", "account total")


def _is_total(row: list[str]) -> bool:
    """Return True for a summary row: some cell is exactly "Total" (any order)."""
    return any(_norm(c).rstrip(":") in _TOTAL_CELLS for c in row)


def _data_rows(rows: list[list[str]], hdr: int):
    """Yield ``(line, row)`` after the header until the first blank line."""
    for offset, row in enumerate(rows[hdr + 1 :], start=hdr + 2):
        if _is_blank(row):
            return
        yield offset, row


# ---------------------------------------------------------------------------
# Activity (Accounts History)
# ---------------------------------------------------------------------------

ACTIVITY_ALIASES: dict[str, tuple[str, ...]] = {
    **_ACCOUNT_ALIASES,
    "run_date": ("run date", "date", "trade date", "activity date"),
    "action": ("action", "transaction", "activity"),
    "symbol": ("symbol",),
    "description": ("description", "security description"),
    "security_type": ("type", "security type"),
    "quantity": ("quantity", "shares"),
    "price": ("price",),
    "commission": ("commission",),
    "fees": ("fees", "fee"),
    "accrued_interest": ("accrued interest",),
    "amount": ("amount",),
    "settle_date": ("settlement date", "settle date"),
}
ACTIVITY_REQUIRED = ("run_date", "action", "amount")

# Ordered: the first pattern that matches the Action text wins.
ACTION_RULES: tuple[tuple[str, str], ...] = (
    (r"reinvest", "reinvestment"),
    (r"(long|short)[- ]term cap(ital)? gain|cap(ital)? gain dist", "cap_gain_dist"),
    (r"foreign tax|tax withheld|non-?resident tax|withholding", "tax_withheld"),
    (r"dividend", "dividend"),
    (r"interest", "interest"),
    (r"you bought|\bbought\b|^buy\b|purchase into core", "buy"),
    (r"you sold|\bsold\b|^sell\b|redemption from core", "sell"),
    (r"contribution|contr\b|partic contr|employer match", "contribution"),
    (r"distribution|normal distr|withdrawal", "distribution"),
    (r"fee|commission charge|adr fee|margin interest", "fee"),
    (
        r"transfer|journal|wire|check|eft|electronic funds|direct deposit|"
        r"rollover|deposit|conversion",
        "transfer",
    ),
)
INCOME_ACTIONS = ("dividend", "interest", "cap_gain_dist")


def classify_action(text: str) -> str:
    """Return the normalized action for Fidelity's free-text Action column."""
    norm = _norm(text)
    for pattern, action in ACTION_RULES:
        if re.search(pattern, norm):
            return action
    return "other"


def extract_activity(rows: list[list[str]], ctx: Context) -> Extraction:
    """Stage Fidelity Accounts History rows for ``account_activity``."""
    out = Extraction(importer=importer_name(ctx.institution, ctx.doc_type))
    hdr = find_header(rows, ACTIVITY_ALIASES, ACTIVITY_REQUIRED)
    if hdr < 0:
        out.problem = "not a Fidelity history layout (no Run Date/Action/Amount header)"
        return out
    cols = header_map(rows[hdr], ACTIVITY_ALIASES)
    if _needs_label(cols, ctx):
        out.problem = "single-account history: an account label is required"
        return out
    seen: dict[tuple, int] = {}
    for line, row in _data_rows(rows, hdr):
        cell = _Row(row, cols)
        if _is_total(row):
            out.skipped_rows += 1
            continue
        account, name, masked = _row_account(cell, cols, ctx, "Fidelity account")
        action_text = re.sub(r"\s+", " ", cell("action"))[:255]
        rec = StagedRecord(
            line,
            _mask_source(row, cols, ("account_number", "account_merged")),
            ACTIVITY_TABLE,
            {},
        )
        trade = _date_cell(rec, cell("run_date"), "run date", True)
        settle = _date_cell(rec, cell("settle_date"), "settlement date", False)
        amount = _amount_cell(rec, cell("amount"), "amount")
        quantity = _amount_cell(rec, cell("quantity"), "quantity")
        action = classify_action(action_text)
        if action == "other":
            rec.flags.append((NOTE, "unrecognized action; kept as other"))
        if amount is None and action in INCOME_ACTIONS:
            rec.flags.append(
                (CORRECTION, f"income without an amount; {WILL_NOT_PUBLISH}")
            )
        symbol = cell("symbol").upper()[:20]
        values: dict[str, Any] = {
            "institution": ctx.institution,
            "account_name": account,
            "account_type": account_type_of(name),
            "trade_date": _iso(trade),
            "settle_date": _iso(settle),
            "action": action,
            "action_text": action_text,
            "symbol": symbol,
            "description": cell("description")[:255],
            "quantity": _dec_text(quantity),
            "price": _dec_text(_amount_cell(rec, cell("price"), "price")),
            "commission": _dec_text(
                _amount_cell(rec, cell("commission"), "commission")
            ),
            "fees": _dec_text(_amount_cell(rec, cell("fees"), "fees")),
            "accrued_interest": _dec_text(
                _amount_cell(rec, cell("accrued_interest"), "accrued interest")
            ),
            "amount": _dec_text(amount),
            "currency": "USD",
        }
        key = (
            account,
            values["trade_date"],
            _norm(action_text),
            symbol,
            values["quantity"],
            values["amount"],
        )
        occurrence = _occurrence(seen, key)
        if occurrence > 1:
            rec.flags.append((NOTE, "same date, action and amount as an earlier row"))
        values["fingerprint"] = fingerprint(
            [ctx.institution, ACTIVITY_TABLE, *key], occurrence
        )
        rec.values = values
        out.accounts.setdefault(account, {"name": name, "masked": masked})
        out.records.append(rec)
    if not out.records:
        out.problem = "no history rows found"
    return out


# ---------------------------------------------------------------------------
# Realized gain/loss
# ---------------------------------------------------------------------------

REALIZED_ALIASES: dict[str, tuple[str, ...]] = {
    **_ACCOUNT_ALIASES,
    "symbol": ("symbol(cusip)", "symbol (cusip)", "symbol", "symbol/cusip"),
    "description": ("security description", "description"),
    "quantity": ("quantity", "shares"),
    "date_acquired": ("date acquired", "acquired", "open date"),
    "date_sold": ("date sold", "sold", "closing date", "close date"),
    "proceeds": ("proceeds", "total proceeds"),
    "cost_basis": ("cost basis", "cost", "adjusted cost basis"),
    "gain": (
        "total gain/loss",
        "gain/loss",
        "realized gain/loss",
        "total term gain/loss",
    ),
    "st_gain": ("short term gain/loss", "short-term gain/loss", "st gain/loss"),
    "lt_gain": ("long term gain/loss", "long-term gain/loss", "lt gain/loss"),
    "term": ("term", "holding period", "short/long"),
    "wash": (
        "wash sale loss disallowed",
        "disallowed loss",
        "wash sale disallowed",
        "wash sale",
        "wash sale adjustment",
    ),
}
REALIZED_REQUIRED = ("symbol", "quantity", "date_sold", "proceeds", "cost_basis")
_SYMBOL_CUSIP = re.compile(r"^\s*([^()]*?)\s*\(\s*([0-9A-Z]{9})\s*\)\s*$", re.I)


def split_symbol_cusip(text: str) -> tuple[str, str]:
    """``AAPL(037833100)`` -> ``("AAPL", "037833100")``; plain text kept."""
    match = _SYMBOL_CUSIP.match(text or "")
    if match:
        return match.group(1).upper()[:20], match.group(2).upper()
    return (text or "").strip().upper()[:20], ""


def term_of(acquired: date | None, closed: date | None) -> str:
    """``LT`` when held more than one year, ``ST`` otherwise, ``""`` if unknown."""
    if acquired is None or closed is None:
        return ""
    try:
        anniversary = acquired.replace(year=acquired.year + 1)
    except ValueError:  # 29 Feb
        anniversary = acquired.replace(year=acquired.year + 1, day=28)
    return "LT" if closed > anniversary else "ST"


def _term_text(raw: str) -> str:
    norm = _norm(raw)
    if norm.startswith("short") or norm == "st":
        return "ST"
    if norm.startswith("long") or norm == "lt":
        return "LT"
    return ""


def extract_realized(rows: list[list[str]], ctx: Context) -> Extraction:
    """Stage Fidelity Realized Gain/Loss rows for ``realized_lots``."""
    out = Extraction(importer=importer_name(ctx.institution, ctx.doc_type))
    hdr = find_header(rows, REALIZED_ALIASES, REALIZED_REQUIRED)
    if hdr < 0:
        out.problem = (
            "not a Fidelity realized gain/loss layout "
            "(needs Symbol, Quantity, Date Sold, Proceeds, Cost Basis)"
        )
        return out
    cols = header_map(rows[hdr], REALIZED_ALIASES)
    if _needs_label(cols, ctx):
        out.problem = (
            "realized gain/loss without an account column: an account label is required"
        )
        return out
    seen: dict[tuple, int] = {}
    for line, row in _data_rows(rows, hdr):
        cell = _Row(row, cols)
        if _is_total(row):
            out.skipped_rows += 1
            continue
        account, name, masked = _row_account(cell, cols, ctx, "Fidelity account")
        rec = StagedRecord(
            line,
            _mask_source(row, cols, ("account_number", "account_merged")),
            REALIZED_TABLE,
            {},
        )
        symbol, cusip = split_symbol_cusip(cell("symbol"))
        various = _norm(cell("date_acquired")) == "various"
        acquired = (
            None
            if various
            else _date_cell(rec, cell("date_acquired"), "date acquired", False)
        )
        sold = _date_cell(rec, cell("date_sold"), "date sold", True)
        quantity = _amount_cell(rec, cell("quantity"), "quantity", True)
        proceeds = _amount_cell(rec, cell("proceeds"), "proceeds", True)
        basis = _amount_cell(rec, cell("cost_basis"), "cost basis")
        gain = _amount_cell(rec, cell("gain"), "gain/loss")
        st_gain = _amount_cell(rec, cell("st_gain"), "short-term gain/loss")
        lt_gain = _amount_cell(rec, cell("lt_gain"), "long-term gain/loss")
        term = _term_text(cell("term"))
        if not term and (st_gain is not None or lt_gain is not None):
            if st_gain not in (None, Decimal(0)) and lt_gain in (None, Decimal(0)):
                term = "ST"
            elif lt_gain not in (None, Decimal(0)) and st_gain in (None, Decimal(0)):
                term = "LT"
        if not term:
            term = term_of(acquired, sold)
        if gain is None and (st_gain is not None or lt_gain is not None):
            gain = (st_gain or Decimal(0)) + (lt_gain or Decimal(0))
        if gain is None and proceeds is not None and basis is not None:
            gain = proceeds - basis
            rec.flags.append((NOTE, "gain/loss computed as proceeds - cost basis"))
        if basis is None:
            rec.flags.append((CORRECTION, "cost basis not provided by the broker"))
        if not term:
            rec.flags.append((NOTE, "holding term unknown"))
        wash = (
            _amount_cell(rec, cell("wash"), "wash sale disallowed")
            if "wash" in cols
            else None
        )
        values: dict[str, Any] = {
            "institution": ctx.institution,
            "account_name": account,
            "account_type": account_type_of(name),
            "symbol": symbol,
            "cusip": cusip,
            "description": cell("description")[:200],
            "quantity": _dec_text(quantity),
            "date_acquired": _iso(acquired),
            "date_sold": _iso(sold),
            "proceeds": _dec_text(proceeds),
            "cost_basis": _dec_text(basis),
            "gain": _dec_text(gain),
            "term": term,
            "wash_disallowed": _dec_text(wash),
        }
        key = (
            account,
            symbol,
            cusip,
            values["date_acquired"],
            values["date_sold"],
            values["quantity"],
            values["proceeds"],
            values["cost_basis"],
        )
        occurrence = _occurrence(seen, key)
        if occurrence > 1:
            rec.flags.append((NOTE, "same lot, dates and amounts as an earlier row"))
        values["fingerprint"] = fingerprint(
            [ctx.institution, REALIZED_TABLE, *key], occurrence
        )
        rec.values = values
        out.accounts.setdefault(account, {"name": name, "masked": masked})
        out.records.append(rec)
    if not out.records:
        out.problem = "no realized lots found"
    return out


# ---------------------------------------------------------------------------
# Unrealized gain/loss by lot (open lots)
# ---------------------------------------------------------------------------

LOT_ALIASES: dict[str, tuple[str, ...]] = {
    **_ACCOUNT_ALIASES,
    "symbol": ("symbol", "symbol(cusip)", "symbol (cusip)"),
    "description": ("description", "security description"),
    "date_acquired": ("date acquired", "acquired", "open date"),
    "quantity": ("quantity", "shares"),
    "cost_basis": (
        "cost basis total",
        "total cost basis",
        "cost basis",
        "adjusted cost basis",
    ),
    "cost_per_share": (
        "cost basis per share",
        "cost basis/share",
        "average cost basis",
        "cost per share",
    ),
    "current_value": ("current value", "market value", "value"),
    "unrealized_gain": (
        "total gain/loss dollar",
        "total gain/loss",
        "gain/loss",
        "unrealized gain/loss",
    ),
    "term": ("term", "holding period", "short/long"),
}
LOT_REQUIRED = ("symbol", "date_acquired", "quantity")


def extract_open_lots(rows: list[list[str]], ctx: Context) -> Extraction:
    """Stage Fidelity unrealized gain/loss lots for ``open_lots``."""
    out = Extraction(importer=importer_name(ctx.institution, ctx.doc_type))
    hdr = find_header(rows, LOT_ALIASES, LOT_REQUIRED)
    if hdr < 0:
        out.problem = (
            "not a Fidelity lot layout (needs Symbol, Date Acquired and Quantity)"
        )
        return out
    cols = header_map(rows[hdr], LOT_ALIASES)
    if "cost_basis" not in cols and "cost_per_share" not in cols:
        out.problem = "lot layout has no cost basis column"
        return out
    if _needs_label(cols, ctx):
        out.problem = "lots without an account column: an account label is required"
        return out
    footer = _snapshot_from_footer(rows)
    snapshot = footer or ctx.as_of
    if snapshot is None:
        out.problem = "no as-of date in the file and none chosen in the wizard"
        return out
    if footer is None:
        out.notes.append("as-of date taken from the wizard (none in the file)")
    seen: dict[tuple, int] = {}
    for line, row in _data_rows(rows, hdr):
        cell = _Row(row, cols)
        if _is_total(row) or _norm(cell("symbol")).startswith("pending activity"):
            out.skipped_rows += 1
            continue
        account, name, masked = _row_account(cell, cols, ctx, "Fidelity account")
        rec = StagedRecord(
            line,
            _mask_source(row, cols, ("account_number", "account_merged")),
            OPEN_LOTS_TABLE,
            {},
        )
        symbol, _cusip = split_symbol_cusip(cell("symbol").rstrip("*"))
        acquired = _date_cell(rec, cell("date_acquired"), "date acquired", True)
        quantity = _amount_cell(rec, cell("quantity"), "quantity", True)
        basis = _amount_cell(rec, cell("cost_basis"), "cost basis")
        per_share = _amount_cell(rec, cell("cost_per_share"), "cost per share")
        if basis is None and per_share is not None and quantity is not None:
            basis = (per_share * quantity).quantize(Decimal("0.01"))
            rec.flags.append((NOTE, "cost basis computed as quantity x cost per share"))
        if basis is None:
            rec.flags.append((CORRECTION, "cost basis not provided by the broker"))
        value = _amount_cell(rec, cell("current_value"), "current value")
        gain = _amount_cell(rec, cell("unrealized_gain"), "gain/loss")
        if gain is None and value is not None and basis is not None:
            gain = value - basis
        term = _term_text(cell("term")) or term_of(acquired, snapshot)
        values: dict[str, Any] = {
            "institution": ctx.institution,
            "snapshot_date": snapshot.isoformat(),
            "account_name": account,
            "account_type": account_type_of(name),
            "symbol": symbol,
            "description": cell("description")[:200],
            "date_acquired": _iso(acquired),
            "quantity": _dec_text(quantity),
            "cost_basis": _dec_text(basis),
            "cost_per_share": _dec_text(per_share),
            "current_value": _dec_text(value),
            "unrealized_gain": _dec_text(gain),
            "term": term,
        }
        key = (
            values["snapshot_date"],
            account,
            symbol,
            values["date_acquired"],
            values["quantity"],
            values["cost_basis"],
        )
        occurrence = _occurrence(seen, key)
        if occurrence > 1:
            rec.flags.append((NOTE, "same lot as an earlier row"))
        values["fingerprint"] = fingerprint(
            [ctx.institution, OPEN_LOTS_TABLE, *key], occurrence
        )
        rec.values = values
        out.accounts.setdefault(account, {"name": name, "masked": masked})
        out.records.append(rec)
    if not out.records:
        out.problem = "no open lots found"
    return out


# ---------------------------------------------------------------------------
# Stock plan (RSU vesting schedule and ESPP purchases)
# ---------------------------------------------------------------------------

VEST_ALIASES: dict[str, tuple[str, ...]] = {
    "grant_date": ("grant date", "award date"),
    "grant_id": (
        "grant id",
        "grant number",
        "grant #",
        "award id",
        "award number",
        "grant reference",
    ),
    "plan_type": ("grant type", "award type", "plan type", "plan", "type"),
    "symbol": ("symbol", "ticker", "stock symbol"),
    "granted": (
        "granted quantity",
        "shares granted",
        "quantity granted",
        "total granted",
        "granted",
    ),
    "vest_date": ("vest date", "vesting date", "release date", "vest/release date"),
    "vest_qty": (
        "vest quantity",
        "shares vesting",
        "vesting quantity",
        "quantity vesting",
        "shares vested",
        "vested quantity",
        "quantity",
    ),
    "status": ("status", "vest status"),
    "fmv": ("vest fmv", "fmv at vest", "release price", "fmv", "vest price"),
}
VEST_REQUIRED = ("vest_date", "vest_qty")

ESPP_ALIASES: dict[str, tuple[str, ...]] = {
    "offering_period": ("offering period",),
    "purchase_date": ("purchase date",),
    "purchase_qty": ("purchase quantity", "shares purchased", "quantity purchased"),
    "purchase_price": ("purchase price",),
    "symbol": ("symbol", "ticker", "stock symbol"),
}
ESPP_REQUIRED = ("offering_period", "purchase_date")

_PLAN_TYPES = {
    "rsu": "RSU",
    "restricted stock unit": "RSU",
    "restricted stock units": "RSU",
    "psu": "PSU",
    "performance": "PSU",
    "nqso": "NQSO",
    "non-qualified": "NQSO",
    "nso": "NQSO",
    "iso": "ISO",
    "incentive": "ISO",
    "rsa": "RSA",
    "restricted stock award": "RSA",
}
COMPLETED_STATUSES = (
    "vested",
    "released",
    "purchased",
    "distributed",
    "forfeited",
    "cancelled",
    "canceled",
)


def plan_type_of(raw: str) -> str:
    """Return the plan type (RSU, PSU, NQSO, ISO, RSA); RSU when blank."""
    norm = _norm(raw)
    if not norm:
        return "RSU"
    for key, label in _PLAN_TYPES.items():
        if norm == key or norm.startswith(key):
            return label
    return norm.upper()[:10]


def _mask_grant(grant_id: str) -> str:
    grant_id = (grant_id or "").strip()
    if not grant_id:
        return ""
    if re.search(r"\d", grant_id):
        return mask_account_number(grant_id)
    return grant_id[:12]


def _grant_record(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    line: int,
    source: list[str],
    ctx: Context,
    account: str,
    plan_type: str,
    grant_id: str,
    symbol: str,
    grant_date: date | None,
    granted: Decimal | None,
    offering: tuple[date | None, date | None] = (None, None),
) -> StagedRecord:
    key = [
        ctx.institution,
        GRANTS_TABLE,
        account,
        plan_type,
        grant_id or _iso(grant_date) or "",
        symbol,
    ]
    values = {
        "institution": ctx.institution,
        "account_name": account,
        "plan_type": plan_type,
        "grant_ref": _mask_grant(grant_id),
        "symbol": symbol,
        "grant_date": _iso(grant_date),
        "granted_quantity": _dec_text(granted),
        "offering_start": _iso(offering[0]),
        "offering_end": _iso(offering[1]),
        "fingerprint": fingerprint(key, 1),
    }
    return StagedRecord(line, source, GRANTS_TABLE, values)


def _section_kind(row: list[str]) -> tuple[str, dict[str, int]]:
    espp = header_map(row, ESPP_ALIASES)
    if all(k in espp for k in ESPP_REQUIRED):
        return "espp", espp
    vest = header_map(row, VEST_ALIASES)
    if all(k in vest for k in VEST_REQUIRED) and (
        "grant_date" in vest or "grant_id" in vest
    ):
        return "vest", vest
    return "", {}


def extract_stock_plan(rows: list[list[str]], ctx: Context) -> Extraction:
    """Stage stock-plan grants and vest/purchase events.

    The file may hold an RSU vesting section, an ESPP purchase section, or
    both (each with its own header row; a blank line ends a section).
    """
    out = Extraction(importer=importer_name(ctx.institution, ctx.doc_type))
    if not (ctx.account_label or "").strip():
        out.problem = "stock plan imports need an account label (e.g. Stock Plan 1234)"
        return out
    account, masked = _label_account(ctx, "Fidelity stock plan")
    out.accounts[account] = {"name": account, "masked": masked}
    kind = ""
    cols: dict[str, int] = {}
    header_text: list[str] = []
    grants: set[str] = set()
    seen: dict[tuple, int] = {}
    for line, row in enumerate(rows, start=1):
        if _is_blank(row):
            kind, cols = "", {}
            continue
        new_kind, new_cols = _section_kind(row)
        if new_kind:
            kind, cols, header_text = new_kind, new_cols, list(row)
            continue
        if not kind or _is_total(row):
            if kind:
                out.skipped_rows += 1
            continue
        handler = _stage_vest if kind == "vest" else _stage_espp
        for rec in handler(line, row, cols, header_text, ctx, account):
            fp = rec.values["fingerprint"]
            if rec.table == GRANTS_TABLE:
                if fp in grants:
                    continue
                grants.add(fp)
            else:
                occurrence = _occurrence(seen, (fp,))
                if occurrence > 1:
                    # Another tranche with the same grant, date and quantity.
                    rec.values["fingerprint"] = fingerprint([fp], occurrence)
                    rec.flags.append((NOTE, "same event as an earlier row"))
            out.records.append(rec)
    if not any(r.table == VESTS_TABLE for r in out.records):
        out.problem = (
            "no vesting or ESPP purchase rows found (needs a Vest Date/Quantity "
            "or an Offering Period/Purchase Date header)"
        )
    return out


def _stage_vest(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    line: int,
    row: list[str],
    cols: dict[str, int],
    _header: list[str],
    ctx: Context,
    account: str,
) -> list[StagedRecord]:
    cell = _Row(row, cols)
    source = _mask_source(row, cols, ("grant_id",))
    plan_type = plan_type_of(cell("plan_type"))
    symbol = cell("symbol").upper()[:20]
    grant_id = cell("grant_id")
    rec = StagedRecord(line, source, VESTS_TABLE, {})
    grant_date = _date_cell(rec, cell("grant_date"), "grant date", False)
    granted = _amount_cell(rec, cell("granted"), "granted quantity")
    vest_date = _date_cell(rec, cell("vest_date"), "vest date", True)
    quantity = _amount_cell(rec, cell("vest_qty"), "vest quantity")
    if quantity is None:
        rec.flags.append((NOTE, "vest quantity unknown"))
    if not symbol:
        rec.flags.append((NOTE, "no symbol in the file; value cannot be estimated"))
    grant = _grant_record(
        line, source, ctx, account, plan_type, grant_id, symbol, grant_date, granted
    )
    status = _norm(cell("status"))[:20]
    values = {
        "institution": ctx.institution,
        "account_name": account,
        "grant_fingerprint": grant.values["fingerprint"],
        "plan_type": plan_type,
        "symbol": symbol,
        "event_type": "vest",
        "event_date": _iso(vest_date),
        "quantity": _dec_text(quantity),
        "status": status,
        "fmv": _dec_text(_amount_cell(rec, cell("fmv"), "vest FMV")),
        "purchase_price": None,
        "qualified_disposition_date": None,
    }
    values["fingerprint"] = fingerprint(
        [
            ctx.institution,
            VESTS_TABLE,
            grant.values["fingerprint"],
            "vest",
            values["event_date"],
            values["quantity"],
            status,
        ],
        1,
    )
    rec.values = values
    return [grant, rec]


def _stage_espp(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    line: int,
    row: list[str],
    cols: dict[str, int],
    header: list[str],
    ctx: Context,
    account: str,
) -> list[StagedRecord]:
    """Stage one ESPP purchase row, parsed with ``load_espp_plan.parse_row``."""
    cell = _Row(row, cols)
    source = list(row)
    rec = StagedRecord(line, source, VESTS_TABLE, {})
    purchase = parse_espp_row(dict(zip(header, row + [""] * (len(header) - len(row)))))
    start, end = parse_offering_period(cell("offering_period"))
    if start is None:
        rec.flags.append(
            (CORRECTION, f"offering period unreadable; {WILL_NOT_PUBLISH}")
        )
    symbol = cell("symbol").upper()[:20]
    if not symbol:
        rec.flags.append((NOTE, "no symbol in the file; value cannot be estimated"))
    # parse_row reads blanks as 0.0; keep blanks unknown (None) instead.
    raw_qty = cell("purchase_qty")
    quantity = (
        None if _norm(raw_qty) in _EMPTY else Decimal(str(purchase.purchase_quantity))
    )
    purchased = purchase.purchase_date
    if purchased is None and _norm(cell("purchase_date")) not in _EMPTY:
        rec.flags.append((CORRECTION, f"purchase date unreadable; {WILL_NOT_PUBLISH}"))
    event_date = purchased or end
    if event_date is None and start is not None:
        rec.flags.append(
            (CORRECTION, f"no purchase or offering end date; {WILL_NOT_PUBLISH}")
        )
    grant = _grant_record(
        line,
        source,
        ctx,
        account,
        "ESPP",
        f"offering {_iso(start)}",
        symbol,
        start,
        None,
        (start, end),
    )
    status = "purchased" if purchased and quantity else "scheduled"

    def money(raw: str, value: float) -> str | None:
        return None if _norm(raw) in _EMPTY else str(Decimal(str(value)))

    values = {
        "institution": ctx.institution,
        "account_name": account,
        "grant_fingerprint": grant.values["fingerprint"],
        "plan_type": "ESPP",
        "symbol": symbol,
        "event_type": "espp_purchase",
        "event_date": _iso(event_date),
        "quantity": _dec_text(quantity),
        "status": status,
        "fmv": money(
            _raw(row, header, "fmv at purchase date"), purchase.fmv_purchase_date
        ),
        "purchase_price": money(cell("purchase_price"), purchase.purchase_price),
        "qualified_disposition_date": _iso(purchase.qualified_disposition_date),
    }
    values["fingerprint"] = fingerprint(
        [
            ctx.institution,
            VESTS_TABLE,
            grant.values["fingerprint"],
            "espp_purchase",
            values["event_date"],
            values["quantity"],
            status,
        ],
        1,
    )
    rec.values = values
    return [grant, rec]


def _raw(row: list[str], header: list[str], name: str) -> str:
    for idx, cell in enumerate(header):
        if _norm(cell).startswith(name) and idx < len(row):
            return row[idx]
    return ""


# ---------------------------------------------------------------------------
# Dispatch and preview text
# ---------------------------------------------------------------------------

EXTRACTORS: dict[str, Callable[[list[list[str]], Context], Extraction]] = {
    "activity": extract_activity,
    "realized_gains": extract_realized,
    "unrealized_lots": extract_open_lots,
    "stock_plan": extract_stock_plan,
}


def extract(rows: list[list[str]], ctx: Context) -> Extraction:
    """Dispatch to a history importer, else to the positions/bank importers."""
    if ctx.institution == "fidelity" and ctx.doc_type in EXTRACTORS:
        return EXTRACTORS[ctx.doc_type](rows, ctx)
    return extract_base(rows, ctx)


def _num(value: Any) -> float | None:
    return None if value is None else float(value)


def staged_summary(table: str, values: dict[str, Any]) -> tuple[str, Any]:
    """Preview text and value of a staged history record."""
    if table == ACTIVITY_TABLE:
        text = (
            f'{values["account_name"]} · {values["trade_date"]} · {values["action"]}'
            + (f' · {values["symbol"]}' if values["symbol"] else "")
        )
        return text, _num(values["amount"])
    if table == REALIZED_TABLE:
        text = (
            f'{values["account_name"]} · {values["symbol"]} · sold '
            f'{values["date_sold"]} · {values["term"] or "term ?"}'
        )
        return text, _num(values["gain"])
    if table == OPEN_LOTS_TABLE:
        text = (
            f'{values["account_name"]} · {values["symbol"]} · acquired '
            f'{values["date_acquired"]} · as of {values["snapshot_date"]}'
        )
        return text, _num(values["unrealized_gain"])
    if table == GRANTS_TABLE:
        text = (
            f'{values["account_name"]} · {values["plan_type"]} grant '
            f'{values["grant_ref"] or ""} · {values["symbol"]}'
        )
        return text, _num(values["granted_quantity"])
    text = (
        f'{values["account_name"]} · {values["plan_type"]} {values["event_type"]} · '
        f'{values["event_date"]} · {values["status"] or "status ?"}'
    )
    return text, _num(values["quantity"])


_LAYOUTS: dict[str, list[tuple[dict[str, tuple[str, ...]], tuple[str, ...]]]] = {
    "activity": [(ACTIVITY_ALIASES, ACTIVITY_REQUIRED)],
    "realized_gains": [(REALIZED_ALIASES, REALIZED_REQUIRED)],
    "unrealized_lots": [(LOT_ALIASES, LOT_REQUIRED)],
    "stock_plan": [(VEST_ALIASES, VEST_REQUIRED), (ESPP_ALIASES, ESPP_REQUIRED)],
}


def header_report(rows: list[list[str]], doc_type: str) -> list[dict[str, Any]]:
    """Describe how a file's header row(s) map to the importer (no row values).

    For the owner's check of a real export against the documented columns:
    header names are not personal data, so only they are reported.
    """
    report = []
    for aliases, required in _LAYOUTS[doc_type]:
        scores = [len(header_map(r, aliases)) for r in rows[:60]]
        best = max(range(len(scores)), key=scores.__getitem__) if scores else -1
        if best < 0:
            report.append({"header_line": 0, "missing_required": list(required)})
            continue
        cols = header_map(rows[best], aliases)
        used = set(cols.values())
        report.append(
            {
                "header_line": best + 1,
                "matched": {k: rows[best][i].strip() for k, i in cols.items()},
                "missing_required": [k for k in required if k not in cols],
                "ignored_columns": [
                    c.strip() for i, c in enumerate(rows[best]) if i not in used
                ],
            }
        )
    return report


def main(argv: list[str] | None = None) -> int:
    """CLI: ``--check-headers <file> --doc-type <type>`` prints header mapping only."""
    parser = argparse.ArgumentParser(
        description="Check a Fidelity export's header row against the importer "
        "(prints column names only, never row values)."
    )
    parser.add_argument("--check-headers", required=True, metavar="FILE")
    parser.add_argument("--doc-type", required=True, choices=sorted(EXTRACTORS))
    args = parser.parse_args(argv)
    path = Path(args.check_headers)
    checked = validate(path.read_bytes(), path.name)
    if not checked.ok:
        print(json.dumps({"ok": False, "reason": checked.reason}))  # noqa: T201
        return 1
    report = header_report(checked.rows, args.doc_type)
    ok = all(not r["missing_required"] for r in report)
    print(json.dumps({"ok": ok, "layouts": report}, indent=2))  # noqa: T201
    return 0 if ok else 1


__all__ = [
    "ACCOUNT_TYPE_LABELS",
    "EXTRACTORS",
    "INCOME_ACTIONS",
    "account_type_of",
    "classify_action",
    "extract",
    "header_report",
    "staged_summary",
]


if __name__ == "__main__":
    raise SystemExit(main())
