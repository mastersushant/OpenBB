"""Read models for the Income and Vesting widgets (#1495, AC-04 of #1487).

Both read the import wizard's publish target (the sandbox, or the live MySQL
when the owner switched the wizard to it), so they show exactly what was
accepted through the wizard.

States (never a made-up 0):

* ``ok``: data covers the requested period.
* ``zero``: data covers the period and the true total is 0 (e.g. a month of
  imported activity without any dividend or interest).
* ``unknown``: nothing imported for that scope or period. Shown as a gap in
  the chart or as a status row, never as 0.
* ``stale``: the newest imported activity is more than ``STALE_DAYS`` before
  the as-of date (newer months stay unknown), or the price used for a value
  estimate is older than ``PRICE_STALE_DAYS``.
* ``unavailable``: the tables cannot be read (not created on the live target,
  or the target is down).

Logging: counts only.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from .fidelity_history import ACCOUNT_TYPE_LABELS, INCOME_ACTIONS
from .importers import ACTIVITY_TABLE, POSITIONS_TABLE, VESTS_TABLE
from .publish import SqlTarget

LOG = logging.getLogger("portfolio_utils.import_wizard")

INCOME_WIDGET = "pm_pf_income"
VESTING_WIDGET = "adv_plan_vesting"
INCOME_MONTHS = 12
STALE_DAYS = 35
VEST_HORIZON_DAYS = 730
PRICE_STALE_DAYS = 7
CANCELLED = ("forfeited", "cancelled", "canceled")
INCOME_LABELS = {
    "dividend": "dividends",
    "interest": "interest",
    "cap_gain_dist": "capital gain distributions",
}


class ScopeError(LookupError):
    """The requested owner has no mapped accounts."""


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _day(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_as_of(value: str | None) -> date:
    """Return the header's as-of (``snapshot_date`` param), or today when empty."""
    return _day(value) or date.today()


def scope_accounts(target: SqlTarget, owner: str, account: str) -> list[str] | None:
    """Accounts in scope: ``None`` means all; raises ScopeError for an unmapped owner."""
    if account:
        return [account]
    if not owner:
        return None
    rows = target.query(
        "SELECT account_name FROM Account_Owner WHERE owner = %s", (owner,)
    )
    accounts = sorted({str(r[0]) for r in rows})
    if not accounts:
        raise ScopeError("no accounts are mapped to this owner")
    return accounts


def _scope_sql(accounts: list[str] | None, column: str = "account_name") -> tuple:
    if accounts is None:
        return "", ()
    marks = ", ".join(["%s"] * len(accounts))
    return f" AND {column} IN ({marks})", tuple(accounts)


def owner_options(target: SqlTarget) -> list[dict[str, str]]:
    """Owner choices (Account_Owner), first entry = all."""
    rows = target.query("SELECT DISTINCT owner FROM Account_Owner ORDER BY owner")
    return [{"label": "All owners", "value": ""}] + [
        {"label": str(r[0]), "value": str(r[0])} for r in rows
    ]


def account_options(target: SqlTarget) -> list[dict[str, str]]:
    """Account choices (masked labels), first entry = all."""
    rows = target.query(
        "SELECT DISTINCT account_name FROM Account_Owner ORDER BY account_name"
    )
    return [{"label": "All accounts", "value": ""}] + [
        {"label": str(r[0]), "value": str(r[0])} for r in rows
    ]


# ---------------------------------------------------------------------------
# Income (dividends and interest) by month
# ---------------------------------------------------------------------------


def _months(as_of: date, count: int) -> list[str]:
    year, month = as_of.year, as_of.month
    out = []
    for _ in range(count):
        out.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return out[::-1]


def _figure(
    traces: list[dict[str, Any]], title: str, meta: dict[str, Any], note: str = ""
) -> dict[str, Any]:
    annotations = []
    if note:
        annotations.append(
            {
                "text": note,
                "xref": "paper",
                "yref": "paper",
                "x": 0.5,
                "y": 0.5,
                "showarrow": False,
                "font": {"size": 12, "color": "#7d8b99"},
            }
        )
    return {
        "data": traces,
        "layout": {
            "title": {"text": title, "font": {"size": 13}},
            "barmode": "stack",
            "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
            "legend": {"orientation": "h", "y": -0.2},
            "paper_bgcolor": "rgba(0,0,0,0)",
            "plot_bgcolor": "rgba(0,0,0,0)",
            "yaxis": {"title": {"text": "USD"}},
            "annotations": annotations,
            # Read by the AI sidebar (#1489) through get_widget_data.
            "meta": meta,
        },
    }


def income_monthly(
    target: SqlTarget,
    owner: str = "",
    account: str = "",
    as_of: date | None = None,
    group_by: str = "",
) -> dict[str, Any]:
    """Monthly dividend, interest and capital-gain-distribution income (figure)."""
    as_of = as_of or date.today()
    months = _months(as_of, INCOME_MONTHS)
    by_account = group_by == "account"
    meta: dict[str, Any] = {
        "widget_id": INCOME_WIDGET,
        "as_of": as_of.isoformat(),
        "grouped_by": "account" if by_account else "account_type",
        "income_actions": list(INCOME_ACTIONS),
        "source": "Fidelity account history imported through the import wizard",
    }
    try:
        accounts = scope_accounts(target, owner, account)
    except ScopeError:
        meta["status"] = "unknown"
        return _figure(
            [], "Income (USD)", meta, "Unknown: no accounts mapped to this owner"
        )
    except Exception as exc:  # pylint: disable=broad-except
        return _unavailable_income(meta, exc)
    scope, params = _scope_sql(accounts)
    try:
        span = target.query(
            "SELECT account_name, account_type, MIN(trade_date), MAX(trade_date) "  # noqa: S608
            f"FROM {ACTIVITY_TABLE} WHERE trade_date <= %s{scope} "
            "GROUP BY account_name, account_type",
            (as_of.isoformat(), *params),
        )
        rows = target.query(
            "SELECT account_name, account_type, trade_date, action, amount "  # noqa: S608
            f"FROM {ACTIVITY_TABLE} WHERE trade_date >= %s AND trade_date <= %s{scope}",
            (f"{months[0]}-01", as_of.isoformat(), *params),
        )
    except Exception as exc:  # pylint: disable=broad-except
        return _unavailable_income(meta, exc)

    def series_key(acct: Any, acct_type: Any) -> str:
        if by_account:
            return str(acct)
        return ACCOUNT_TYPE_LABELS.get(str(acct_type), str(acct_type))

    # Coverage is per series (per account, or per account type): a series is
    # unknown outside its own first/last imported day, not the global span.
    coverage: dict[str, tuple[date, date]] = {}
    for acct, acct_type, lo_raw, hi_raw in span:
        lo, hi = _day(lo_raw), _day(hi_raw)
        if lo is None or hi is None:
            continue
        key = series_key(acct, acct_type)
        old = coverage.get(key)
        coverage[key] = (min(lo, old[0]), max(hi, old[1])) if old else (lo, hi)
    if not coverage:
        meta["status"] = "unknown"
        return _figure(
            [],
            "Income (USD)",
            meta,
            "Unknown: no Fidelity account history imported for this scope",
        )
    first = min(lo for lo, _ in coverage.values())
    last = max(hi for _, hi in coverage.values())

    def covers(key: str, month: str) -> bool:
        lo, hi = coverage[key]
        return lo.strftime("%Y-%m") <= month <= hi.strftime("%Y-%m")

    covered = [m for m in months if any(covers(k, m) for k in coverage)]
    sums: dict[str, dict[str, Decimal]] = defaultdict(dict)
    for acct, acct_type, trade_date, action, amount in rows:
        series = sums[series_key(acct, acct_type)]
        day = _day(trade_date)
        value = _dec(amount)
        if day is None or action not in INCOME_ACTIONS or value is None:
            continue
        month = day.strftime("%Y-%m")
        series[month] = series.get(month, Decimal(0)) + value
    traces = []
    month_sums: dict[str, Decimal] = {m: Decimal(0) for m in covered}
    by_key: dict[str, dict[str, float | None]] = {}
    for key in sorted(sums):
        y: list[float | None] = []
        for month in months:
            if key not in coverage or not covers(key, month):
                y.append(None)  # unknown: outside this series' own history
                continue
            amount_m = sums[key].get(month, Decimal(0))
            month_sums[month] += amount_m
            y.append(float(amount_m))
        by_key[key] = dict(zip(months, y))
        traces.append({"type": "bar", "name": key, "x": months, "y": y})
    totals: dict[str, float | None] = {
        m: (float(month_sums[m]) if m in month_sums else None) for m in months
    }
    stale = (as_of - last).days > STALE_DAYS
    meta.update(
        status="stale" if stale else ("zero" if not any(totals.values()) else "ok"),
        coverage={"first": first.isoformat(), "last": last.isoformat()},
        monthly_totals=totals,
        by_group=by_key,
        unknown_months=[m for m in months if m not in covered],
    )
    title = "Income (USD): dividends, interest, cap-gain distributions"
    if stale:
        title += f" · stale: history through {last.isoformat()}"
    LOG.info("income widget: %d rows, %d months covered", len(rows), len(covered))
    return _figure(traces, title, meta)


def _unavailable_income(meta: dict[str, Any], exc: Exception) -> dict[str, Any]:
    LOG.warning("income widget unavailable: %s", type(exc).__name__)
    meta["status"] = "unavailable"
    return _figure(
        [],
        "Income (USD)",
        meta,
        "Unavailable: account history cannot be read "
        "(run migrate_fidelity_history on the live database)",
    )


# ---------------------------------------------------------------------------
# Vesting schedule (RSU vests and ESPP purchases)
# ---------------------------------------------------------------------------


def _status_row(status: str) -> list[dict[str, Any]]:
    return [
        {
            "event_date": None,
            "plan": None,
            "event": None,
            "symbol": None,
            "shares": None,
            "last_close": None,
            "price_date": None,
            "est_value": None,
            "value_status": None,
            "status": status,
            "account": None,
        }
    ]


def _last_close(
    target: SqlTarget, symbol: str, as_of: date
) -> tuple[Decimal | None, date | None]:
    """Last close from the newest positions snapshot on or before ``as_of``."""
    if not symbol:
        return None, None
    rows = target.query(
        f"SELECT snapshot_date, current_value, quantity FROM {POSITIONS_TABLE} "  # noqa: S608
        "WHERE symbol = %s AND snapshot_date <= %s AND quantity > 0 "
        "ORDER BY snapshot_date DESC LIMIT 1",
        (symbol, f"{as_of.isoformat()} 23:59:59"),
    )
    if not rows:
        return None, None
    snap, value, qty = rows[0]
    value_d, qty_d = _dec(value), _dec(qty)
    if value_d is None or not qty_d:
        return None, _day(snap)
    return (value_d / qty_d).quantize(Decimal("0.01")), _day(snap)


def _latest_events(rows: list[tuple]) -> list[dict[str, Any]]:
    """One event per (grant, type, date), taken from its newest import.

    Rows are append-only: re-importing an updated schedule adds rows only for
    events whose quantity or status changed (unchanged ones are duplicates by
    fingerprint). So the newest import of each (grant, type, date) wins, and
    rows of that same import on that date (several tranches) are summed.
    """
    groups: dict[tuple, list[tuple]] = defaultdict(list)
    for row in rows:
        groups[(str(row[1]), str(row[2]), str(row[3])[:10])].append(row)
    events = []
    for group in groups.values():
        newest = max(group, key=lambda r: int(r[0]))
        receipt = str(newest[10])
        same = [r for r in group if str(r[10]) == receipt]
        quantities = [_dec(r[4]) for r in same]
        total = (
            None
            if any(q is None for q in quantities)
            else sum((q for q in quantities if q is not None), Decimal(0))
        )
        events.append(
            {
                "grant": str(newest[1]),
                "event_type": str(newest[2]),
                "event_date": _day(newest[3]),
                "quantity": total,
                "status": str(newest[5] or ""),
                "symbol": str(newest[6] or ""),
                "plan_type": str(newest[7]),
                "account": str(newest[8]),
            }
        )
    return events


def vesting_schedule(
    target: SqlTarget,
    owner: str = "",
    account: str = "",
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """Upcoming RSU vests and ESPP purchases with shares and estimated value."""
    as_of = as_of or date.today()
    try:
        accounts = scope_accounts(target, owner, account)
    except ScopeError:
        return _status_row("unknown: no accounts mapped to this owner")
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("vesting widget unavailable: %s", type(exc).__name__)
        return _status_row("unavailable: ownership mapping cannot be read")
    scope, params = _scope_sql(accounts)
    try:
        rows = target.query(
            "SELECT id, grant_fingerprint, event_type, event_date, quantity, status, "  # noqa: S608
            "symbol, plan_type, account_name, source_file_sha256, import_receipt_id "
            f"FROM {VESTS_TABLE} WHERE 1 = 1{scope}",
            params,
        )
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("vesting widget unavailable: %s", type(exc).__name__)
        return _status_row(
            "unavailable: stock-plan tables cannot be read "
            "(run migrate_fidelity_history on the live database)"
        )
    if not rows:
        return _status_row("unknown: no stock-plan import for this scope")
    horizon = as_of + timedelta(days=VEST_HORIZON_DAYS)
    upcoming = [
        e
        for e in _latest_events(rows)
        if e["event_date"] is not None
        and as_of < e["event_date"] <= horizon
        and e["status"] not in CANCELLED
    ]
    if not upcoming:
        return _status_row("none upcoming: the imported schedule has no future events")
    prices: dict[str, tuple[Decimal | None, date | None]] = {}
    out = []
    for event in sorted(upcoming, key=lambda e: (e["event_date"], e["symbol"])):
        symbol = event["symbol"]
        if symbol not in prices:
            try:
                prices[symbol] = _last_close(target, symbol, as_of)
            except Exception:  # pylint: disable=broad-except
                prices[symbol] = (None, None)
        price, price_date = prices[symbol]
        shares = event["quantity"]
        if shares is None:
            value_status = "shares unknown"
        elif price is None:
            value_status = "price unavailable"
        elif price_date and (as_of - price_date).days > PRICE_STALE_DAYS:
            value_status = f"stale price ({price_date.isoformat()})"
        else:
            value_status = "estimated at last close"
        est = (
            float((shares * price).quantize(Decimal("0.01")))
            if shares is not None and price is not None
            else None
        )
        out.append(
            {
                "event_date": event["event_date"].isoformat(),
                "plan": event["plan_type"],
                "event": (
                    "ESPP purchase"
                    if event["event_type"] == "espp_purchase"
                    else "Vest"
                ),
                "symbol": symbol or None,
                "shares": float(shares) if shares is not None else None,
                "last_close": float(price) if price is not None else None,
                "price_date": price_date.isoformat() if price_date else None,
                "est_value": est,
                "value_status": value_status,
                "status": event["status"] or "scheduled",
                "account": event["account"],
            }
        )
    LOG.info("vesting widget: %d upcoming events", len(out))
    return out
