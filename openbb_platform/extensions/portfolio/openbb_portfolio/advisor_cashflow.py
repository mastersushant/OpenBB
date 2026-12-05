"""Advisor cash flow and upcoming obligations from bank transactions (#1497).

Two token-gated routes, kept in their own module so sibling advisor
components do not conflict:

* ``GET /advisor/cashflow/monthly``: monthly inflow and outflow from
  ``bank_transactions`` (the #1488 import wizard's Bank of America importer),
  with internal transfers, card payments and refunds separated from real
  spending by deterministic rules.
* ``GET /advisor/obligations``: the owner's obligations calendar (CSV) united
  with recurring payees detected in the transactions. An unknown amount stays
  unknown, never 0.

Classification is rule-driven and owner-editable: ``ADVISOR_CASHFLOW_RULES_FILE``
points at a YAML file (template: ``deploy/docker/advisor-templates``). Only
aggregates and masked labels leave this module; logs carry counts only.
"""

from __future__ import annotations

import calendar
import csv
import logging
import os
import re
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Query, Request

from openbb_portfolio.access import UNAUTHORIZED_DETAIL, authorized
from openbb_portfolio.db import query

LOG = logging.getLogger("openbb_portfolio")

router = APIRouter()

RULES_ENV = "ADVISOR_CASHFLOW_RULES_FILE"
OBLIGATIONS_ENV = "ADVISOR_OBLIGATIONS_FILE"

TRANSFER, CARD_PAYMENT, REFUND, INCOME, SPENDING = (
    "transfer",
    "card_payment",
    "refund",
    "income",
    "spending",
)
CATEGORIES = (TRANSFER, CARD_PAYMENT, REFUND, INCOME, SPENDING)
_PAIRABLE = (None, TRANSFER, CARD_PAYMENT)
_CENT = Decimal("0.01")
MAX_FILE_BYTES = 64 * 1024
MAX_DEPTH = 8
MAX_RULES = 200

DEFAULT_RULES: dict[str, Any] = {
    "version": 1,
    "pairing": {"window_days": 3},
    "linked_accounts": [],
    "refund_lookback_days": 90,
    "payee_rules": [
        {
            "id": "card-payment",
            "category": CARD_PAYMENT,
            "contains": [
                "PAYMENT THANK YOU",
                "ONLINE PAYMENT",
                "CREDIT CARD PAYMENT",
                "AUTOPAY PAYMENT",
                "CARD PAYMENT",
            ],
        },
        {
            "id": "transfer",
            "category": TRANSFER,
            "contains": [
                "ONLINE BANKING TRANSFER",
                "TRANSFER TO",
                "TRANSFER FROM",
                "WIRE TRANSFER BETWEEN",
            ],
        },
        {
            "id": "refund",
            "category": REFUND,
            "direction": "credit",
            "contains": ["REFUND", "RETURN", "REVERSAL", "CREDIT ADJUSTMENT"],
        },
    ],
    "recurring": {
        "min_occurrences": 3,
        "amount_tolerance_pct": 15,
        "cadence_days": [26, 35],
        "lookback_months": 7,
    },
}


# --------------------------------------------------------------------------- #
#  Rules
# --------------------------------------------------------------------------- #


def _is_int(value: Any, low: int, high: int) -> bool:
    return (
        isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    )


def _check_yaml_shape(text: str) -> None:
    """Reject aliases and over-deep nesting before the document is built."""
    depth = 0
    for event in yaml.parse(text):
        if isinstance(event, yaml.AliasEvent):
            raise ValueError("cash-flow rules file must not use YAML aliases")
        if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            depth += 1
            if depth > MAX_DEPTH:
                raise ValueError("cash-flow rules file is nested too deeply")
        elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1


def _validate_payee_rules(rules: Any) -> None:
    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise ValueError("cash-flow rules: payee_rules must be a list")
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("category") not in CATEGORIES:
            raise ValueError("cash-flow rule has an unknown category")
        if set(rule) - {"id", "category", "direction", "contains"}:
            raise ValueError("cash-flow rule has an unknown key")
        if rule.get("direction", "any") not in ("any", "credit", "debit"):
            raise ValueError("cash-flow rule has an unknown direction")
        patterns = rule.get("contains")
        if not isinstance(patterns, list) or not 0 < len(patterns) <= MAX_RULES:
            raise ValueError("cash-flow rule needs a contains list")
        if not all(isinstance(p, str) and p.strip() for p in patterns):
            raise ValueError("cash-flow rule has an empty or non-text pattern")


def _validate_recurring(cfg: Any) -> None:
    keys = set(DEFAULT_RULES["recurring"])
    if not isinstance(cfg, dict) or set(cfg) != keys:
        raise ValueError(
            "cash-flow rules: recurring must define exactly " + ", ".join(sorted(keys))
        )
    cadence = cfg["cadence_days"]
    tol = cfg["amount_tolerance_pct"]
    if not (
        _is_int(cfg["min_occurrences"], 2, 24)
        and _is_int(cfg["lookback_months"], 1, 36)
        and isinstance(tol, (int, float))
        and not isinstance(tol, bool)
        and 0 <= tol <= 100
        and isinstance(cadence, list)
        and len(cadence) == 2
        and all(_is_int(c, 1, 400) for c in cadence)
        and cadence[0] <= cadence[1]
    ):
        raise ValueError("cash-flow rules: recurring has an invalid value")


def _validate_rules(rules: dict[str, Any]) -> None:
    pairing = rules["pairing"]
    if not isinstance(pairing, dict) or set(pairing) != {"window_days"}:
        raise ValueError("cash-flow rules: pairing must be a mapping with window_days")
    if not _is_int(pairing["window_days"], 0, 30):
        raise ValueError("cash-flow rules: pairing.window_days must be 0-30")
    if not _is_int(rules["refund_lookback_days"], 0, 3650):
        raise ValueError("cash-flow rules: refund_lookback_days must be 0-3650")
    if not _is_int(rules["version"], 1, 1):
        raise ValueError("cash-flow rules: unsupported version")
    _validate_payee_rules(rules["payee_rules"])
    _validate_recurring(rules["recurring"])
    linked = rules["linked_accounts"]
    if (
        not isinstance(linked, list)
        or len(linked) > MAX_RULES
        or not all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(isinstance(a, str) and a.strip() for a in pair)
            for pair in linked
        )
    ):
        raise ValueError(
            "cash-flow rules: linked_accounts must be a list of account pairs"
        )


def load_rules(path: str | None = None) -> dict[str, Any]:
    """Return the rules: the owner's file when configured, else the defaults.

    The whole schema is validated. An unreadable, oversized or invalid file
    raises ``ValueError`` (the route answers 503) rather than silently falling
    back, so a typo never changes totals. A missing top-level section takes
    its default; a present one must be complete and well-typed.
    """
    path = path if path is not None else os.environ.get(RULES_ENV, "").strip()
    if not path:
        return DEFAULT_RULES
    try:
        file = Path(path)
        if file.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("cash-flow rules file is too large")
        text = file.read_text(encoding="utf-8")
        _check_yaml_shape(text)
        raw = yaml.safe_load(text)
    except ValueError as exc:
        if str(exc).startswith("cash-flow rules"):
            raise
        raise ValueError("cash-flow rules file cannot be read") from exc
    except (OSError, yaml.YAMLError, RecursionError) as exc:
        raise ValueError("cash-flow rules file cannot be read") from exc
    if not isinstance(raw, dict) or not raw:
        raise ValueError("cash-flow rules file must be a non-empty mapping")
    if set(raw) - set(DEFAULT_RULES) or any(v is None for v in raw.values()):
        raise ValueError("cash-flow rules file has an unknown or empty key")
    rules = {**DEFAULT_RULES, **raw}
    _validate_rules(rules)
    return rules


# --------------------------------------------------------------------------- #
#  Classification
# --------------------------------------------------------------------------- #


@dataclass
class Txn:
    """One bank transaction (account label already masked by the importer)."""

    idx: int
    account: str
    account_type: str
    posted: date
    text: str  # upper-case payee + description
    amount: Decimal
    category: str = ""
    reason: str = ""
    paired: bool = False


def _money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP)


def _to_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def to_txns(rows: list[dict]) -> list[Txn]:
    """Convert DB rows to ordered :class:`Txn` objects (stable, deterministic)."""
    txns = [
        Txn(
            idx=0,
            account=str(r.get("account_name") or ""),
            account_type=str(r.get("account_type") or ""),
            posted=_to_date(r["posted_date"]),
            text=f"{r.get('payee') or ''} {r.get('description') or ''}".upper().strip(),
            amount=_money(r["amount"]),
        )
        for r in rows
    ]
    txns.sort(key=lambda t: (t.posted, t.account, t.amount, t.text))
    for i, txn in enumerate(txns):
        txn.idx = i
    return txns


def _rule_category(txn: Txn, rules: list[dict]) -> tuple[str | None, str]:
    for rule in rules:
        direction = rule.get("direction", "any")
        if direction == "credit" and txn.amount <= 0:
            continue
        if direction == "debit" and txn.amount >= 0:
            continue
        if any(str(p).upper() in txn.text for p in rule["contains"]):
            return rule["category"], f"rule:{rule.get('id', '?')}"
    return None, ""


def _norm(account: str) -> str:
    return " ".join(account.upper().split())


def classify(txns: list[Txn], rules: dict[str, Any]) -> list[Txn]:
    """Set ``category`` and ``reason`` on every transaction (in place)."""
    forced: dict[int, str | None] = {}
    for txn in txns:
        cat, why = _rule_category(txn, rules["payee_rules"])
        forced[txn.idx] = cat
        if cat:
            txn.category, txn.reason = cat, why
    # Pairing: opposite sign, same amount, different accounts, within the window.
    window = int(rules["pairing"]["window_days"])
    linked = {frozenset(_norm(a) for a in pair) for pair in rules["linked_accounts"]}
    eligible = [t for t in txns if forced[t.idx] in _PAIRABLE]
    for debit in (t for t in eligible if t.amount < 0):
        if debit.paired:
            continue
        best: Txn | None = None
        for credit in eligible:
            if (
                credit.paired
                or credit.amount != -debit.amount
                or credit.account == debit.account
                or abs((credit.posted - debit.posted).days) > window
            ):
                continue
            # Equal amounts alone are a coincidence (a store debit and a friend's
            # payment): a leg must match a transfer/card-payment rule, or the
            # owner must declare the two accounts linked.
            if not (
                forced[debit.idx]
                or forced[credit.idx]
                or frozenset((_norm(debit.account), _norm(credit.account))) in linked
            ):
                continue
            gap = abs((credit.posted - debit.posted).days)
            if best is None or (gap, credit.idx) < (
                abs((best.posted - debit.posted).days),
                best.idx,
            ):
                best = credit
        if best is not None:
            cat = (
                CARD_PAYMENT
                if "credit_card" in (debit.account_type, best.account_type)
                else TRANSFER
            )
            for leg in (debit, best):
                leg.paired, leg.category, leg.reason = True, cat, "paired"
    lookback = int(rules["refund_lookback_days"])
    for txn in txns:
        if txn.category:
            continue
        if txn.amount < 0:
            txn.category, txn.reason = SPENDING, "debit"
        elif txn.account_type == "credit_card":
            txn.category, txn.reason = REFUND, "card-credit"
        elif any(
            p.amount == -txn.amount
            and p.account == txn.account
            and p.text == txn.text
            and 0 <= (txn.posted - p.posted).days <= lookback
            for p in txns[: txn.idx]
        ):
            txn.category, txn.reason = REFUND, "reverses-debit"
        else:
            txn.category, txn.reason = INCOME, "credit"
    return txns


# --------------------------------------------------------------------------- #
#  Monthly cash flow
# --------------------------------------------------------------------------- #


def _add_months(day: date, months: int) -> date:
    month_index = day.year * 12 + day.month - 1 + months
    year, month = divmod(month_index, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def monthly_cashflow(
    txns: list[Txn], as_of: date, months: int = 12
) -> list[dict[str, Any]]:
    """Aggregate classified transactions by month (newest month last).

    A month with no transactions at all is omitted (unknown, not zero). The
    ``excluded`` amounts count a paired movement once (its debit leg) and an
    unpaired excluded row by its absolute amount.
    """
    first = _add_months(as_of.replace(day=1), -(months - 1))
    latest = max((t.posted for t in txns), default=None)
    buckets: dict[str, dict[str, Any]] = {}
    for txn in txns:
        if not first <= txn.posted <= as_of:
            continue
        key = txn.posted.strftime("%Y-%m")
        row = buckets.setdefault(
            key,
            {
                "month": key,
                "inflow": Decimal(0),
                "outflow": Decimal(0),
                "refunds": Decimal(0),
                "transfers_excluded": Decimal(0),
                "card_payments_excluded": Decimal(0),
                "transactions": 0,
                "unmatched_excluded": 0,
            },
        )
        row["transactions"] += 1
        if txn.category == INCOME:
            row["inflow"] += txn.amount
        elif txn.category == SPENDING:
            row["outflow"] += -txn.amount
        elif txn.category == REFUND:
            row["refunds"] += txn.amount
        else:
            field = (
                "transfers_excluded"
                if txn.category == TRANSFER
                else "card_payments_excluded"
            )
            if txn.paired:
                if txn.amount < 0:
                    row[field] += -txn.amount
            else:
                row[field] += abs(txn.amount)
                row["unmatched_excluded"] += 1
    current = as_of.strftime("%Y-%m")
    out = []
    for key in sorted(buckets):
        row = buckets[key]
        net = row["inflow"] - row["outflow"]
        out.append(
            {
                **{
                    k: (float(v) if isinstance(v, Decimal) else v)
                    for k, v in row.items()
                },
                "net": float(net),
                "state": "partial" if key == current else "complete",
                "data_through": latest.isoformat() if latest else None,
            }
        )
    return out


# --------------------------------------------------------------------------- #
#  Obligations
# --------------------------------------------------------------------------- #

_DIGIT = re.compile(r"\d")
MAX_LABEL_DIGITS = 4


def mask_label(text: str) -> str:
    """Mask account-like numbers in a label, keeping only the last four digits.

    Mirrors ``import_wizard/masking.py`` (this package cannot import
    ``portfolio_utils``): numerals are counted over the WHOLE label, so
    separators (``1234-5678``, ``12/34/56/78``, ``1234 / 5678``) cannot hide a
    number. A label with more than four numerals keeps its text before the
    first numeral and after the last one; everything in between becomes
    ``****NNNN`` (the last four numerals).
    """
    text = text or ""
    positions = [m.start() for m in _DIGIT.finditer(text)]
    if len(positions) <= MAX_LABEL_DIGITS:
        return text
    last4 = "".join(text[i] for i in positions[-MAX_LABEL_DIGITS:])
    head = text[: positions[0]].rstrip("*")
    return f"{head}****{last4}{text[positions[-1] + 1 :]}"


def _payee_key(text: str) -> str:
    tokens = re.sub(r"[^A-Z ]", " ", text.upper()).split()
    return " ".join(tokens[:3])


def _occurrences(item: dict[str, str], start: date, end: date) -> list[date]:
    freq = (item.get("frequency") or "monthly").strip().lower()
    due_date = (item.get("due_date") or "").strip()
    anchor = date.fromisoformat(due_date) if due_date else None
    if freq == "once":
        return [anchor] if anchor and start <= anchor <= end else []
    step = {"monthly": 1, "quarterly": 3, "annual": 12}.get(freq)
    if step is None:
        return []
    due_day = (item.get("due_day") or "").strip()
    if freq == "monthly" and due_day:
        base = start.replace(day=1)
        days = [
            _add_months(base, n).replace(day=1)
            for n in range(
                0, (end.year - start.year) * 12 + end.month - start.month + 2
            )
        ]
        found = []
        for first in days:
            last_dom = calendar.monthrange(first.year, first.month)[1]
            cand = first.replace(day=min(int(due_day), last_dom))
            if start <= cand <= end:
                found.append(cand)
        return found
    if anchor is None:
        return []
    found, n = [], 0
    while True:
        cand = _add_months(anchor, step * n)
        if cand > end:
            return found
        if cand >= start:
            found.append(cand)
        n += 1
        if n > 600:  # safety bound
            return found


def _csv_amount(raw: str, line: int) -> float | None:
    cleaned = raw.strip().replace(",", "").lstrip("$")
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
        if not value.is_finite():
            raise InvalidOperation
        return float(_money(value))
    except InvalidOperation as exc:
        raise ValueError(
            f"obligations file row {line} has a non-numeric amount"
        ) from exc


def _check_schedule(item: dict[str, str], line: int) -> None:
    freq = (item.get("frequency") or "monthly").strip().lower()
    due_day = (item.get("due_day") or "").strip()
    due_date = (item.get("due_date") or "").strip()
    if freq not in ("once", "monthly", "quarterly", "annual"):
        raise ValueError(f"obligations file row {line} has an unknown frequency")
    try:
        if due_date:
            date.fromisoformat(due_date)
        if due_day and not 1 <= int(due_day) <= 31:
            raise ValueError
    except ValueError as exc:
        raise ValueError(
            f"obligations file row {line} has an invalid due date"
        ) from exc
    if not due_date and not (freq == "monthly" and due_day):
        raise ValueError(f"obligations file row {line} needs a due date")


def owner_obligations(path: str, start: date, end: date) -> list[dict[str, Any]]:
    """Read the owner's obligations CSV and expand it into the window."""
    rows: list[dict[str, Any]] = []
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise ValueError("obligations file is too large")
    with open(path, newline="", encoding="utf-8") as handle:
        for line, item in enumerate(csv.DictReader(handle), start=2):
            if not (item.get("item") or "").strip():
                continue
            amount = _csv_amount(item.get("amount") or "", line)
            _check_schedule(item, line)
            for due in _occurrences(item, start, end):
                rows.append(
                    {
                        "due": due.isoformat(),
                        "item": mask_label(item["item"].strip()),
                        "account": mask_label((item.get("account") or "").strip()),
                        "amount": amount,
                        "state": "scheduled" if amount is not None else "unknown",
                        "source": "owner",
                        "note": mask_label((item.get("note") or "").strip()),
                    }
                )
    return rows


def detect_recurring(
    txns: list[Txn], as_of: date, end: date, cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    """Find monthly recurring spending payees and project the next due date."""
    low, high = (int(x) for x in cfg["cadence_days"])
    tol = Decimal(str(cfg["amount_tolerance_pct"])) / 100
    need = int(cfg["min_occurrences"])
    groups: dict[str, list[Txn]] = {}
    for txn in txns:
        if txn.category == SPENDING and _payee_key(txn.text):
            groups.setdefault(_payee_key(txn.text), []).append(txn)
    found = []
    for key, members in sorted(groups.items()):
        members.sort(key=lambda t: t.posted)
        amounts = [-t.amount for t in members]
        med = Decimal(str(statistics.median(amounts)))
        if med == 0:
            continue
        steady = [t for t in members if abs(-t.amount - med) <= med * tol]
        if len(steady) < need:
            continue
        gaps = [(b.posted - a.posted).days for a, b in zip(steady, steady[1:])]
        if sum(1 for g in gaps if low <= g <= high) < need - 1:
            continue
        nxt = _add_months(steady[-1].posted, 1)
        if not as_of <= nxt <= end:
            continue
        found.append(
            {
                "due": nxt.isoformat(),
                "item": mask_label(key.title()),
                "account": mask_label(steady[-1].account),
                "amount": float(med.quantize(_CENT)),
                "state": "estimated",
                "source": "detected",
                "note": f"{len(steady)} monthly payments seen",
            }
        )
    return found


def _same_item(a: str, b: str) -> bool:
    """Return whether one label's whole tokens appear in order inside the other."""
    ta = re.findall(r"[A-Z0-9]+", a.upper())
    tb = re.findall(r"[A-Z0-9]+", b.upper())
    if not ta or not tb:
        return False
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return any(
        long_[i : i + len(short)] == short for i in range(len(long_) - len(short) + 1)
    )


def obligations(
    txns: list[Txn], as_of: date, days: int, rules: dict[str, Any], owner_path: str
) -> list[dict[str, Any]]:
    """Owner calendar united with detected recurring payees, sorted by date."""
    end = as_of + timedelta(days=days)
    rows = owner_obligations(owner_path, as_of, end) if owner_path else []
    cfg = rules["recurring"]
    since = _add_months(as_of, -int(cfg["lookback_months"]))
    recent = [t for t in txns if since <= t.posted <= as_of]
    for det in detect_recurring(recent, as_of, end, cfg):
        if not any(_same_item(det["item"], r["item"]) for r in rows):
            rows.append(det)
    return sorted(rows, key=lambda r: (r["due"], r["item"]))


# --------------------------------------------------------------------------- #
#  Data access and routes
# --------------------------------------------------------------------------- #


def load_transactions(owner: str | None, since: date) -> list[dict]:
    """Bank rows for the owner's accounts since ``since`` (no balances)."""
    sql = (
        "SELECT bt.account_name, bt.account_type, bt.posted_date, bt.payee,"
        " bt.description, bt.amount FROM bank_transactions bt"
    )
    params: list[Any] = []
    if owner:
        sql += " JOIN Account_Owner ao ON ao.account_name = bt.account_name WHERE ao.owner = %s AND"
        params.append(owner)
    else:
        sql += " WHERE"
    sql += " bt.posted_date >= %s ORDER BY bt.posted_date, bt.id"
    params.append(since.isoformat())
    return query(sql, tuple(params))


def _gate(request: Request) -> None:
    if not authorized(request):
        raise HTTPException(status_code=403, detail=UNAUTHORIZED_DETAIL)


def _as_of(snapshot_date: str | None) -> date:
    if not snapshot_date:
        return date.today()
    try:
        return date.fromisoformat(snapshot_date[:10])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid date") from exc


def _prepare(owner: str | None, since: date) -> tuple[list[Txn], dict[str, Any]]:
    try:
        rules = load_rules()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    try:
        rows = load_transactions(owner or None, since)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        LOG.warning("bank_transactions unavailable (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="bank transactions unavailable"
        ) from exc
    txns = classify(to_txns(rows), rules)
    LOG.info("advisor cashflow: %d transactions classified", len(txns))
    return txns, rules


@router.get("/advisor/cashflow/monthly")
async def advisor_cashflow_monthly(
    request: Request,
    owner: str | None = Query(None, description="Household owner"),
    snapshot_date: str | None = Query(None, description="As-of date (YYYY-MM-DD)"),
    months: int = Query(12, ge=1, le=36),
):
    """Monthly inflow/outflow with transfers, card payments and refunds apart."""
    _gate(request)
    as_of = _as_of(snapshot_date)
    since = _add_months(as_of.replace(day=1), -(months - 1) - 1)
    txns, _ = _prepare(owner, since)
    return monthly_cashflow(txns, as_of, months)


@router.get("/advisor/obligations")
async def advisor_obligations(
    request: Request,
    owner: str | None = Query(None, description="Household owner"),
    snapshot_date: str | None = Query(None, description="As-of date (YYYY-MM-DD)"),
    days: int = Query(60, ge=1, le=366),
):
    """Owner obligations calendar united with detected recurring payees."""
    _gate(request)
    as_of = _as_of(snapshot_date)
    txns, rules = _prepare(owner, _add_months(as_of, -8))
    path = os.environ.get(OBLIGATIONS_ENV, "").strip()
    try:
        return obligations(txns, as_of, days, rules, path)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise HTTPException(
            status_code=503, detail="obligations file cannot be read"
        ) from exc
    except ValueError as exc:
        reason = str(exc)
        if not reason.startswith("obligations file"):
            reason = "obligations file is invalid"
        raise HTTPException(status_code=503, detail=reason) from exc
