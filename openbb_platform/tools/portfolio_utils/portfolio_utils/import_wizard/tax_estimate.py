"""Tax year status, rough estimate and contributions (#1505, AC-14 of #1487).

Six Personal Financial Advisor widgets, served by the import-wizard backend
behind its bearer-token gate (``GET /advisor/tax/<route>``):

* ``adv_tax_kpis`` (``status``): tax year and tables, estimated federal and
  state tax, paid year to date, estimated balance and the missing-input count.
* ``adv_tax_compare`` (``compare``): the prior year's filed summary vs the
  current-year estimate, line by line. No scenario engine yet: the scenario
  column is always empty and says so.
* ``adv_tax_missing`` (``missing``): the inputs that keep the estimate from
  being complete.
* ``adv_tax_brackets`` (``brackets``): ordinary taxable income per bracket
  and the marginal rate.
* ``adv_tax_payments`` (``payments``): withholding and estimated payments.
* ``adv_tax_contrib`` (``contributions``): contribution room per member and
  plan against the year's limits.

The estimate is a **rough estimate, not tax or filing advice**: a simple,
deterministic federal computation (wages, interest, dividends, realized
gains, other income, adjustments, the standard deduction, the ordinary
brackets and the 0/15/20% rates for qualified dividends and long-term gains,
with the capital-loss limit). It leaves out AMT, the net investment income
tax (a missing-input row warns when AGI is over the threshold), the
additional Medicare tax, credits, itemized deductions, the QBI deduction and
the age/blindness deductions (65+/blind additional standard deduction, OBBBA
senior deduction), which are listed as missing because no age input exists.
Inputs are year to date and are never annualised: before 31 December the
estimate is "tax on YTD income (not annualised)" and at most ``partial``.
The safe-harbor payment target (IRC sec. 6654(d)(1)) needs the prior year's
``filed_federal_tax`` and ``filed_agi``. State tax is computed only where
``tax_tables`` has a table: a state without an individual income tax is 0,
any other state is ``unavailable``.

Sources:

* Owner inputs (#1493 store): ``tax_input`` items (numeric fields for the
  year, ``filed_*`` fields for the prior year), ``tax_profile`` (filing
  status, state) and ``tax_contribution`` items. Templates live under
  ``deploy/docker/advisor-templates/`` (``tax_inputs.yaml``,
  ``tax_inputs.csv``).
* Realized gains (#1495 ``realized_lots``) through ``tax_lots``. Interest
  and dividends not entered by the owner fall back to the imported activity
  (taxable accounts, year to date), labelled partial.
* Brackets and limits: ``tax_tables`` (versioned, cited, per year).

States, never a made-up 0: ``ok``, ``zero``, ``partial`` (computed with an
assumption the row names), ``stale`` (owner configuration past its review
interval), ``incomplete`` (a required input is missing: no amount),
``unknown`` (not entered) and ``unavailable`` (no table for the year, or the
store cannot be read). Logs carry states and counts only.
"""

# pylint: disable=too-many-lines

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from . import tax_lots, tax_tables
from .advisor_reads import (
    ScopeError,
    _dec as as_dec,
    scope_accounts,
)  # pylint: disable=protected-access
from .importers import ACTIVITY_TABLE
from .masking import mask_label

LOG = logging.getLogger("portfolio_utils.import_wizard")

ROUTES = ("status", "compare", "missing", "brackets", "payments", "contributions")
WIDGET_ROUTES = {
    "adv_tax_kpis": "status",
    "adv_tax_compare": "compare",
    "adv_tax_missing": "missing",
    "adv_tax_brackets": "brackets",
    "adv_tax_payments": "payments",
    "adv_tax_contrib": "contributions",
}
DISCLAIMER = "Rough estimate, not tax or filing advice"
LABELS = {
    "year": "Tax year",
    "federal": "Est. federal tax",
    "state": "Est. state tax",
    "paid": "Paid YTD",
    "balance": "Est. balance due",
    "missing": "Missing inputs",
}
# tax_input fields (the year's values). Required ones make the estimate
# "incomplete" when missing; optional ones make it "partial".
REQUIRED_FIELDS = ("wages", "taxable_interest", "ordinary_dividends")
OPTIONAL_FIELDS = ("qualified_dividends", "other_income", "adjustments")
QUARTERS = ("q1", "q2", "q3", "q4")
PAYMENT_FIELDS = (
    ("federal_withholding", "Federal withholding", "federal"),
    ("state_withholding", "State withholding", "state"),
    *(
        (f"estimated_{j}_{q}", f"{j.title()} estimated {q.upper()}", j)
        for j in ("federal", "state")
        for q in QUARTERS
    ),
)
FIELD_LABELS = {
    "wages": "W-2 wages (box 1, YTD)",
    "taxable_interest": "Taxable interest (1099-INT)",
    "ordinary_dividends": "Ordinary dividends (1099-DIV 1a)",
    "qualified_dividends": "Qualified dividends (1099-DIV 1b)",
    "other_income": "Other taxable income",
    "adjustments": "Adjustments to income",
}
# Compare lines: (label, estimate key, filed tax_input field of the prior year).
COMPARE_LINES = (
    ("Wages (W-2)", "wages", "filed_wages"),
    ("Taxable interest", "taxable_interest", "filed_taxable_interest"),
    ("Ordinary dividends", "ordinary_dividends", "filed_ordinary_dividends"),
    ("Qualified dividends", "qualified_dividends", "filed_qualified_dividends"),
    ("Net short-term gains", "st_gains", "filed_st_gains"),
    ("Net long-term gains", "lt_gains", "filed_lt_gains"),
    ("Other income", "other_income", "filed_other_income"),
    ("Adjustments", "adjustments", "filed_adjustments"),
    ("Adjusted gross income", "agi", "filed_agi"),
    ("Standard deduction", "deduction", "filed_deduction"),
    ("Taxable income", "taxable", "filed_taxable_income"),
    ("Federal tax", "federal", "filed_federal_tax"),
    ("State tax", "state", "filed_state_tax"),
    ("Payments", "paid", "filed_payments"),
)
KNOWN_FIELDS = frozenset(
    {*REQUIRED_FIELDS, *OPTIONAL_FIELDS, *(f for f, _, _ in PAYMENT_FIELDS)}
    | {f for _, _, f in COMPARE_LINES}
    | {tax_lots.BUDGET_FIELD}
)
PLAN_LABELS = {
    "401k_deferral": "401(k)/403(b) deferral",
    "ira": "IRA (traditional + Roth)",
    "hsa": "HSA",
}
FIFTY_PLUS = ("50_54", "55_59", "60_63", "64_plus")
FIFTY_FIVE_PLUS = ("55_59", "60_63", "64_plus")
CENT = Decimal("0.01")
STORE_DOWN = "owner configuration store cannot be read"
YTD_NOTE = "tax on YTD income (not annualised)"
EXCLUDES = (
    "excludes AMT, NIIT, credits, itemized deductions, the 65+/blind additional "
    "standard deduction and the OBBBA senior deduction"
)
# Worst first: the estimate's status is the worst of its parts.
SEVERITY = ("unavailable", "incomplete", "stale", "partial", "ok")


def _worst(*states: str) -> str:
    present = [s for s in SEVERITY if s in states]
    return present[0] if present else "ok"


def _num(value: Decimal | None) -> float | None:
    return None if value is None else float(value.quantize(CENT, ROUND_HALF_UP))


def _money(value: Decimal | None) -> str | None:
    if value is None:
        return None
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@dataclass
class Inputs:  # pylint: disable=too-many-instance-attributes
    """Owner tax inputs in force at the as-of date."""

    year: int
    status: str = "unknown"  # ok | stale | unknown | unavailable
    values: dict[str, Decimal] = field(default_factory=dict)
    prior: dict[str, Decimal] = field(default_factory=dict)
    profile: dict[str, Any] | None = None
    contributions: list[dict[str, Any]] = field(default_factory=list)
    unrecognised: list[str] = field(default_factory=list)


def load_inputs(target: Any, household: str, as_of: date) -> Inputs:
    """Tax inputs, profile and contributions for ``as_of.year`` (and filed Y-1)."""
    inp = Inputs(year=as_of.year)
    try:
        version, items = tax_lots.config_in_force(target, household, as_of)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("tax: owner config unavailable: %s", type(exc).__name__)
        inp.status = "unavailable"
        return inp
    inp.status = tax_lots.config_status(version, as_of)
    for item in items:
        p = item["payload"]
        kind = item["kind"]
        if kind == "tax_input" and p["year"] in (inp.year, inp.year - 1):
            name = str(p["field"])
            if name not in KNOWN_FIELDS:
                inp.unrecognised.append(name)
                continue
            dest = inp.values if p["year"] == inp.year else inp.prior
            dest[name] = Decimal(str(p["value"]))
        elif kind == "tax_profile" and p["year"] == inp.year:
            inp.profile = p
        elif kind == "tax_contribution" and p["year"] == inp.year:
            inp.contributions.append(p)
    return inp


def _activity_income(
    target: Any, accounts: list[str] | None, as_of: date, cfg: Any
) -> dict[str, Decimal] | None:
    """YTD interest and dividends from imported activity (taxable accounts).

    None when no activity is imported for the year in scope (unknown).
    """
    where, params = tax_lots._scope(accounts)  # pylint: disable=protected-access
    start = date(as_of.year, 1, 1).isoformat()
    rows = target.query(
        "SELECT action, amount, account_type, account_name "  # noqa: S608  # nosec B608 - constant identifiers
        f"FROM {ACTIVITY_TABLE} WHERE trade_date >= %s AND trade_date <= %s{where}",
        (start, as_of.isoformat(), *params),
    )
    if not rows:
        return None
    out = {"taxable_interest": Decimal(0), "ordinary_dividends": Decimal(0)}
    for action, amount, acct_type, acct in rows:
        if not tax_lots._is_taxable(  # pylint: disable=protected-access
            acct_type, acct, cfg
        ):
            continue
        key = {"interest": "taxable_interest", "dividend": "ordinary_dividends"}.get(
            str(action or "")
        )
        value = as_dec(amount)
        if key and value is not None:
            out[key] += value
    return out


# ---------------------------------------------------------------------------
# Estimate
# ---------------------------------------------------------------------------


@dataclass
class Estimate:  # pylint: disable=too-many-instance-attributes
    """The year's rough estimate, its lines and what is missing."""

    year: int
    status: str = "incomplete"
    lines: dict[str, Decimal | None] = field(default_factory=dict)
    line_status: dict[str, str] = field(default_factory=dict)
    basis: dict[str, str] = field(default_factory=dict)
    missing: list[dict[str, str]] = field(default_factory=list)
    table: tax_tables.FederalYear | None = None
    filing: str | None = None
    ordinary_taxable: Decimal | None = None
    state_status: str = "unknown"
    state_note: str = ""
    inputs: Inputs | None = None
    ytd: bool = False
    safe_harbor: Decimal | None = None
    safe_harbor_status: str = "unknown"
    safe_harbor_basis: str = ""

    def need(self, name: str, effect: str, fix: str, state: str) -> None:
        """Record one missing input."""
        self.missing.append(
            {"input": name, "effect": effect, "fix": fix, "status": state}
        )


def _bracket_tax(
    amount: Decimal, table: tuple[tuple[Decimal | None, Decimal], ...]
) -> Decimal:
    tax, lower = Decimal(0), Decimal(0)
    for upper, rate in table:
        top = amount if upper is None else min(amount, upper)
        if top > lower:
            tax += (top - lower) * rate
        if upper is None or amount <= upper:
            break
        lower = upper
    return tax


def federal_tax(  # pylint: disable=too-many-locals
    table: tax_tables.FederalYear, filing: str, lines: dict[str, Decimal]
) -> dict[str, Decimal]:
    """Deterministic federal estimate; ``lines`` holds every income input."""
    key = tax_tables.TABLE_STATUS[filing]
    st, lt = lines["st_gains"], lines["lt_gains"]
    net = st + lt
    if net >= 0:
        pref_gain = max(Decimal(0), min(lt, net))
        capital = net
    else:
        limit = tax_tables.CAPITAL_LOSS_LIMIT.get(
            key, tax_tables.CAPITAL_LOSS_LIMIT_DEFAULT
        )
        pref_gain, capital = Decimal(0), -min(-net, limit)
    qualified = min(lines["qualified_dividends"], lines["ordinary_dividends"])
    agi = (
        lines["wages"]
        + lines["taxable_interest"]
        + lines["ordinary_dividends"]
        + lines["other_income"]
        + capital
        - lines["adjustments"]
    )
    deduction = table.standard_deduction[key]
    taxable = max(Decimal(0), agi - deduction)
    pref = min(taxable, qualified + pref_gain)
    ordinary = taxable - pref
    rates = table.brackets[key]
    zero_max, fifteen_max = table.capital_gains[key]
    at_zero = max(Decimal(0), min(taxable, zero_max) - ordinary)
    at_fifteen = max(Decimal(0), min(taxable, fifteen_max) - max(ordinary, zero_max))
    at_twenty = max(Decimal(0), pref - at_zero - at_fifteen)
    stacked = (
        _bracket_tax(ordinary, rates)
        + at_fifteen * Decimal("0.15")
        + at_twenty * Decimal("0.20")
    )
    tax = min(stacked, _bracket_tax(taxable, rates))
    return {
        "agi": agi,
        "deduction": deduction,
        "taxable": taxable,
        "ordinary_taxable": ordinary,
        "federal": tax.quantize(CENT, ROUND_HALF_UP),
    }


def _gains(  # pylint: disable=too-many-arguments
    est: Estimate, target: Any, *, owner: str, account: str, as_of: date, household: str
) -> tuple[list[str] | None, Any]:
    """Fill ST/LT realized gains (taxable accounts, YTD) into ``est``."""
    cfg = tax_lots.load_config(target, household, as_of)
    try:
        accounts = scope_accounts(target, owner, account)
        cards = tax_lots._realized(  # pylint: disable=protected-access
            target, accounts, as_of, cfg
        )
    except ScopeError:
        accounts, cards = None, []
        est.need(
            "Realized gains YTD",
            "estimate incomplete",
            "Map accounts to this owner (Document Import)",
            "unknown",
        )
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("tax: realized gains unavailable: %s", type(exc).__name__)
        accounts, cards = None, []
        est.need(
            "Realized gains YTD",
            "estimate incomplete",
            "Realized gain/loss tables cannot be read",
            "unavailable",
        )
    for key, card in zip(("st_gains", "lt_gains"), cards):
        amount = card["amount"]
        est.lines[key] = None if amount is None else Decimal(str(amount))
        est.line_status[key] = card["status"]
        est.basis[key] = "imported realized gain/loss (taxable accounts)"
        if amount is None:
            est.need(
                card["label"],
                "estimate incomplete",
                str(card["note"]),
                card["status"],
            )
    return accounts, cfg


def _income_inputs(
    est: Estimate,
    inp: Inputs,
    fallback: dict[str, Decimal] | None,
) -> None:
    for name in REQUIRED_FIELDS + OPTIONAL_FIELDS:
        label = FIELD_LABELS[name]
        if name in inp.values:
            value = inp.values[name]
            est.lines[name] = value
            est.line_status[name] = "zero" if value == 0 else "ok"
            est.basis[name] = "owner tax_inputs"
        elif fallback is not None and name in fallback:
            est.lines[name] = fallback[name]
            est.line_status[name] = "partial"
            est.basis[name] = "imported activity YTD (owner value not entered)"
            est.need(
                label,
                "taken from imported activity; estimate partial",
                f"Enter tax_inputs {name} for {inp.year}",
                "partial",
            )
        elif name in REQUIRED_FIELDS:
            est.lines[name] = None
            est.line_status[name] = "unknown"
            est.need(
                label,
                "estimate incomplete",
                f"Enter tax_inputs {name} for {inp.year}",
                "unknown",
            )
        else:
            est.lines[name] = None
            est.line_status[name] = "unknown"
            est.need(
                label,
                "not entered: estimate computed without it (partial)",
                f"Enter tax_inputs {name} for {inp.year} (0 if none)",
                "unknown",
            )


def _state(est: Estimate, inp: Inputs) -> None:
    profile = inp.profile
    if profile is None:
        est.lines["state"] = None
        est.state_status, est.state_note = "unknown", "state of residence not entered"
        return
    code = str(profile["state"])
    if code in tax_tables.NO_INCOME_TAX_STATES:
        est.lines["state"] = Decimal(0)
        est.state_status = "zero"
        est.state_note = tax_tables.NO_INCOME_TAX_SOURCE
    else:
        est.lines["state"] = None
        est.state_status = "unavailable"
        est.state_note = f"no {code} {inp.year} state table in code"
        est.need(
            f"{code} state tax table {inp.year}",
            "state estimate unavailable",
            "Add a cited state table to tax_tables",
            "unavailable",
        )
    est.basis["state"] = est.state_note


def estimate(  # pylint: disable=too-many-arguments
    target: Any, *, owner: str, account: str, as_of: date, household: str
) -> Estimate:
    """Build the year's estimate (statuses spelled out, never a made-up 0)."""
    inp = load_inputs(target, household, as_of)
    est = Estimate(year=inp.year, inputs=inp)
    est.table = tax_tables.federal(inp.year)
    if inp.status == "unavailable":
        est.need(
            "Owner configuration",
            "estimate unavailable",
            "The configuration store cannot be read",
            "unavailable",
        )
    if inp.profile is None:
        est.need(
            f"Filing status and state ({inp.year})",
            "estimate incomplete",
            "Add tax_profiles to the household configuration (tax_inputs.yaml)",
            "unknown",
        )
    else:
        est.filing = str(inp.profile["filing_status"])
    accounts, cfg = _gains(
        est, target, owner=owner, account=account, as_of=as_of, household=household
    )
    fallback = None
    if not {"taxable_interest", "ordinary_dividends"} <= set(inp.values):
        try:
            fallback = _activity_income(target, accounts, as_of, cfg)
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("tax: activity unavailable: %s", type(exc).__name__)
    _income_inputs(est, inp, fallback)
    for name in inp.unrecognised:
        est.need(
            f"Unrecognised tax input: {mask_label(name)}",
            "ignored",
            "Check the field name against the tax_inputs template",
            "unknown",
        )
    _state(est, inp)
    if est.table is None:
        est.need(
            f"Federal tables for {inp.year}",
            "estimate unavailable",
            "Add the year's cited table to tax_tables",
            "unavailable",
        )
    required = [*REQUIRED_FIELDS, "st_gains", "lt_gains"]
    incomplete = est.filing is None or any(est.lines.get(k) is None for k in required)
    parts = [inp.status if inp.status in ("stale",) else "ok"]
    parts += [est.line_status.get(k, "ok") for k in est.line_status]
    if any(est.lines.get(k) is None for k in OPTIONAL_FIELDS):
        parts.append("partial")
    # Inputs are year to date; full-year brackets on YTD income are not the
    # year's tax. Labelled partial before year-end, never annualised.
    est.ytd = as_of < date(inp.year, 12, 31)
    if est.ytd:
        parts.append("partial")
    if est.table is None or inp.status == "unavailable":
        est.status = "unavailable"
    elif incomplete:
        est.status = "incomplete"
    else:
        lines = {k: (v if v is not None else Decimal(0)) for k, v in est.lines.items()}
        out = federal_tax(est.table, str(est.filing), lines)
        est.ordinary_taxable = out.pop("ordinary_taxable")
        est.lines.update(out)
        for key in out:
            est.basis[key] = f"computed ({est.table.source})" + (
                f"; {YTD_NOTE}" if est.ytd else ""
            )
        est.status = _worst(*parts)
        _niit(est)
    _age_deductions(est)
    _safe_harbor(est, inp)
    LOG.info("tax: estimate %s, %d missing inputs", est.status, len(est.missing))
    return est


def _niit(est: Estimate) -> None:
    """Warn (not compute) when AGI is over the filing status's NIIT threshold."""
    agi = est.lines.get("agi")
    threshold = tax_tables.NIIT_THRESHOLD.get(str(est.filing))
    if agi is not None and threshold is not None and agi > threshold:
        est.need(
            "Net investment income tax (NIIT)",
            "NIIT may apply; not computed",
            f"AGI is over the {est.filing} threshold ({tax_tables.NIIT_SOURCE}); "
            "work out Form 8960 separately",
            "partial",
        )


def _age_deductions(est: Estimate) -> None:
    """List the age/blindness deductions: no age inputs exist, so never applied."""
    est.need(
        "65+/blind additional standard deduction",
        "not applied: age and blindness not entered (may overstate tax)",
        f"Check eligibility ({tax_tables.ADDITIONAL_DEDUCTION_SOURCE}); "
        "age inputs are not supported yet",
        "unknown",
    )
    if est.year in tax_tables.SENIOR_DEDUCTION_YEARS:
        est.need(
            "OBBBA senior deduction (age 65+, 2025-2028)",
            "not applied: ages not entered (may overstate tax)",
            f"Check eligibility ({tax_tables.SENIOR_DEDUCTION_SOURCE}); "
            "age inputs are not supported yet",
            "unknown",
        )


def _safe_harbor(est: Estimate, inp: Inputs) -> None:
    """Set the required annual payment (lesser of 90% current, 100/110% prior)."""
    prior_tax = inp.prior.get("filed_federal_tax")
    prior_agi = inp.prior.get("filed_agi")
    if prior_tax is None or prior_agi is None:
        est.safe_harbor_status = "unknown"
        est.safe_harbor_basis = "prior-year filed tax or AGI not entered"
        est.need(
            "Safe-harbor payment target",
            "unknown: needs the prior year's filed federal tax and AGI",
            f"Enter tax_inputs filed_federal_tax and filed_agi for {inp.year - 1}",
            "unknown",
        )
        return
    current = est.lines.get("federal")
    if est.status in ("incomplete", "unavailable") or current is None:
        est.safe_harbor_status = est.status
        est.safe_harbor_basis = "current-year estimate not available"
        return
    cutoff = (
        tax_tables.SAFE_HARBOR_AGI_MFS
        if est.filing == "mfs"
        else tax_tables.SAFE_HARBOR_AGI
    )
    high = prior_agi > cutoff
    pct = (
        tax_tables.SAFE_HARBOR_PRIOR_HIGH_AGI if high else tax_tables.SAFE_HARBOR_PRIOR
    )
    prior_part = prior_tax * pct
    current_part = current * tax_tables.SAFE_HARBOR_CURRENT
    est.safe_harbor = min(prior_part, current_part).quantize(CENT, ROUND_HALF_UP)
    est.safe_harbor_status = est.status
    est.safe_harbor_basis = (
        f"lesser of 90% of the {inp.year} estimate and {pct * 100:.0f}% of "
        f"{inp.year - 1} filed tax ({tax_tables.SAFE_HARBOR_SOURCE})"
        + (f"; {YTD_NOTE}" if est.ytd else "")
    )


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------


def _payment_rows(inp: Inputs) -> list[dict[str, Any]]:
    rows = []
    for name, label, jurisdiction in PAYMENT_FIELDS:
        value = inp.values.get(name)
        state = "unknown" if value is None else ("zero" if value == 0 else "ok")
        if value is not None and inp.status == "stale":
            state = "stale"
        source = (
            "owner tax_inputs"
            if value is not None
            else f"not entered (tax_inputs {name})"
        )
        if inp.status == "unavailable":
            state, source = "unavailable", STORE_DOWN
        rows.append(
            {
                "period": f"{inp.year} YTD" if "withholding" in name else label[-2:],
                "type": label,
                "jurisdiction": jurisdiction,
                "amount": _num(value),
                "status": state,
                "source": source,
            }
        )
    return rows


def _paid(inp: Inputs) -> tuple[Decimal | None, str]:
    known = [inp.values[f] for f, _, _ in PAYMENT_FIELDS if f in inp.values]
    if inp.status == "unavailable":
        return None, "unavailable"
    if not known:
        return None, "unknown"
    total = sum(known, Decimal(0))
    if len(known) < len(PAYMENT_FIELDS):
        return total, "partial"
    if inp.status == "stale":
        return total, "stale"
    return total, "ok" if total else "zero"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _metric(label: str, amount: Decimal | None, state: str, note: str) -> dict:
    return {
        "label": label,
        "value": _money(amount) if amount is not None else state,
        "delta": note,
        "amount": _num(amount),
        "status": state,
        "note": note,
    }


def status(target: Any, **kw: Any) -> list[dict[str, Any]]:
    """``adv_tax_kpis`` metric cards."""
    est = estimate(target, **kw)
    inp = est.inputs or Inputs(year=est.year)
    table_note = (
        f"{est.table.source}; tables {tax_tables.TABLE_VERSION}"
        if est.table
        else f"no federal table for {est.year}"
    )
    year = {
        "label": LABELS["year"],
        "value": f"{est.year} estimate · US federal"
        + (f" + {inp.profile['state']}" if inp.profile else ""),
        "delta": f"{DISCLAIMER}. {table_note}",
        "amount": None,
        "status": "ok" if est.table else "unavailable",
        "note": f"{DISCLAIMER}. {table_note}",
    }
    fed_amount = est.lines.get("federal") if est.status != "incomplete" else None
    if est.status == "unavailable":
        fed_amount = None
    fed = _metric(
        LABELS["federal"],
        fed_amount,
        est.status,
        f"{DISCLAIMER}; " + (f"{YTD_NOTE}; " if est.ytd else "") + EXCLUDES,
    )
    state = _metric(
        LABELS["state"], est.lines.get("state"), est.state_status, est.state_note
    )
    paid_amount, paid_status = _paid(inp)
    paid = _metric(
        LABELS["paid"], paid_amount, paid_status, "withholding + estimated payments"
    )
    balance_amount = None
    balance_status = _worst(est.status, paid_status)
    state_amount = est.lines.get("state")
    if None not in (fed_amount, state_amount, paid_amount):
        balance_amount = (
            Decimal(fed_amount or 0) + Decimal(state_amount or 0) - (paid_amount or 0)
        )
    if balance_amount is None:
        balance_status = (
            "unavailable"
            if "unavailable" in (est.status, est.state_status)
            else (
                "incomplete" if est.status != "ok" or paid_amount is None else "unknown"
            )
        )
    balance = _metric(
        LABELS["balance"],
        balance_amount,
        balance_status,
        f"estimated tax minus paid YTD. {DISCLAIMER}",
    )
    count = Decimal(len(est.missing))
    gaps = {
        "label": LABELS["missing"],
        "value": str(len(est.missing)),
        "delta": "see Missing Tax Inputs",
        "amount": float(count),
        "status": "zero" if not est.missing else "ok",
        "note": "inputs that keep the estimate from being complete",
    }
    return [year, fed, state, paid, balance, gaps]


def compare(target: Any, **kw: Any) -> list[dict[str, Any]]:
    """``adv_tax_compare`` rows: filed (Y-1) vs estimate (Y) vs scenario."""
    est = estimate(target, **kw)
    inp = est.inputs or Inputs(year=est.year)
    paid_amount, paid_status = _paid(inp)
    computed = est.status not in ("incomplete", "unavailable")
    rows = []
    for label, key, filed_key in COMPARE_LINES:
        if key == "paid":
            value, line_status = paid_amount, paid_status
        elif key in ("agi", "deduction", "taxable", "federal"):
            value = est.lines.get(key) if computed else None
            line_status = est.status
        elif key == "state":
            value, line_status = est.lines.get("state"), est.state_status
        else:
            value = est.lines.get(key)
            line_status = est.line_status.get(key, "unknown")
        filed = inp.prior.get(filed_key)
        rows.append(
            {
                "line": label,
                "filed": _num(filed),
                "estimate": _num(value),
                "scenario": None,
                "status": line_status,
                "basis": est.basis.get(key, "owner tax_inputs")
                + ("" if filed is not None else f"; filed: not entered ({filed_key})")
                + "; scenario: not modelled",
                "filed_year": est.year - 1,
                "estimate_year": est.year,
            }
        )
    rows.append(
        {
            "line": "Safe-harbor payment target",
            "filed": None,
            "estimate": _num(est.safe_harbor),
            "scenario": None,
            "status": est.safe_harbor_status,
            "basis": f"{est.safe_harbor_basis}; scenario: not modelled",
            "filed_year": est.year - 1,
            "estimate_year": est.year,
        }
    )
    return rows


def missing(target: Any, **kw: Any) -> list[dict[str, Any]]:
    """``adv_tax_missing`` rows (one ``zero`` row when nothing is missing)."""
    est = estimate(target, **kw)
    if not est.missing:
        return [
            {
                "input": "None",
                "effect": "estimate complete",
                "fix": "",
                "status": "zero",
            }
        ]
    return est.missing


def brackets(target: Any, **kw: Any) -> list[dict[str, Any]]:
    """``adv_tax_brackets`` rows: ordinary taxable income per bracket."""
    est = estimate(target, **kw)
    if est.table is None or est.filing is None:
        store_down = est.inputs is not None and est.inputs.status == "unavailable"
        state = "unavailable" if est.table is None or store_down else "unknown"
        if est.table is None:
            note = f"no federal table for {est.year}"
        else:
            note = STORE_DOWN if store_down else "filing status not entered"
        return [
            {
                "rate": None,
                "lower": None,
                "upper": None,
                "filled": None,
                "fill_pct": None,
                "marginal": False,
                "status": state,
                "source": note,
            }
        ]
    table_status = tax_tables.TABLE_STATUS[est.filing]
    ordinary = est.ordinary_taxable
    rows, lower = [], Decimal(0)
    for upper, rate in est.table.brackets[table_status]:
        filled = None
        pct = None
        marginal = False
        if ordinary is not None:
            top = ordinary if upper is None else min(ordinary, upper)
            filled = max(Decimal(0), top - lower)
            if upper is not None:
                pct = round(float(filled / (upper - lower)) * 100, 1)
            marginal = lower < ordinary and (upper is None or ordinary <= upper)
            marginal = marginal or (ordinary == 0 and lower == 0)
        rows.append(
            {
                "rate": f"{rate * 100:.0f}%",
                "lower": _num(lower),
                "upper": _num(upper),
                "filled": _num(filled),
                "fill_pct": pct,
                "marginal": marginal,
                "status": est.status if ordinary is not None else "incomplete",
                "source": est.table.source,
            }
        )
        if upper is None:
            break
        lower = upper
    return rows


def payments(target: Any, **kw: Any) -> list[dict[str, Any]]:
    """``adv_tax_payments`` rows; ``kw`` as for :func:`estimate`."""
    inp = load_inputs(target, kw["household"], kw["as_of"])
    rows = _payment_rows(inp)
    LOG.info("tax: %d payment rows", len(rows))
    return rows


def _limit(
    lim: tax_tables.LimitsYear, plan: str, band: str, coverage: str | None
) -> Decimal | None:
    if plan == "401k_deferral":
        if band == "60_63":
            return lim.deferral_401k + lim.catch_up_60_63
        return lim.deferral_401k + (lim.catch_up_50 if band in FIFTY_PLUS else 0)
    if plan == "ira":
        return lim.ira + (lim.ira_catch_up_50 if band in FIFTY_PLUS else 0)
    if coverage is None:
        return None
    base = lim.hsa_family if coverage == "family" else lim.hsa_self
    return base + (lim.hsa_catch_up_55 if band in FIFTY_FIVE_PLUS else 0)


def contributions(target: Any, **kw: Any) -> list[dict[str, Any]]:
    """``adv_tax_contrib`` rows: used vs the year's limit, per member and plan."""
    as_of: date = kw["as_of"]
    inp = load_inputs(target, kw["household"], as_of)
    lim = tax_tables.limits(as_of.year)
    if not inp.contributions:
        state = "unavailable" if inp.status == "unavailable" else "unknown"
        return [
            {
                "member": None,
                "plan": None,
                "used": None,
                "limit": None,
                "room": None,
                "status": state,
                "limit_basis": f"no tax_contributions entered for {as_of.year}",
            }
        ]
    rows = []
    # Family-coverage HSA: one family limit shared by every member on it
    # (sec. 223(b)(5)); each member 55+ adds their own catch-up. Self-only
    # coverage stays per person.
    family = [
        c
        for c in inp.contributions
        if c["plan"] == "hsa" and c.get("coverage") == "family"
    ]
    family_used = sum((Decimal(str(c["amount"])) for c in family), Decimal(0))
    family_limit = None
    if lim is not None and family:
        older = {c["member_role"] for c in family if c["age_band"] in FIFTY_FIVE_PLUS}
        family_limit = lim.hsa_family + lim.hsa_catch_up_55 * len(older)
    for c in sorted(inp.contributions, key=lambda c: (c["member_role"], c["plan"])):
        used = Decimal(str(c["amount"]))
        shared = c in family
        limit = (
            _limit(lim, c["plan"], c["age_band"], c.get("coverage")) if lim else None
        )
        if shared:
            limit = family_limit
        if lim is None:
            state, basis = "unavailable", f"no contribution limits for {as_of.year}"
        elif limit is None:
            state, basis = "unknown", "HSA coverage (self/family) not entered"
        else:
            state, basis = "ok", lim.source
            if shared:
                basis += (
                    f"; family coverage: one limit shared by {len(family)} "
                    f"contribution(s), {_money(family_used)} used in total"
                )
            if inp.status == "stale":
                state = "stale"
        room = None if limit is None else limit - (family_used if shared else used)
        if room is not None and room < 0:
            state = "over_limit"
        rows.append(
            {
                "member": mask_label(str(c["member_role"])),
                "plan": PLAN_LABELS[c["plan"]],
                "used": _num(used),
                "limit": _num(limit),
                "room": _num(room),
                "status": state,
                "limit_basis": basis,
            }
        )
    LOG.info("tax: %d contribution rows", len(rows))
    return rows


# ---------------------------------------------------------------------------
# widgets.json entries
# ---------------------------------------------------------------------------


def widgets_manifest_entries(params: list[dict[str, Any]]) -> dict[str, dict]:
    """Return the six widgets' manifest entries (``params``: the header params)."""

    def col(fld: str, header: str, **kw: Any) -> dict[str, Any]:
        return {"field": fld, "headerName": header, **kw}

    num = {"cellDataType": "number"}

    def table(cols: list[dict[str, Any]]) -> dict[str, Any]:
        return {"table": {"showAll": True, "columnsDefs": cols}}

    base = {
        "category": "Personal Financial Advisor",
        "subCategory": "Tax & Retirement",
        "params": params,
    }
    states = (
        " Each value carries its status: ok, zero, partial, stale, incomplete, "
        "unknown or unavailable."
    )
    specs: dict[str, dict[str, Any]] = {
        "adv_tax_kpis": {
            "name": "Tax Year Status",
            "description": f"{DISCLAIMER}. Tax year and cited tables, estimated "
            "federal and state tax, paid YTD, estimated balance and missing "
            "inputs, from owner tax inputs and imported realized gains." + states,
            "type": "metric",
            "gridData": {"w": 28, "h": 5},
        },
        "adv_tax_compare": {
            "name": "Filed vs Estimate vs Scenario",
            "description": "Prior year filed summary (owner-entered facts) vs "
            f"this year's rough estimate ({DISCLAIMER.lower()}). The scenario "
            "column stays empty: no scenario engine yet." + states,
            "type": "table",
            "gridData": {"w": 40, "h": 10},
            "data": table(
                [
                    col("line", "Line", pinned="left"),
                    col("filed", "Filed (prior year)", **num),
                    col("estimate", "Estimate (this year)", **num),
                    col("scenario", "Scenario (not modelled)", **num),
                    col("status", "Status"),
                    col("basis", "Basis / source", width=320),
                ]
            ),
        },
        "adv_tax_missing": {
            "name": "Missing Tax Inputs",
            "description": "Inputs that keep the estimate from being complete, "
            "their effect and how to fix them.",
            "type": "table",
            "gridData": {"w": 20, "h": 8},
            "data": table(
                [
                    col("input", "Input"),
                    col("effect", "Effect"),
                    col("fix", "How to fix", width=260),
                    col("status", "Status"),
                ]
            ),
        },
        "adv_tax_brackets": {
            "name": "Marginal Bracket Position",
            "description": "Estimated ordinary taxable income per federal bracket "
            "(cited table for the year) and the marginal rate. " + DISCLAIMER + ".",
            "type": "table",
            "gridData": {"w": 20, "h": 8},
            "data": table(
                [
                    col("rate", "Rate"),
                    col("lower", "From", **num),
                    col("upper", "To", **num),
                    col("filled", "Income in bracket", **num),
                    col("fill_pct", "Filled (%)", **num),
                    col("marginal", "Marginal"),
                    col("status", "Status"),
                ]
            ),
        },
        "adv_tax_payments": {
            "name": "Estimated Payments",
            "description": "Federal and state withholding and quarterly estimated "
            "payments entered by the owner (tax_inputs)." + states,
            "type": "table",
            "gridData": {"w": 20, "h": 7},
            "data": table(
                [
                    col("period", "Period"),
                    col("type", "Type"),
                    col("amount", "Amount", **num),
                    col("status", "Status"),
                    col("source", "Source"),
                ]
            ),
        },
        "adv_tax_contrib": {
            "name": "Retirement Contributions",
            "description": "Contribution room per member and plan: owner-entered "
            "YTD contributions against the year's cited limits (catch-up by age "
            "band; IRA room ignores income phase-outs; HSA family limit is per "
            "family)." + states,
            "type": "table",
            "gridData": {"w": 20, "h": 7},
            "data": table(
                [
                    col("member", "Member"),
                    col("plan", "Plan"),
                    col("used", "Used", **num),
                    col("limit", "Limit", **num),
                    col("room", "Room left", **num),
                    col("status", "Status"),
                    col("limit_basis", "Limit source", width=260),
                ]
            ),
        },
    }
    return {
        wid: {**base, **spec, "endpoint": f"advisor/tax/{WIDGET_ROUTES[wid]}"}
        for wid, spec in specs.items()
    }
