"""Tax lots, gains budget and harvest candidates (#1506, AC-15 of #1487).

Two Portfolio Manager widgets, served by the import-wizard backend behind its
bearer-token gate:

* ``pm_tx_kpis`` (``GET /pm/tax/gains_budget``): realized short- and
  long-term gains year to date, harvestable losses and the gains budget left.
* ``pm_tx_tlh`` (``GET /pm/tax/harvest_candidates``): lots with an unrealized
  loss (or an unknown basis), a cross-account wash-sale check and the owner's
  replacement. **Preview only**: nothing is sold and no trade is proposed.

Sources, all read from the wizard's publish target:

* Lots: ``open_lots`` (Fidelity "Unrealized gain/loss by lot", #1495), the
  newest snapshot at or before the as-of date per account. Accounts without
  one fall back to the wizard ``lots`` doc type (``Portfolio_Positions`` rows
  with an ``acquired`` date); there a 0 basis means "not provided" because
  that table cannot store NULL.
* Realized gains: ``realized_lots`` (#1495). Activity (``account_activity``)
  supplies the sales coverage and the buys for the wash-sale check.
* Owner inputs (#1493 store): ``tax_input`` items with field ``gains_budget``
  for the year, and ``tlh_replacement`` items (``replacements`` plus an
  optional ``identical`` list of substantially identical symbols).

Wash-sale check: a loss lot is flagged when a buy or reinvestment of the same
symbol, or of a symbol the owner map declares substantially identical, falls
within 30 days of the as-of date in ANY account of the owner (IRAs
included). Symbols match as whole tokens, never as substrings. Without
activity covering the window the check reads "unknown", not "clear"; when the
activity ends before the window does (as-of + 30 days) it reads "partial
through <date>", never "clear". Unknown and partial losses are left out of
"Harvestable losses", which then reads "partial".

Short- and long-term (ST/LT) come from the broker's term as of the snapshot
(or sale) date; they are not recomputed from the acquired date.

States (never a made-up 0): ``ok``, ``zero`` (data covers it and the true
value is 0), ``partial`` (some lots or sales have no basis), ``stale``,
``unknown`` (nothing imported or configured) and ``unavailable`` (tables
cannot be read). Every account label leaving the module goes through the
shared ``masking.mask_label``. Logs carry counts only.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from . import config_store
from .advisor_reads import (
    ScopeError,
    _day as as_day,  # pylint: disable=protected-access
    _dec as as_dec,  # pylint: disable=protected-access
    scope_accounts,
)
from .importers import (
    ACTIVITY_TABLE,
    DOC_TYPES,
    INSTITUTION_LABELS,
    OPEN_LOTS_TABLE,
    POSITIONS_TABLE,
    REALIZED_TABLE,
)
from .masking import mask_label

LOG = logging.getLogger("portfolio_utils.import_wizard")

KPI_WIDGET = "pm_tx_kpis"
TLH_WIDGET = "pm_tx_tlh"
WASH_DAYS = 30
STALE_DAYS = 35
LOT_STALE_DAYS = 7
BUDGET_FIELD = "gains_budget"
NOT_TAXABLE = ("tax_deferred", "tax_free", "hsa", "education", "none")
BUY_ACTIONS = ("buy", "reinvestment")
KPI_LABELS = (
    "Realized ST gains YTD",
    "Realized LT gains YTD",
    "Harvestable losses",
    "Gains budget left",
)
LOTS_DOC = ("fidelity", "unrealized_lots")
POSITION_LOTS_DOC = ("fidelity", "lots")
REALIZED_DOC = ("fidelity", "realized_gains")


def _doc(ref: tuple[str, str]) -> tuple[str, str]:
    """``(label, link)`` of the import-wizard document that supplies a value."""
    inst, doc_type = ref
    label = f"{INSTITUTION_LABELS[inst]} · {DOC_TYPES[inst][doc_type]}"
    return f"Import via Document Import: {label}", f"import-wizard:{inst}/{doc_type}"


def _sym(value: Any) -> str:
    return str(value or "").strip().upper()


def _money(value: Decimal | None) -> str:
    if value is None:
        return "unknown"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _num(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _term(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text.startswith("L"):
        return "LT"
    if text.startswith("S"):
        return "ST"
    return ""


def _scope(accounts: list[str] | None, column: str = "account_name") -> tuple:
    if accounts is None:
        return "", ()
    marks = ", ".join(["%s"] * len(accounts))
    return f" AND {column} IN ({marks})", tuple(accounts)


# ---------------------------------------------------------------------------
# Owner configuration (#1493 store)
# ---------------------------------------------------------------------------


@dataclass
class OwnerConfig:
    """The owner inputs in force at the as-of date."""

    status: str = "unknown"  # ok | stale | unknown | unavailable
    budget: float | None = None
    replacements: dict[str, list[str]] = field(default_factory=dict)
    identical: dict[str, set[str]] = field(default_factory=dict)
    tax_types: dict[str, str] = field(default_factory=dict)
    has_map: bool = False

    def same_security(self, symbol: str) -> set[str]:
        """``symbol`` plus what the owner map declares substantially identical."""
        sym = _sym(symbol)
        return {sym} | self.identical.get(sym, set())


def config_in_force(
    target: Any, household: str, as_of: date
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Return the owner-config version in force at ``as_of`` and its items.

    An empty ``household`` picks the only household when there is exactly
    one. Raises when the store cannot be read (callers report "unavailable").
    """
    known = config_store.households(target)
    wanted = household if household in known else ""
    if not wanted and len(known) == 1 and not household:
        wanted = known[0]
    version = (
        config_store.version_in_force(target, wanted, as_of.isoformat())
        if wanted
        else None
    )
    items = config_store.items(target, version["id"]) if version else []
    return version, items


def config_status(version: dict[str, Any] | None, as_of: date) -> str:
    """``ok`` | ``stale`` (past its review interval) | ``unknown`` (none)."""
    if version is None:
        return "unknown"
    age = (as_of - date.fromisoformat(version["as_of"])).days
    review = version.get("review_every_days")
    return "stale" if review and age > review else "ok"


def load_config(target: Any, household: str, as_of: date) -> OwnerConfig:
    """Gains budget, TLH map and account tax types in force at ``as_of``."""
    cfg = OwnerConfig()
    try:
        version, items = config_in_force(target, household, as_of)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("tax: owner config unavailable: %s", type(exc).__name__)
        cfg.status = "unavailable"
        return cfg
    if version is None:
        return cfg
    cfg.status = config_status(version, as_of)
    cfg.has_map = "tlh_replacement" in version["kinds"]
    for item in items:
        payload = item["payload"]
        if item["kind"] == "tax_input":
            if payload["field"] == BUDGET_FIELD and payload["year"] == as_of.year:
                cfg.budget = float(payload["value"])
        elif item["kind"] == "tlh_replacement":
            sym = _sym(payload["symbol"])
            same = {_sym(s) for s in payload.get("identical", [])} - {sym}
            for other in same:
                cfg.identical.setdefault(sym, set()).add(other)
                cfg.identical.setdefault(other, set()).add(sym)
            cfg.replacements[sym] = [_sym(s) for s in payload["replacements"]]
        elif item["kind"] == "account":
            cfg.tax_types[str(payload["label"])] = str(payload["tax_type"])
    return cfg


# ---------------------------------------------------------------------------
# Lots
# ---------------------------------------------------------------------------


@dataclass
class Lot:
    """One open lot, from ``open_lots`` or the wizard ``lots`` doc type."""

    account: str
    account_type: str
    symbol: str
    acquired: date | None
    quantity: Decimal | None
    basis: Decimal | None
    value: Decimal | None
    gain: Decimal | None
    term: str
    snapshot: date
    doc: tuple[str, str]


def _newest(rows: list[tuple], snap_idx: int) -> list[tuple]:
    best: dict[str, date] = {}
    for row in rows:
        snap = as_day(row[snap_idx])
        if snap is not None and (row[0] not in best or snap > best[row[0]]):
            best[row[0]] = snap
    return [r for r in rows if as_day(r[snap_idx]) == best.get(r[0])]


def load_lots(target: Any, accounts: list[str] | None, as_of: date) -> list[Lot]:
    """Open lots in scope at ``as_of`` (raises when ``open_lots`` is unreadable)."""
    where, params = _scope(accounts)
    rows = target.query(
        "SELECT account_name, account_type, symbol, date_acquired, quantity, "  # noqa: S608  # nosec B608 - constant identifiers
        "cost_basis, current_value, unrealized_gain, term, snapshot_date "
        f"FROM {OPEN_LOTS_TABLE} WHERE snapshot_date <= %s{where}",  # noqa: S608
        (as_of.isoformat(), *params),
    )
    lots: list[Lot] = []
    for r in _newest(rows, 9):
        basis, value = as_dec(r[5]), as_dec(r[6])
        gain = as_dec(r[7])
        if basis is None:
            gain = None
        elif gain is None and value is not None:
            gain = value - basis
        lots.append(
            Lot(
                str(r[0]),
                str(r[1] or "unknown"),
                _sym(r[2]),
                as_day(r[3]),
                as_dec(r[4]),
                basis,
                value,
                gain,
                _term(r[8]),
                as_day(r[9]) or as_of,
                LOTS_DOC,
            )
        )
    covered = {lot.account for lot in lots}
    try:
        pos = target.query(
            "SELECT account_name, symbol, acquired, quantity, cost_basis_total, "  # noqa: S608  # nosec B608 - constant identifiers
            "current_value, term, snapshot_date "
            f"FROM {POSITIONS_TABLE} WHERE acquired IS NOT NULL "  # noqa: S608
            f"AND snapshot_date IS NOT NULL AND snapshot_date <= %s{where}",
            (as_of.isoformat(), *params),
        )
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("tax: positions lots unavailable: %s", type(exc).__name__)
        pos = []
    for r in _newest([p for p in pos if str(p[0]) not in covered], 7):
        basis, value = as_dec(r[4]), as_dec(r[5])
        if not basis:  # the positions table stores a missing basis as 0
            basis = None
        gain = value - basis if basis is not None and value else None
        lots.append(
            Lot(
                str(r[0]),
                "unknown",
                _sym(r[1]),
                as_day(r[2]),
                as_dec(r[3]),
                basis,
                value if value else None,
                gain,
                _term(r[6]),
                as_day(r[7]) or as_of,
                POSITION_LOTS_DOC,
            )
        )
    return lots


# ---------------------------------------------------------------------------
# Wash-sale check
# ---------------------------------------------------------------------------


@dataclass
class Activity:
    """Buys around the as-of date and per-account history coverage."""

    buys: list[tuple[str, str, str, date]]  # account, action, symbol, day
    coverage: dict[str, tuple[date, date]]  # account -> (first, last)
    universe: set[str]


def load_activity(target: Any, owner: str, lots: list[Lot], as_of: date) -> Activity:
    """Buys within ±30 days of ``as_of`` across ALL accounts of the owner."""
    # Every account of the owner (None = all), not just the account scope.
    accounts = scope_accounts(target, owner, "") if owner else None
    where, params = _scope(accounts)
    lo, hi = as_of - timedelta(days=WASH_DAYS), as_of + timedelta(days=WASH_DAYS)
    rows = target.query(
        "SELECT account_name, action, symbol, trade_date, quantity "  # noqa: S608  # nosec B608 - constant identifiers
        f"FROM {ACTIVITY_TABLE} WHERE action IN (%s, %s) "  # noqa: S608
        f"AND trade_date >= %s AND trade_date <= %s{where}",
        (*BUY_ACTIONS, lo.isoformat(), hi.isoformat(), *params),
    )
    buys = []
    for acct, action, symbol, day, qty in rows:
        quantity = as_dec(qty)
        when = as_day(day)
        if when is None or (quantity is not None and quantity <= 0):
            continue
        buys.append((str(acct), str(action), _sym(symbol), when))
    cover = target.query(
        "SELECT account_name, MIN(trade_date), MAX(trade_date) "  # noqa: S608  # nosec B608 - constant identifiers
        f"FROM {ACTIVITY_TABLE} WHERE 1 = 1{where} "  # noqa: S608
        "GROUP BY account_name",
        params,
    )
    coverage = {}
    for acct, first, last in cover:
        a, b = as_day(first), as_day(last)
        if a is not None and b is not None:
            coverage[str(acct)] = (a, b)
    if accounts is not None:
        universe = set(accounts)
    else:
        owned = target.query("SELECT DISTINCT account_name FROM Account_Owner")
        universe = {str(r[0]) for r in owned} | set(coverage)
        universe |= {lot.account for lot in lots}
    return Activity(buys, coverage, universe)


def recent_loss_sales(
    target: Any, owner: str, as_of: date, cfg: OwnerConfig
) -> set[str]:
    """Symbols the owner sold at a loss in a taxable account in the 30 days
    up to ``as_of`` (``realized_lots``): a buy of one of them (or of a
    substantially identical symbol) now would be a wash sale.
    """
    accounts = scope_accounts(target, owner, "") if owner else None
    where, params = _scope(accounts)
    lo = as_of - timedelta(days=WASH_DAYS)
    rows = target.query(
        "SELECT account_type, account_name, symbol, gain "  # noqa: S608  # nosec B608 - constant identifiers
        f"FROM {REALIZED_TABLE} WHERE date_sold >= %s AND date_sold <= %s"  # noqa: S608
        f"{where}",
        (lo.isoformat(), as_of.isoformat(), *params),
    )
    out = set()
    for kind, acct, symbol, gain in rows:
        loss = as_dec(gain)
        if loss is not None and loss < 0 and _is_taxable(kind, acct, cfg):
            out.add(_sym(symbol))
    return out


def wash_check(
    lot: Lot, lots: list[Lot], act: Activity, cfg: OwnerConfig, as_of: date
) -> dict[str, Any]:
    """Flag, text and evidence fields of the wash-sale preview for one lot."""
    same = cfg.same_security(lot.symbol)
    lo, hi = as_of - timedelta(days=WASH_DAYS), as_of + timedelta(days=WASH_DAYS)
    hits: list[tuple[date, str, str]] = []
    for acct, action, symbol, day in act.buys:
        if symbol not in same or not lo <= day <= hi:
            continue
        if acct == lot.account and symbol == lot.symbol and day == lot.acquired:
            continue  # the lot's own purchase
        hits.append((day, action, acct))
    for other in lots:
        if other is lot or other.symbol not in same or other.acquired is None:
            continue
        if lo <= other.acquired <= hi and other.account in act.universe | {lot.account}:
            hits.append((other.acquired, "open lot", other.account))
    if hits:
        day, action, acct = sorted(hits, key=lambda h: abs((as_of - h[0]).days))[0]
        gap = (as_of - day).days
        when = f"{gap} days before" if gap >= 0 else f"{-gap} days after"
        more = f" (+{len(hits) - 1} more)" if len(hits) > 1 else ""
        return {
            "wash_sale_flag": True,
            "wash_sale": f"flagged: {action} {when}{more}",
            "wash_sale_account": mask_label(acct),
            "wash_sale_buy_date": day.isoformat(),
        }
    uncovered = [
        a for a in act.universe if a not in act.coverage or act.coverage[a][0] > lo
    ]
    if uncovered:
        return {
            "wash_sale_flag": None,
            "wash_sale": f"unknown: no activity covering the window in "
            f"{len(uncovered)} of {len(act.universe)} accounts",
            "wash_sale_account": None,
            "wash_sale_buy_date": None,
        }
    through = min(act.coverage[a][1] for a in act.universe) if act.universe else None
    if through is None or through < hi:
        # A buy after the imported activity could still fall in the window.
        until = through.isoformat() if through else "no activity"
        return {
            "wash_sale_flag": None,
            "wash_sale": f"partial through {until}: no buys found; the window "
            f"runs to {hi.isoformat()}",
            "wash_sale_account": None,
            "wash_sale_buy_date": None,
            "activity_through": through.isoformat() if through else None,
        }
    return {
        "wash_sale_flag": False,
        "wash_sale": "clear: no buys within 30 days",
        "wash_sale_account": None,
        "wash_sale_buy_date": None,
        "activity_through": through.isoformat() if through else None,
    }


# ---------------------------------------------------------------------------
# Harvest candidates (pm_tx_tlh)
# ---------------------------------------------------------------------------

_TLH_COLUMNS = (
    "lot",
    "account",
    "account_type",
    "symbol",
    "acquired",
    "quantity",
    "cost_basis",
    "current_value",
    "loss",
    "term",
    "basis_status",
    "wash_sale",
    "wash_sale_flag",
    "wash_sale_account",
    "wash_sale_buy_date",
    "replacement",
    "missing_document",
    "document_link",
    "snapshot_date",
    "status",
)


def _status_row(status: str, note: str, doc: tuple[str, str] | None = None) -> dict:
    row: dict[str, Any] = dict.fromkeys(_TLH_COLUMNS)
    row.update(lot=f"({note})", status=status)
    if doc:
        row["missing_document"], row["document_link"] = _doc(doc)
    return row


def _is_taxable(account_type: Any, account: Any, cfg: OwnerConfig) -> bool:
    """Return True unless the account type (or its configured tax type) is exempt."""
    kind = str(account_type or "unknown")
    if kind == "unknown":
        kind = cfg.tax_types.get(str(account), "unknown")
    return kind not in NOT_TAXABLE


def _taxable(lot: Lot, cfg: OwnerConfig) -> bool:
    return _is_taxable(lot.account_type, lot.account, cfg)


def _replacement(symbol: str, cfg: OwnerConfig) -> str:
    if cfg.status == "unavailable":
        return "owner map unavailable"
    if not cfg.has_map:
        return "owner map not configured"
    picks = [
        s
        for s in cfg.replacements.get(symbol, [])
        if s not in cfg.same_security(symbol)
    ]
    return ", ".join(picks) if picks else "none in owner map"


def _candidates(
    target: Any, owner: str, account: str, as_of: date, household: str
) -> tuple[list[dict[str, Any]], list[Lot]]:
    """Candidate rows and every in-scope lot (raises on unreadable tables)."""
    accounts = scope_accounts(target, owner, account)
    lots = load_lots(target, accounts, as_of)
    if not lots:
        return [_status_row("unknown", "no lot import for this scope", LOTS_DOC)], []
    cfg = load_config(target, household, as_of)
    taxable = [lot for lot in lots if _taxable(lot, cfg)]
    picked = [lot for lot in taxable if lot.basis is None or (lot.gain or 0) < 0]
    if not picked:
        note = (
            "no lots with an unrealized loss"
            if taxable
            else "every lot is in a tax-advantaged account"
        )
        return [_status_row("zero", note)], lots
    act = load_activity(target, owner, lots, as_of)
    picked.sort(key=lambda lt: (lt.gain is None, lt.gain or 0, lt.symbol))
    rows = []
    ordinal: dict[str, int] = {}
    for lot in picked:
        ordinal[lot.symbol] = ordinal.get(lot.symbol, 0) + 1
        stale = (as_of - lot.snapshot).days > LOT_STALE_DAYS
        row: dict[str, Any] = {
            "lot": f"{lot.symbol} #{ordinal[lot.symbol]}",
            "account": mask_label(lot.account),
            "account_type": lot.account_type,
            "symbol": lot.symbol,
            "acquired": lot.acquired.isoformat() if lot.acquired else None,
            "quantity": _num(lot.quantity),
            "cost_basis": _num(lot.basis),
            "current_value": _num(lot.value),
            "loss": _num(lot.gain) if lot.basis is not None else None,
            "term": lot.term or "unknown",
            "basis_status": "known" if lot.basis is not None else "basis unknown",
            "replacement": _replacement(lot.symbol, cfg),
            "missing_document": None,
            "document_link": None,
            "snapshot_date": lot.snapshot.isoformat(),
            "status": "stale" if stale else "ok",
        }
        if lot.basis is None:
            row["missing_document"], row["document_link"] = _doc(lot.doc)
        row.update(wash_check(lot, lots, act, cfg, as_of))
        rows.append(row)
    return rows, lots


def harvest_candidates(  # pylint: disable=too-many-arguments
    target: Any,
    *,
    owner: str,
    account: str,
    as_of: date,
    household: str,
    group_by: str = "",
) -> list[dict[str, Any]]:
    """``pm_tx_tlh`` rows: loss / basis-unknown lots with the wash-sale preview.

    ``group_by=account`` (the PM pivot) orders the rows by account first;
    any other pivot keeps the largest loss first. ``term`` is the broker's
    ST/LT as of the lot snapshot date; it is not recomputed here.
    """
    try:
        rows, _lots = _candidates(target, owner, account, as_of, household)
        if group_by == "account":
            rows.sort(key=lambda r: str(r["account"] or ""))
    except ScopeError:
        return [_status_row("unknown", "no accounts are mapped to this owner")]
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("tax: harvest candidates unavailable: %s", type(exc).__name__)
        return [_status_row("unavailable", "lot or activity tables cannot be read")]
    flagged = sum(1 for r in rows if r.get("wash_sale_flag"))
    LOG.info("tax: %d candidate rows, %d wash-sale flagged", len(rows), flagged)
    return rows


# ---------------------------------------------------------------------------
# Gains budget (pm_tx_kpis)
# ---------------------------------------------------------------------------


def _metric(label: str, amount: Decimal | None, status: str, note: str) -> dict:
    value = _money(amount) if amount is not None else status
    return {
        "label": label,
        "value": value,
        "delta": note,
        "amount": _num(amount),
        "status": status,
        "note": note,
    }


def _realized(
    target: Any, accounts: list[str] | None, as_of: date, cfg: OwnerConfig
) -> list[dict[str, Any]]:
    """Realized ST/LT cards; the term is the broker's, as of the sale date."""
    where, params = _scope(accounts)
    start = date(as_of.year, 1, 1)
    raw = target.query(
        "SELECT account_type, term, gain, date_sold, account_name "  # noqa: S608  # nosec B608 - constant identifiers
        f"FROM {REALIZED_TABLE} WHERE date_sold >= %s AND date_sold <= %s"  # noqa: S608
        f"{where}",
        (start.isoformat(), as_of.isoformat(), *params),
    )
    rows = [r for r in raw if _is_taxable(r[0], r[4], cfg)]
    sales = target.query(
        "SELECT COUNT(*), MAX(trade_date) "  # noqa: S608  # nosec B608 - constant identifiers
        f"FROM {ACTIVITY_TABLE} WHERE trade_date >= %s AND trade_date <= %s"  # noqa: S608
        f"{where}",
        (start.isoformat(), as_of.isoformat(), *params),
    )
    sells = target.query(
        f"SELECT account_type, account_name FROM {ACTIVITY_TABLE} WHERE action = %s "  # noqa: S608
        f"AND trade_date >= %s AND trade_date <= %s{where}",
        ("sell", start.isoformat(), as_of.isoformat(), *params),
    )
    n_activity, last_activity = sales[0] if sales else (0, None)
    n_sells = sum(1 for kind, acct in sells if _is_taxable(kind, acct, cfg))
    last = max(
        [d for d in (as_day(last_activity),) if d]
        + [d for d in (as_day(r[3]) for r in rows) if d],
        default=None,
    )
    stale = last is not None and (as_of - last).days > STALE_DAYS
    out = []
    for term, label in (("ST", KPI_LABELS[0]), ("LT", KPI_LABELS[1])):
        if rows:
            mine = [r for r in rows if _term(r[1]) == term]
            known = [d for d in (as_dec(r[2]) for r in mine) if d is not None]
            # This card's sales without a gain, plus sales of unknown term.
            missing = sum(
                1
                for r in rows
                if not _term(r[1]) or (_term(r[1]) == term and as_dec(r[2]) is None)
            )
            total = sum(known, Decimal(0))
            if stale:
                status = "stale"
            elif missing:
                status = "partial"
            else:
                status = "ok" if total else "zero"
            note = f"{len(mine)} sales YTD"
            if missing:
                note += f"; {missing} with basis unknown or term unknown"
            out.append(_metric(label, total, status, note))
        elif n_activity and not n_sells:
            out.append(
                _metric(
                    label,
                    Decimal(0),
                    "stale" if stale else "zero",
                    "no sales YTD in the imported activity",
                )
            )
        else:
            note = (
                "sales YTD without a realized gain/loss import"
                if n_sells
                else "no realized gain/loss or activity import this year"
            )
            out.append(
                _metric(label, None, "unknown", note + f" ({_doc(REALIZED_DOC)[0]})")
            )
    return out


def gains_budget(
    target: Any, *, owner: str, account: str, as_of: date, household: str
) -> list[dict[str, Any]]:
    """``pm_tx_kpis`` metric cards (value plus status; never a made-up 0).

    ST/LT come from the broker's term as of the snapshot or sale date; they are
    not recomputed here.
    """
    try:
        accounts = scope_accounts(target, owner, account)
    except ScopeError:
        note = "no accounts are mapped to this owner"
        return [_metric(label, None, "unknown", note) for label in KPI_LABELS]
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("tax: ownership unavailable: %s", type(exc).__name__)
        return [_metric(lb, None, "unavailable", "cannot be read") for lb in KPI_LABELS]
    cfg = load_config(target, household, as_of)
    try:
        realized = _realized(target, accounts, as_of, cfg)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("tax: realized gains unavailable: %s", type(exc).__name__)
        realized = [
            _metric(lb, None, "unavailable", "realized gains cannot be read")
            for lb in KPI_LABELS[:2]
        ]
    try:
        rows, _lots = _candidates(target, owner, account, as_of, household)
        harvest = _harvest_metric(rows)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("tax: lots unavailable: %s", type(exc).__name__)
        harvest = _metric(KPI_LABELS[2], None, "unavailable", "lots cannot be read")
    out = [*realized, harvest, _budget_metric(cfg, realized, as_of)]
    LOG.info("tax: gains budget %s", ",".join(m["status"] for m in out))
    return out


def _harvest_metric(rows: list[dict[str, Any]]) -> dict[str, Any]:
    label = KPI_LABELS[2]
    if len(rows) == 1 and rows[0]["symbol"] is None:
        status = rows[0]["status"]
        amount = Decimal(0) if status == "zero" else None
        return _metric(label, amount, status, str(rows[0]["lot"]).strip("()"))
    usable = [
        Decimal(str(r["loss"]))
        for r in rows
        if r["loss"] is not None and r["wash_sale_flag"] is False
    ]
    flagged = sum(1 for r in rows if r["wash_sale_flag"] is True)
    wash_unknown = sum(
        1 for r in rows if r["loss"] is not None and r["wash_sale_flag"] is None
    )
    unknown = sum(1 for r in rows if r["basis_status"] != "known")
    total = sum(usable, Decimal(0))
    if any(r["status"] == "stale" for r in rows):
        status = "stale"
    elif unknown or wash_unknown:
        status = "partial"
    else:
        status = "ok" if usable else "zero"
    note = (
        f"{len(usable)} lots; {flagged} wash-sale flagged; "
        f"{wash_unknown} wash-sale unknown; {unknown} basis unknown"
    )
    return _metric(label, total, status, note)


def _budget_metric(
    cfg: OwnerConfig, realized: list[dict[str, Any]], as_of: date
) -> dict[str, Any]:
    label = KPI_LABELS[3]
    if cfg.status == "unavailable":
        return _metric(label, None, "unavailable", "owner configuration cannot be read")
    if cfg.budget is None:
        return _metric(
            label,
            None,
            "unknown",
            f"no gains budget configured for {as_of.year} (tax_inputs: gains_budget)",
        )
    if any(m["amount"] is None for m in realized):
        return _metric(label, None, "unknown", "realized gains YTD are unknown")
    used = sum((Decimal(str(m["amount"])) for m in realized), Decimal(0))
    left = Decimal(str(cfg.budget)) - used
    states = {m["status"] for m in realized} | {cfg.status}
    status = (
        "stale" if "stale" in states else ("partial" if "partial" in states else "ok")
    )
    return _metric(label, left, status, "budget minus realized ST + LT gains YTD")


# ---------------------------------------------------------------------------
# widgets.json entries
# ---------------------------------------------------------------------------


def widgets_manifest_entries(params: list[dict[str, Any]]) -> dict[str, dict]:
    """Return the two widgets' manifest entries (``params``: the header params)."""

    def col(fld: str, header: str, **kw: Any) -> dict[str, Any]:
        return {"field": fld, "headerName": header, **kw}

    money = {"cellDataType": "number"}
    return {
        KPI_WIDGET: {
            "name": "Gains Budget",
            "description": "Realized short/long-term gains YTD (imported realized "
            "gain/loss), harvestable losses (loss lots not flagged as wash sales) "
            "and the gains budget left (owner configuration, tax_inputs "
            "gains_budget). Each card carries its status: ok, zero, partial, "
            "stale, unknown or unavailable.",
            "category": "Portfolio Manager",
            "subCategory": "Tax Lots & Harvesting",
            "type": "metric",
            "endpoint": "pm/tax/gains_budget",
            "gridData": {"w": 40, "h": 4},
            "params": params,
        },
        TLH_WIDGET: {
            "name": "Harvest Candidates (preview only)",
            "description": "Lots with an unrealized loss or an unknown basis, a "
            "wash-sale check across every account of the owner (buys and "
            "reinvestments within 30 days of the as-of date; same symbol or "
            "substantially identical per the owner's map) and the owner's "
            "replacement. Preview only: nothing is sold.",
            "category": "Portfolio Manager",
            "subCategory": "Tax Lots & Harvesting",
            "type": "table",
            "endpoint": "pm/tax/harvest_candidates",
            "gridData": {"w": 40, "h": 7},
            "params": params,
            "data": {
                "table": {
                    "showAll": True,
                    "columnsDefs": [
                        col("lot", "Lot"),
                        col("account", "Account"),
                        col("symbol", "Symbol"),
                        col("acquired", "Acquired"),
                        col("quantity", "Shares", **money),
                        col("cost_basis", "Cost basis", **money),
                        col("loss", "Unrealized loss", **money),
                        col("term", "Term"),
                        col("basis_status", "Basis"),
                        col("wash_sale", "Wash-sale check", width=240),
                        col("wash_sale_account", "Buy account"),
                        col("wash_sale_buy_date", "Buy date"),
                        col("replacement", "Replacement"),
                        col("missing_document", "Missing document", width=260),
                        col("document_link", "Document link"),
                        col("snapshot_date", "Snapshot"),
                        col("status", "Status"),
                    ],
                }
            },
        },
    }
