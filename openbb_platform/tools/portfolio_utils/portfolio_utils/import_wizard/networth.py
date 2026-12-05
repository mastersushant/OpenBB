"""Net worth and balance register (#1496, AC-05).

Backs ``adv_ov_kpis`` (``/advisor/networth/kpis``) and ``adv_ov_networth``
(``/advisor/networth/history``). Everything is computed from published data;
no table is added:

* **Fidelity**: market value per account = ``SUM(current_value)`` of the
  account's latest ``Portfolio_Positions`` snapshot on or before the date
  (the latest snapshot PER ACCOUNT, never one global ``MAX``).
* **BofA deposit accounts**: the end-of-day ``running_balance`` of the last
  ``bank_transactions`` day on or before the date.
* **BofA cards** carry no running balance: a statement balance from
  ``manual_balances`` with the card's label is the anchor, rolled forward
  (and back) by the imported card transactions. No anchor -> unknown.
* **Owner manual balances** (AC-02 store, kind ``manual_balance``): dated
  assets/liabilities and mortgage terms amortised with
  :class:`portfolio_utils.mortgage_amortization.MortgageCalculator`.
* **The account register** (AC-01 / AC-02 ``account`` items): which accounts
  count, and which are liabilities.

States never collapse: ``fresh``; ``stale`` (carried forward: in the history
an account with no data inside the month keeps its last value, flagged; at
``as_of`` older than the account's cadence); ``unknown`` (no data yet, never
counted as 0); ``unavailable`` (its source could not be read). A real zero
balance stays ``0.0``. The savings rate needs cash flow (AC-06, #1497), not on
this branch, so it is reported ``unknown``.

Logs carry counts only. Labels leave through the shared masking helper.
"""

from __future__ import annotations

import calendar
import logging
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from portfolio_utils.mortgage_amortization import MortgageCalculator

from . import advisor_accounts, config_store
from .importers import BANK_TABLE, POSITIONS_TABLE
from .masking import mask_label

LOG = logging.getLogger("portfolio_utils.import_wizard")

FRESH, STALE = advisor_accounts.FRESH, advisor_accounts.STALE
UNKNOWN, UNAVAILABLE = advisor_accounts.UNKNOWN, advisor_accounts.UNAVAILABLE
EXCLUDED = "excluded"

SCOPES = ("all", "cash", "taxable", "retirement")
CASH_TYPES = frozenset({"checking", "savings", "credit_card", "cash", "money_market"})
LIQUID_TYPES = frozenset({"checking", "savings", "cash", "money_market"})
INVESTED_TYPES = frozenset({"brokerage", "retirement", "hsa", "espp"})
RETIREMENT_TAX = frozenset({"tax_deferred", "tax_free", "hsa"})
MANUAL_CADENCE_DAYS = 366
MAX_MONTHS = 60
CENT = Decimal("0.01")


@dataclass
class Line:  # pylint: disable=too-many-instance-attributes
    """One account or manual entry valued at a date (``value`` is a magnitude)."""

    label: str
    source: str
    kind: str
    is_liability: bool
    tax_type: str = ""
    liquid: bool = False
    invested: bool = False
    in_net_worth: bool = True
    value: float | None = None
    status: str = UNKNOWN
    data_date: str = ""

    @property
    def signed(self) -> float | None:
        """Contribution to net worth (liabilities negative); None when unknown."""
        if self.value is None:
            return None
        return -self.value if self.is_liability else self.value


@dataclass
class NetWorth:  # pylint: disable=too-many-instance-attributes
    """Totals for one date and scope, with the lines behind them."""

    as_of: date
    scope: str
    lines: list[Line] = field(default_factory=list)
    status: str = UNKNOWN
    net_worth: float | None = None
    liquid_cash: float | None = None
    invested: float | None = None
    liabilities: float | None = None
    # per sub-total: "ok", "partial", "unknown" or "unavailable"
    parts: dict[str, str] = field(default_factory=dict)

    def count(self, status: str) -> int:
        """Lines counted in net worth with this status."""
        return sum(1 for x in self.lines if x.in_net_worth and x.status == status)

    @property
    def stale(self) -> int:
        """Lines carried forward."""
        return self.count(STALE)

    @property
    def unknown(self) -> int:
        """Lines with no data yet (not zero)."""
        return self.count(UNKNOWN)


@dataclass
class _Sources:
    """Published facts, read once per request (``None``: unreadable)."""

    positions: dict[str, list[tuple[str, Decimal]]] | None
    bank: dict[str, list[tuple[str, Decimal, Decimal | None]]] | None


def public_label(label: str) -> str:
    """Return the label as it may leave this module (at most the last 4 digits)."""
    return mask_label(label)


def _dec(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _read(target: Any, sql: str, params: tuple = ()) -> list[tuple] | None:
    try:
        return target.read_rows(sql, params)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("networth: source unreadable (%s)", type(exc).__name__)
        return None


def _load_sources(target: Any, until: date) -> _Sources:
    end = f"{until.isoformat()} 23:59:59"
    pos_rows = _read(
        target,
        f"SELECT account_name, snapshot_date, SUM(current_value) "  # noqa: S608
        f"FROM {POSITIONS_TABLE} WHERE snapshot_date <= %s "
        "GROUP BY account_name, snapshot_date ORDER BY snapshot_date",
        (end,),
    )
    positions: dict[str, list[tuple[str, Decimal]]] | None = None
    if pos_rows is not None:
        by_day: dict[str, dict[str, Decimal]] = {}
        for name, when, total in pos_rows:
            value = _dec(total)
            if value is not None and when:
                # a later snapshot time on the same day replaces the earlier
                by_day.setdefault(str(name), {})[str(when)[:10]] = value
        positions = {k: sorted(v.items()) for k, v in by_day.items()}
    bank_rows = _read(
        target,
        f"SELECT account_name, posted_date, amount, running_balance "  # noqa: S608
        f"FROM {BANK_TABLE} ORDER BY account_name, posted_date, "
        "import_receipt_id, source_line",
    )
    bank: dict[str, list[tuple[str, Decimal, Decimal | None]]] | None = None
    if bank_rows is not None:
        bank = {}
        for name, posted, amount, balance in bank_rows:
            value = _dec(amount)
            if value is not None and posted:
                bank.setdefault(str(name), []).append(
                    (str(posted)[:10], value, _dec(balance))
                )
    return _Sources(positions, bank)


def _end_of_day(rows: list[tuple[str, Decimal, Decimal | None]]) -> Decimal | None:
    """End-of-day running balance, whatever order the export listed the day in.

    Each row's balance is the previous balance plus its amount; the closing row
    is the one whose balance no other row starts from. Ambiguous days fall back
    to the last row in file order.
    """
    with_bal = [(amt, bal) for _d, amt, bal in rows if bal is not None]
    if not with_bal:
        return None
    starts = [bal - amt for amt, bal in with_bal]
    closing = [
        bal
        for i, (_amt, bal) in enumerate(with_bal)
        if bal not in starts[:i] + starts[i + 1 :]
    ]
    return closing[0] if len(closing) == 1 else with_bal[-1][1]


def _status(day: str, at: date, cadence: int, month_start: date | None) -> str:
    seen = date.fromisoformat(day)
    if month_start is not None:
        return FRESH if seen >= month_start else STALE
    return FRESH if (at - seen).days <= cadence else STALE


def _money(value: Decimal) -> float:
    return float(value.quantize(CENT))


def _deposit(
    line: Line, rows: list, at: date, cadence: int, start: date | None
) -> None:
    day = at.isoformat()
    seen = [r for r in rows if r[0] <= day and r[2] is not None]
    if not seen:
        return
    last = seen[-1][0]
    balance = _end_of_day([r for r in seen if r[0] == last])
    if balance is None:
        return
    line.value, line.data_date = _money(balance), last
    line.status = _status(last, at, cadence, start)


def _card(
    line: Line, rows: list, anchor: dict | None, at: date, start: date | None
) -> None:
    """Owed amount: the anchor rolled by card transactions (purchases negative)."""
    if not anchor:
        return
    day, anchor_day = at.isoformat(), str(anchor["balance_date"])
    owed = Decimal(str(anchor["balance"]))
    if day >= anchor_day:
        owed -= sum((amt for d, amt, _b in rows if anchor_day < d <= day), Decimal(0))
    else:
        owed += sum((amt for d, amt, _b in rows if day < d <= anchor_day), Decimal(0))
    dates = [d for d, _a, _b in rows if d <= day] + (
        [anchor_day] if anchor_day <= day else []
    )
    if not dates:
        return
    line.value, line.data_date = _money(owed), max(dates)
    cadence = int(anchor.get("cadence_days", 31))
    line.status = _status(line.data_date, at, cadence, start)


def _mortgage_owed(entry: dict[str, Any], at: date) -> float:
    calc = MortgageCalculator(
        loan_amount=float(entry["loan_amount"]),
        annual_rate_pct=float(entry["annual_rate_pct"]),
        term_years=int(entry["term_years"]),
        extra_monthly=float(entry.get("extra_monthly", 0.0)),
    )
    first = date.fromisoformat(str(entry["first_payment_date"]))
    if at < first:
        return round(float(entry["loan_amount"]), 2)
    paid = (at.year - first.year) * 12 + at.month - first.month + 1
    if at.day < first.day:
        paid -= 1
    schedule = calc.schedule()
    if paid >= len(schedule):
        return 0.0
    return (
        float(schedule.iloc[paid - 1]["Balance"])
        if paid > 0
        else float(entry["loan_amount"])
    )


def _manual(
    line: Line, entry: dict[str, Any], at: date, start: date | None = None
) -> None:
    if "loan_amount" in entry:
        line.value = _mortgage_owed(entry, at)
        line.status, line.data_date = FRESH, at.isoformat()
        return
    day = str(entry.get("balance_date", ""))
    if not day or day > at.isoformat():
        return
    line.value, line.data_date = round(float(entry["balance"]), 2), day
    cadence = int(entry.get("cadence_days", MANUAL_CADENCE_DAYS))
    # in the history a value dated before the month is carried forward: stale
    line.status = _status(day, at, cadence, start)


def _household(target: Any, wanted: str) -> str:
    try:
        known = config_store.households(target)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.info("networth: config store unreadable (%s)", type(exc).__name__)
        return ""
    if wanted in known:
        return wanted
    return known[0] if len(known) == 1 else ""


def _manual_entries(target: Any, household: str, at: date) -> list[dict[str, Any]]:
    if not household:
        return []
    try:
        items = config_store.items_in_force(
            target, household, at.isoformat(), "manual_balance"
        )
    except Exception as exc:  # pylint: disable=broad-except
        LOG.info("networth: manual balances unreadable (%s)", type(exc).__name__)
        return []
    return [i["payload"] for i in items]


def _in_scope(line: Line, scope: str) -> bool:
    if scope == "cash":
        return line.kind in CASH_TYPES or line.liquid
    if scope == "taxable":
        return line.tax_type == "taxable"
    if scope == "retirement":
        return line.tax_type in RETIREMENT_TAX or line.kind in ("retirement", "hsa")
    return True


def _register_line(  # pylint: disable=too-many-arguments
    row: tuple,
    src: _Sources,
    manual: dict[str, dict[str, Any]],
    at: date,
    start: date | None,
) -> Line:
    label, inst, kind, tax, _role, liab, in_nw, cadence = row
    label, kind = str(label), str(kind)
    is_liability = bool(liab) or kind in advisor_accounts.LIABILITY_TYPES
    line = Line(
        label=label,
        source="register",
        kind=kind,
        is_liability=is_liability,
        tax_type=str(tax),
        liquid=kind in LIQUID_TYPES and not is_liability,
        invested=kind in INVESTED_TYPES and not is_liability,
        in_net_worth=bool(in_nw),
    )
    entry = manual.pop(label, None)
    positions = (src.positions or {}).get(label)
    bank = (src.bank or {}).get(label)
    if positions:
        line.source = "fidelity"
        day = at.isoformat()
        seen = [p for p in positions if p[0] <= day]
        if seen:
            last, value = seen[-1]
            line.value, line.data_date = _money(value), last
            line.status = _status(last, at, int(cadence), start)
            line.invested = not is_liability
    elif bank and is_liability:
        line.source = "bank"
        _card(line, bank, entry if entry and "balance" in entry else None, at, start)
    elif bank:
        line.source = "bank"
        _deposit(line, bank, at, int(cadence), start)
    elif entry:
        line.source = "manual"
        _manual(line, entry, at, start)
    else:
        expect_positions = str(inst) == "fidelity" or kind in INVESTED_TYPES
        failed = src.positions is None if expect_positions else src.bank is None
        if failed:
            line.status = UNAVAILABLE
    return line


def _lines(target: Any, at: date, household: str, src: _Sources, start: date | None):
    rows = advisor_accounts.register_rows(target, at, household)
    manual = {str(e["label"]): e for e in _manual_entries(target, household, at)}
    lines = [_register_line(r, src, manual, at, start) for r in rows or []]
    for label, entry in manual.items():
        kind = str(entry.get("type", "other"))
        line = Line(
            label=label,
            source="manual",
            kind=kind,
            is_liability=entry["category"] == "liability",
            tax_type=str(entry.get("tax_type", "")),
            liquid=bool(entry.get("liquid", False)),
            invested=bool(entry.get("invested", kind in INVESTED_TYPES)),
            in_net_worth=bool(entry.get("in_net_worth", True)),
        )
        _manual(line, entry, at, start)
        lines.append(line)
    return lines, rows is not None


def _total(lines: list[Line], keep: Any) -> tuple[float | None, str]:
    """Sub-total over the counted lines that ``keep`` selects, with its status.

    No matching line is a true empty sum (0.0). Matching lines that are all
    unknown give None, never 0; some unknown give a ``partial`` total.
    """
    matching = [x for x in lines if keep(x)]
    known = [x.value for x in matching if x.value is not None]
    if not known and matching:
        down = any(x.status == UNAVAILABLE for x in matching)
        return None, UNAVAILABLE if down else UNKNOWN
    status = "ok" if len(known) == len(matching) else "partial"
    return round(sum(known), 2), status


def _summarise(result: NetWorth, register_ok: bool) -> NetWorth:
    counted = [x for x in result.lines if x.in_net_worth]
    for x in result.lines:
        if not x.in_net_worth:
            x.status = EXCLUDED
    known = [x for x in counted if x.value is not None]
    if not known:
        missing = not register_ok or any(x.status == UNAVAILABLE for x in counted)
        result.status = UNAVAILABLE if missing else UNKNOWN
        return result
    result.status = "ok" if len(known) == len(counted) else "partial"
    result.net_worth = round(sum(x.signed or 0.0 for x in known), 2)
    result.liquid_cash, result.parts["liquid_cash"] = _total(
        counted, lambda x: x.liquid and not x.is_liability
    )
    result.invested, result.parts["invested"] = _total(
        counted, lambda x: x.invested and not x.is_liability
    )
    result.liabilities, result.parts["liabilities"] = _total(
        counted, lambda x: x.is_liability
    )
    return result


def _compute(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    target: Any,
    at: date,
    household: str,
    scope: str,
    src: _Sources,
    month_start: date | None = None,
) -> NetWorth:
    lines, register_ok = _lines(target, at, household, src, month_start)
    kept = [x for x in lines if _in_scope(x, scope)]
    return _summarise(NetWorth(as_of=at, scope=scope, lines=kept), register_ok)


def _check_scope(scope: str) -> str:
    scope = (scope or "all").strip()
    if scope not in SCOPES:
        raise ValueError(f"account_scope must be one of {', '.join(SCOPES)}")
    return scope


def _log(results: list[NetWorth]) -> None:
    last = results[-1]
    LOG.info(
        "networth: %d date(s), %d line(s), %d stale, %d unknown, %d unavailable",
        len(results),
        len(last.lines),
        last.stale,
        last.unknown,
        last.count(UNAVAILABLE),
    )


def compute(
    target: Any, as_of: date, household: str = "", scope: str = "all"
) -> NetWorth:
    """Net worth at ``as_of`` (stale = older than each account's cadence)."""
    scope = _check_scope(scope)
    hh = _household(target, household)
    result = _compute(target, as_of, hh, scope, _load_sources(target, as_of))
    _log([result])
    return result


def month_ends(as_of: date, months: int) -> list[date]:
    """Return the last ``months`` month-ends up to ``as_of`` (the last is ``as_of``)."""
    out = []
    year, month = as_of.year, as_of.month
    for _ in range(months):
        last = date(year, month, calendar.monthrange(year, month)[1])
        out.append(min(last, as_of))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return out[::-1]


def history(
    target: Any,
    as_of: date,
    months: int = 12,
    household: str = "",
    scope: str = "all",
) -> list[NetWorth]:
    """Month-end net worth; a month with no data for an account is carried forward."""
    if not 1 <= months <= MAX_MONTHS:
        raise ValueError(f"months must be 1-{MAX_MONTHS}")
    scope = _check_scope(scope)
    hh = _household(target, household)
    src = _load_sources(target, as_of)
    results = [
        _compute(target, end, hh, scope, src, end.replace(day=1))
        for end in month_ends(as_of, months)
    ]
    _log(results)
    return results


# -- presentation -----------------------------------------------------------------
def coverage_rows(lines: list[Line]) -> list[dict[str, Any]]:
    """Which accounts are included, stale, unknown or excluded (labels masked)."""
    return [
        {
            "account": public_label(x.label),
            "source": x.source,
            "status": x.status,
            "data_as_of": x.data_date or None,
            "liability": x.is_liability,
        }
        for x in lines
    ]


def _coverage_text(result: NetWorth) -> str:
    counted = [x for x in result.lines if x.in_net_worth]
    known = sum(1 for x in counted if x.value is not None)
    text = f"{known} of {len(counted)} accounts"
    for status in (STALE, UNKNOWN, UNAVAILABLE):
        if result.count(status):
            text += f" · {result.count(status)} {status}"
    return text


def kpi_cards(result: NetWorth) -> list[dict[str, Any]]:
    """Metric cards; unknown and unavailable stay words, never 0."""
    meta = {
        "as_of": result.as_of.isoformat(),
        "status": result.status,
        "scope": result.scope,
        "coverage": coverage_rows(result.lines),
    }
    fallback = result.status if result.net_worth is None else None
    summary = _coverage_text(result) if result.lines else "no accounts configured"

    def card(
        label: str, value: float | None, delta: str, part: str = ""
    ) -> dict[str, Any]:
        status = result.parts.get(part, result.status) if part else result.status
        shown: Any = fallback or (status if value is None else value)
        if not fallback and status == "partial":
            label += " (partial)"
        return {"label": label, "value": shown, "delta": delta, **meta}

    return [
        card("Net worth", result.net_worth, summary),
        card(
            "Liquid cash", result.liquid_cash, "checking, savings, cash", "liquid_cash"
        ),
        card("Invested", result.invested, "brokerage and retirement", "invested"),
        card(
            "Liabilities",
            result.liabilities,
            "owed (cards, loans, mortgage)",
            "liabilities",
        ),
        {
            "label": "Savings rate (12m)",
            "value": UNKNOWN,
            "delta": "needs cash flow (AC-06)",
            **meta,
        },
    ]


def _point_text(result: NetWorth) -> str:
    if result.net_worth is None:
        return result.status
    return _coverage_text(result)


def history_figure(results: list[NetWorth]) -> dict[str, Any]:
    """Build the month-end net worth chart; stale/unknown months are labelled."""
    colors = ["#d9822b" if r.stale or r.status != "ok" else "#2f6fde" for r in results]
    trace = {
        "type": "scatter",
        "mode": "lines+markers",
        "name": "Net worth",
        "x": [r.as_of.isoformat() for r in results],
        "y": [r.net_worth for r in results],
        "text": [_point_text(r) for r in results],
        "hovertemplate": "%{x}: %{y:$,.2f}<br>%{text}<extra></extra>",
        "marker": {"color": colors},
        "connectgaps": False,
    }
    scope = results[-1].scope if results else "all"
    return {
        "data": [trace],
        "layout": {
            "title": {"text": f"Net worth (month-end, USD) · scope: {scope}"},
            "yaxis": {"tickprefix": "$"},
            "margin": {"l": 60, "r": 20, "t": 40, "b": 40},
            "paper_bgcolor": "rgba(0,0,0,0)",
            "plot_bgcolor": "rgba(0,0,0,0)",
        },
    }
