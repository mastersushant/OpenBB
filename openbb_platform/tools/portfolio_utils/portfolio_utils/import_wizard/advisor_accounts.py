"""Account health, coverage, reconciliation and refresh log (#1492, AC-01).

Backs the four ``adv_acct_*`` / ``adv_ov_coverage`` advisor widgets. Inputs:

* the owner's account register (``advisor_account_register``);
* published facts: ``Portfolio_Positions`` (snapshot dates) and
  ``bank_transactions`` (posted dates, amounts);
* import-wizard receipts, quarantine and in-flight uploads (evidence store).

States are never collapsed: ``fresh`` (data within the cadence), ``stale``
(older than the cadence), ``unknown`` (the register lists the account but no
data exists; never counted as zero) and ``unavailable`` (a data source could
not be read). A reconciliation break needs ``|delta| > 0.01``.

Logs and responses carry masked labels, counts, ids and hashes only; no
balances. Reconciliation deltas are the one money value shown, by design.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from . import config_store
from .account_register import COLUMNS, TABLE, label_is_masked, safe_label
from .importers import BANK_TABLE, FACT_TABLES, POSITIONS_TABLE
from .publish import SqlTarget
from .store import EvidenceStore

LOG = logging.getLogger("portfolio_utils.import_wizard")

TOLERANCE = Decimal("0.01")
CENT = Decimal("0.01")
FRESH, STALE, UNKNOWN, UNAVAILABLE = "fresh", "stale", "unknown", "unavailable"
LOG_LIMIT = 100


@dataclass
class AccountState:
    """One register row with its freshness at ``as_of``."""

    label: str
    institution: str
    account_type: str
    in_net_worth: bool
    is_liability: bool
    cadence_days: int
    last_date: str = ""
    age_days: int | None = None
    status: str = UNKNOWN


@dataclass
class Snapshot:
    """Everything one request needs, with per-source availability."""

    as_of: date
    register: list[AccountState] = field(default_factory=list)
    register_ok: bool = True
    sources_ok: bool = True


def parse_as_of(raw: str | None, today: date | None = None) -> date:
    """``as_of`` query value to a date; today (UTC) when blank or invalid."""
    try:
        return date.fromisoformat((raw or "").strip()[:10])
    except ValueError:
        return today or datetime.now(timezone.utc).date()


def _day(value: Any) -> str:
    return str(value)[:10] if value else ""


def _query(target: SqlTarget, sql: str, params: tuple = ()) -> list[tuple] | None:
    """Rows, or ``None`` when the source cannot be read (never a silent 0)."""
    try:
        return target.read_rows(sql, params)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("advisor accounts: source unreadable (%s)", type(exc).__name__)
        return None


LIABILITY_TYPES = frozenset({"credit_card", "loan", "mortgage"})
DEFAULT_CADENCE_DAYS = 30


def _config_accounts(
    target: SqlTarget, as_of: date, household: str = ""
) -> list[tuple] | None:
    """Register rows from the AC-02 owner-config store, or ``None`` if it has none.

    The household is the one asked for, else the only one configured. Optional
    flags default from the account type (cards, loans and mortgages are
    liabilities; every account counts toward net worth unless it says not to).
    """
    try:
        known = config_store.households(target)
        pick = household if household in known else ""
        if not pick and len(known) == 1:
            pick = known[0]
        if not pick:
            return None
        found = config_store.items_in_force(target, pick, as_of.isoformat(), "account")
    except Exception as exc:  # pylint: disable=broad-except
        LOG.info("advisor accounts: config store unreadable (%s)", type(exc).__name__)
        return None
    rows: list[tuple] = []
    for item in found:
        p = item["payload"]
        kind = str(p.get("type", "other"))
        rows.append(
            (
                str(p.get("label", "")),
                str(p.get("institution", "")),
                kind,
                str(p.get("tax_type", "none")),
                str(p.get("owner_role", "")),
                bool(p.get("is_liability", kind in LIABILITY_TYPES)),
                bool(p.get("in_net_worth", True)),
                int(p.get("cadence_days", DEFAULT_CADENCE_DAYS)),
            )
        )
    return sorted(rows) or None


def register_rows(
    target: SqlTarget, as_of: date, household: str = ""
) -> list[tuple] | None:
    """Register rows (``COLUMNS`` order): the owner-config store, else the table.

    ``None`` means the register cannot be read (never an empty register).
    """
    rows = _config_accounts(target, as_of, household)
    if rows is not None:
        return rows
    cols = ", ".join(COLUMNS)
    return _query(target, f"SELECT {cols} FROM {TABLE} ORDER BY label")  # noqa: S608


def load_snapshot(
    target: SqlTarget, as_of: date, account: str = "", household: str = ""
) -> Snapshot:
    """Read the register and the latest data date per account at ``as_of``."""
    snap = Snapshot(as_of=as_of)
    rows = register_rows(target, as_of, household)
    if rows is None:
        snap.register_ok = False
        return snap
    end = f"{as_of.isoformat()} 23:59:59"
    positions = _query(
        target,
        f"SELECT account_name, MAX(snapshot_date) FROM {POSITIONS_TABLE} "  # noqa: S608
        "WHERE snapshot_date <= %s GROUP BY account_name",
        (end,),
    )
    bank = _query(
        target,
        f"SELECT account_name, MAX(posted_date) FROM {BANK_TABLE} "  # noqa: S608
        "WHERE posted_date <= %s GROUP BY account_name",
        (end,),
    )
    snap.sources_ok = positions is not None and bank is not None
    last: dict[str, str] = {}
    for source in (positions or [], bank or []):
        for name, when in source:
            day = _day(when)
            if day and day > last.get(str(name), ""):
                last[str(name)] = day
    for r in rows:
        label, inst, kind, _tax, _role, liab, in_nw, cadence = r
        if account and label != account:
            continue
        if not label_is_masked(str(label)):
            # Never emit an unmasked label, even one written around the loader.
            LOG.warning("advisor accounts: register row skipped, label not masked")
            continue
        state = AccountState(
            str(label), str(inst), str(kind), bool(in_nw), bool(liab), int(cadence)
        )
        day = last.get(str(label), "")
        if day:
            state.last_date = day
            state.age_days = (as_of - date.fromisoformat(day)).days
            state.status = STALE if state.age_days > state.cadence_days else FRESH
        elif not snap.sources_ok:
            state.status = UNAVAILABLE
        snap.register.append(state)
    return snap


# -- reconciliation ----------------------------------------------------------
def _dec(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(CENT, ROUND_HALF_UP)


def _published_bank_net(target: SqlTarget, receipt: dict[str, Any]) -> Decimal | None:
    accounts = receipt.get("accounts") or []
    period = receipt.get("period") or {}
    if not accounts or not period.get("start") or not period.get("end"):
        return None
    marks = ", ".join(["%s"] * len(accounts))
    rows = _query(
        target,
        f"SELECT amount FROM {BANK_TABLE} WHERE account_name IN ({marks}) "  # noqa: S608
        "AND posted_date >= %s AND posted_date <= %s",
        (*accounts, period["start"], period["end"]),
    )
    return None if rows is None else sum((_dec(r[0]) for r in rows), Decimal("0"))


def _published_positions_total(
    target: SqlTarget, receipt: dict[str, Any]
) -> Decimal | None:
    recon = receipt["reconciliation"]
    accounts = recon.get("accounts") or []
    if not accounts:
        return None
    marks = ", ".join(["%s"] * len(accounts))
    day = recon["snapshot_date"]
    rows = _query(
        target,
        f"SELECT current_value FROM {POSITIONS_TABLE} "  # noqa: S608
        f"WHERE account_name IN ({marks}) AND snapshot_date >= %s AND snapshot_date <= %s",
        (*accounts, f"{day} 00:00:00", f"{day} 23:59:59"),
    )
    return None if rows is None else sum((_dec(r[0]) for r in rows), Decimal("0"))


def reconcile_receipt(target: SqlTarget, receipt: dict[str, Any]) -> dict[str, Any]:
    """Compare one receipt's statement/export total with the published facts.

    Returns ``{"status": reconciled|break|unverified|unavailable, "delta": Decimal|None}``.
    """
    recon = receipt.get("reconciliation") or {}
    if recon.get("kind") == "bank":
        expected = _dec(recon["statement_net"])
        published = _published_bank_net(target, receipt)
    elif recon.get("kind") == "positions":
        expected = _dec(recon["export_total"])
        published = _published_positions_total(target, receipt)
    else:
        return {"status": "unverified", "delta": None}
    if published is None:
        return {"status": UNAVAILABLE, "delta": None}
    delta = expected - published
    status = "break" if abs(delta) > TOLERANCE else "reconciled"
    return {"status": status, "delta": delta}


def _label(receipt: dict[str, Any]) -> str:
    accounts = receipt.get("accounts") or []
    if not accounts:
        return "-"
    extra = f" +{len(accounts) - 1}" if len(accounts) > 1 else ""
    return f"{safe_label(str(accounts[0]))}{extra}"


def _short(receipt_id: str) -> str:
    return (receipt_id or "")[:16]


def reconciliation_rows(
    target: SqlTarget,
    receipts: list[dict[str, Any]],
    account: str = "",
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """Open breaks and unverifiable receipts (reconciled ones are not listed)."""
    out: list[dict[str, Any]] = []
    for receipt in receipts:
        if account and account not in (receipt.get("accounts") or []):
            continue
        # Documents about a period that starts after ``as_of`` are not yet in view.
        recon = receipt.get("reconciliation") or {}
        starts = (receipt.get("period") or {}).get("start") or recon.get(
            "snapshot_date"
        )
        if as_of and starts and str(starts)[:10] > as_of.isoformat():
            continue
        result = reconcile_receipt(target, receipt)
        if result["status"] == "reconciled":
            continue
        issue = {
            "break": "Statement total differs from published rows",
            "unverified": "No statement total in the file",
            UNAVAILABLE: "Published rows could not be read",
        }[result["status"]]
        out.append(
            {
                "account": _label(receipt),
                "issue": issue,
                "status": result["status"],
                "delta": None if result["delta"] is None else float(result["delta"]),
                "evidence": f"receipt {_short(receipt.get('receipt_id', ''))}",
                "next": "Review the receipt and re-import" if result["delta"] else "-",
            }
        )
    return out


def break_count(rows: list[dict[str, Any]]) -> int:
    """Count open breaks (a delta over the tolerance)."""
    return sum(1 for r in rows if r["status"] == "break")


# -- refresh log -------------------------------------------------------------
def refresh_log_rows(store: EvidenceStore, account: str = "") -> list[dict[str, Any]]:
    """List accepted imports, quarantined files and in-flight uploads, newest first."""
    rows: list[dict[str, Any]] = []
    for r in store.list_receipts():
        if account and account not in (r.get("accounts") or []):
            continue
        facts = [(r.get("tables") or {}).get(t, {}) for t in FACT_TABLES]
        published = sum(t.get("inserted", 0) for t in facts)
        skipped = sum(t.get("skipped_duplicate", 0) for t in facts)
        rows.append(
            {
                "time": str(r.get("accepted_at", ""))[:16].replace("T", " "),
                "account": _label(r),
                "state": "completed",
                "detail": f"{published} rows published, {skipped} duplicates skipped",
            }
        )
    if account:
        return _newest(rows)
    for q in store.list_quarantine():
        rows.append(
            {
                "time": str(q.get("at", ""))[:16].replace("T", " "),
                "account": "-",
                "state": "failed",
                "detail": f"quarantined at {q.get('step', '?')}",
            }
        )
    waiting = {"queued": "queued", "running": "running", "blocked": "awaiting review"}
    for s in store.list_states():
        if s.get("state") in waiting:
            rows.append(
                {
                    "time": str(s.get("created_at", ""))[:16].replace("T", " "),
                    "account": f'{s.get("institution", "?")} {s.get("doc_type", "")}',
                    "state": waiting[s["state"]],
                    "detail": f'{(s.get("counts") or {}).get("staged", 0)} rows staged',
                }
            )
    return _newest(rows)


def _newest(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: r["time"], reverse=True)[:LOG_LIMIT]


# -- widget payloads ---------------------------------------------------------
def health_cards(snap: Snapshot, breaks: int | None) -> list[dict[str, Any]]:
    """Metric cards for ``adv_acct_kpis``; unknown stays "unknown", never 0."""
    if not snap.register_ok:
        return [{"label": "Account register", "value": "unavailable"}]
    if not snap.register:
        return [
            {
                "label": "Account register",
                "value": "unknown",
                "delta": "no accounts registered yet",
            }
        ]
    count = {
        s: sum(a.status == s for a in snap.register)
        for s in (FRESH, STALE, UNKNOWN, UNAVAILABLE)
    }
    cards = [
        {"label": "Registered accounts", "value": len(snap.register)},
        {"label": "Fresh", "value": count[FRESH]},
        {"label": "Stale", "value": count[STALE]},
        {"label": "Unknown", "value": count[UNKNOWN]},
    ]
    if count[UNAVAILABLE]:
        cards.append({"label": "Unavailable", "value": count[UNAVAILABLE]})
    cards.append(
        {
            "label": "Reconciliation breaks",
            "value": "unavailable" if breaks is None else breaks,
        }
    )
    return cards


def coverage_markdown(snap: Snapshot) -> str:
    """Markdown for ``adv_ov_coverage``: included, excluded, stale, unknown."""
    head = f"**As of {snap.as_of.isoformat()}** (valuation date)  \n"
    if not snap.register_ok:
        return head + "Account register unavailable: coverage cannot be shown."
    if not snap.register:
        return head + "No accounts registered yet: coverage is unknown."
    included = [a for a in snap.register if a.in_net_worth]
    excluded = [a for a in snap.register if not a.in_net_worth]

    def names(items: list[AccountState], detail: bool = False) -> str:
        parts = [
            (
                f"{a.label} ({a.age_days} days)"
                if detail and a.age_days is not None
                else a.label
            )
            for a in items
        ]
        return ", ".join(parts) or "none"

    stale = [a for a in included if a.status == STALE]
    unknown = [a for a in included if a.status == UNKNOWN]
    unavailable = [a for a in included if a.status == UNAVAILABLE]
    lines = [
        f"Included in net worth: {len(included)} accounts  ",
        f"Excluded by the register: {len(excluded)} ({names(excluded)})  ",
        f"Stale: {len(stale)} ({names(stale, True)})  ",
        f"Unknown (no data on file): {len(unknown)} ({names(unknown)})  ",
    ]
    if unavailable:
        lines.append(f"Unavailable (source unreadable): {len(unavailable)}  ")
    lines.append("_Unknown is not zero: accounts without data are not counted as $0._")
    return head + "\n".join(lines)
