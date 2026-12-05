"""Rebalancing proposal and next actions (#1507, AC-16 of #1487). PREVIEW ONLY.

Two Portfolio Manager views, served by the import-wizard backend behind its
bearer-token gate (``/pm/{view}``):

* ``rebalance_preview`` (``pm_al_rebal``): trades that bring every bucket of
  the Group-by pivot that is out of its band back to target. Nothing is
  placed, exported or sent anywhere; there is no order endpoint.
* ``next_actions`` (``pm_ov_actions``): a ranked rule list (drift, missing
  basis, harvest candidates, stale sources).

Proposal heuristic, in order of preference:

1. **Cash flow first.** The owner's expected new cash for the year
   (``tax_inputs`` field ``rebalance_new_cash``) buys the underweight buckets
   before anything is sold.
2. **Tax-advantaged accounts.** Sales inside tax-deferred / tax-free / HSA /
   education accounts realize no tax; their proceeds buy the underweight
   buckets in the same account (asset location stays put).
3. **Taxable accounts, lowest gain first**, only when the owner allows it
   (``rebalance_sell_taxable`` = 1). Lots come from AC-15 (#1506): a loss lot
   that the wash-sale check flags is skipped; a gain that would exceed the
   year's gains budget left is skipped; a lot without basis is never sold.
   Estimated tax = realized gain x the owner's ``ltcg_rate`` / ``stcg_rate``
   (percent, by the broker's term); without a rate the tax is unknown, never 0.

Every buy is checked for a wash sale against the plan's own loss sales (any
account) and the realized loss sales of the last 30 days, by symbol or by what
the owner's AC-15 map declares substantially identical. Such a buy takes the
owner's replacement symbol when one is clear of both; otherwise it stays with
its ``wash_sale`` flag (and the loss sale is flagged too). The ``account``
pivot (bucket = tax type) cannot be rebalanced by trades: that mix changes
only through contributions or withdrawals.

Owner inputs are ``tax_input`` items for the as-of year (``tax_inputs.csv``):
``rebalance_sell_taxable`` (1/0), ``rebalance_tolerance_pp`` (aim within this
many pp of target, capped at the band), ``rebalance_new_cash``, ``ltcg_rate``
and ``stcg_rate``. Unknown inputs (no targets, no positions, unknown values,
unknown drift) give one ``cannot propose`` row with the reason; trades are
never invented. Labels leave through the shared masking; logs carry counts.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from portfolio_utils.import_wizard import tax_lots
from portfolio_utils.import_wizard.masking import mask_label as mask_account

from . import drift
from .rollup import Holding, Inputs, Rollup, mask_label

LOG = logging.getLogger("portfolio_utils.pm")

VIEWS = ("rebalance_preview", "next_actions")
SELL_TAXABLE = "rebalance_sell_taxable"
TOLERANCE = "rebalance_tolerance_pp"
NEW_CASH = "rebalance_new_cash"
RATES = {"LT": "ltcg_rate", "ST": "stcg_rate"}
TAX_FREE = frozenset(tax_lots.NOT_TAXABLE)
_CENT = 0.005


class ConfigError(RuntimeError):
    """The owner's rebalance inputs cannot be read (served as 503 with a reason)."""


@dataclass
class Prefs:
    """The owner's rebalance preferences for the as-of year."""

    sell_taxable: bool = False
    tolerance_pp: float = 0.0
    new_cash: float | None = None
    rates: dict[str, float | None] = field(default_factory=dict)


def _number(item: dict[str, Any], key: str) -> float:
    try:
        value = float(item[key])
    except (KeyError, TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value):
        name = mask_label(str(item.get("field") or "?"))
        raise ConfigError(
            f"config error: tax_input {name} has a {key} that is not a number "
            "(tax_inputs)"
        )
    return value


def _prefs(config: dict[str, list[dict[str, Any]]], year: int) -> Prefs:
    """Rebalance inputs for ``year``; ConfigError when one is not a number."""
    got = {
        str(p["field"]): _number(p, "value")
        for p in config.get("tax_input", [])
        if _number(p, "year") == year
    }
    rates = {}
    for term, name in RATES.items():
        rate = got.get(name)
        rates[term] = rate if rate is not None and 0 <= rate <= 100 else None
    return Prefs(
        sell_taxable=got.get(SELL_TAXABLE, 0.0) >= 1,
        tolerance_pp=max(got.get(TOLERANCE, 0.0), 0.0),
        new_cash=got.get(NEW_CASH) if got.get(NEW_CASH, 0.0) > 0 else None,
        rates=rates,
    )


def _money(value: float | None) -> float | None:
    return None if value is None else round(value + 0.0, 2)


def _row(action: str, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "step": None,
        "action": action,
        "account": None,
        "tax_type": None,
        "group": None,
        "symbol": None,
        "amount": None,
        "realized_gain": None,
        "est_tax": None,
        "tax_note": None,
        "wash_sale": None,
        "reason": "",
        "status": "ok",
    }
    base.update(kw)
    return base


# -- targets and blockers ---------------------------------------------------------
@dataclass
class _Target:
    target: float  # fraction
    band_pp: float


def _targets(result: Rollup, inputs: Inputs) -> dict[str, _Target]:
    out = {}
    for band in inputs.config.get("target_band", []):
        if band.get("dimension") != result.group_by:
            continue
        own = band.get("band_pp")
        out[str(band["bucket"])] = _Target(
            float(band["target_pct"]) / 100,
            float(own) if own is not None else drift.DEFAULT_BAND_PP,
        )
    return out


def _blocker(result: Rollup, targets: dict[str, _Target]) -> str:
    if result.status == "unavailable":
        return "cannot propose: positions cannot be read"
    if result.group_by == "account":
        # The bucket is the tax type: selling in one account type and buying
        # in another is not a trade, it is a contribution or a withdrawal.
        return (
            "cannot propose: the tax-type mix changes only through "
            "contributions or withdrawals"
        )
    unknown = sum(g.unknown_values for g in result.all_groups())
    if unknown:
        return f"cannot propose: {unknown} holdings have an unknown value"
    if not result.total_value:
        return "cannot propose: the household total is unknown (no positions)"
    if not targets:
        return (
            f"cannot propose: no target bands for the {result.group_by} pivot "
            "(target_bands)"
        )
    return ""


# -- the plan -----------------------------------------------------------------------
@dataclass
class _Plan:  # pylint: disable=too-many-instance-attributes
    result: Rollup
    targets: dict[str, _Target]
    prefs: Prefs
    values: dict[str, float]
    total: float
    rows: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unplaced: list[tuple[float, str]] = field(default_factory=list)
    proceeds: dict[str, float] = field(default_factory=dict)
    tax_types: dict[str, str | None] = field(default_factory=dict)
    # (row, raw symbol) of every buy and of every taxable sale at a loss.
    buy_rows: list[tuple[dict[str, Any], str | None]] = field(default_factory=list)
    loss_sales: list[tuple[dict[str, Any], str]] = field(default_factory=list)

    def members(self, group: str) -> list[Holding]:
        return [
            h
            for h in self.result.holdings
            if h.bucket(self.result.group_by) == group and (h.value or 0) > 0
        ]

    def buy_symbol(self, group: str, account: str | None) -> str | None:
        pool = self.members(group)
        here = [h for h in pool if account is not None and h.account == account]
        best = max(here or pool, key=lambda h: h.value or 0.0, default=None)
        return best.symbol if best else None

    def add(self, action: str, group: str, amount: float, **kw: Any) -> None:
        sign = -1 if action.startswith("Sell") else 1
        self.values[group] = self.values.get(group, 0.0) + sign * amount
        account = kw.pop("account", None)
        symbol = kw.pop("symbol", None)
        row = _row(
            action,
            account=mask_account(account) if account else None,
            group=mask_label(group),
            symbol=mask_label(symbol),
            amount=_money(amount),
            **kw,
        )
        self.rows.append(row)
        if action.startswith("Buy"):
            self.buy_rows.append((row, symbol))
        elif action == "Sell (taxable)" and (kw.get("realized_gain") or 0) < 0:
            self.loss_sales.append((row, str(symbol or "")))


def _cash_first(plan: _Plan) -> None:
    cash = plan.prefs.new_cash
    if cash is None:
        plan.notes.append(
            "no expected new cash configured (tax_inputs: rebalance_new_cash)"
        )
        return
    deficits = {
        g: t.target * plan.total - plan.values.get(g, 0.0)
        for g, t in plan.targets.items()
    }
    for group, short in sorted(deficits.items(), key=lambda kv: -kv[1]):
        amount = min(short, cash)
        if amount <= _CENT:
            continue
        cash -= amount
        plan.add(
            "Buy (new cash)",
            group,
            amount,
            symbol=plan.buy_symbol(group, None),
            est_tax=0.0,
            tax_note="new cash: no sale",
            reason="cash flow first: underweight bucket",
        )
    if cash > _CENT:
        plan.notes.append(f"{_money(cash)} of new cash stays unallocated")


def _needs(plan: _Plan) -> tuple[dict[str, float], dict[str, float], float]:
    """Amounts to sell from / buy into each bucket, plus any unmatched amount."""
    sells: dict[str, float] = {}
    buys: dict[str, float] = {}
    total = plan.total
    for group, tgt in plan.targets.items():
        value = plan.values.get(group, 0.0)
        drift_pp = (value / total - tgt.target) * 100
        if abs(drift_pp) <= tgt.band_pp:
            continue
        tol = min(plan.prefs.tolerance_pp, tgt.band_pp) / 100
        if drift_pp > 0:
            sells[group] = value - (tgt.target + tol) * total
        else:
            buys[group] = (tgt.target - tol) * total - value
    if not sells and not buys:
        return {}, {}, 0.0
    gap = sum(sells.values()) - sum(buys.values())
    # The counterpart buckets (in band) move toward their target too.
    for group, tgt in sorted(plan.targets.items()):
        if group in sells or group in buys or abs(gap) <= _CENT:
            continue
        room = tgt.target * total - plan.values.get(group, 0.0)
        if gap > 0 and room > 0:
            buys[group] = min(room, gap)
            gap -= buys[group]
        elif gap < 0 and room < 0:
            sells[group] = min(-room, -gap)
            gap += sells[group]
    move = min(sum(sells.values()), sum(buys.values()))
    if move <= _CENT:
        # Nothing to pair with: never sell without a buy (or the reverse).
        return {}, {}, max(sum(sells.values()), sum(buys.values()))
    return _scale(sells, move), _scale(buys, move), 0.0


def _scale(needs: dict[str, float], move: float) -> dict[str, float]:
    total = sum(needs.values())
    return {g: v * move / total for g, v in needs.items() if v > 0}


@dataclass
class _TaxContext:
    """AC-15 inputs for taxable sales (loaded once, only when needed)."""

    lots: list[tax_lots.Lot]
    activity: tax_lots.Activity | None
    cfg: tax_lots.OwnerConfig
    budget_left: float | None
    as_of: date
    gains: float = 0.0
    skipped: dict[str, int] = field(default_factory=dict)


def _tax_context(target: Any, plan: _Plan, owner: str, household: str) -> Any:
    as_of = date.fromisoformat(plan.result.as_of)
    try:
        lots = tax_lots.load_lots(target, None, as_of)
        cfg = tax_lots.load_config(target, household, as_of)
        activity = tax_lots.load_activity(target, owner, lots, as_of) if lots else None
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("pm rebalance: lots unavailable: %s", type(exc).__name__)
        return "tax lots cannot be read"
    cards = tax_lots.gains_budget(
        target, owner=owner, account="", as_of=as_of, household=household
    )
    left = next(
        (c["amount"] for c in cards if c["label"] == tax_lots.KPI_LABELS[3]), None
    )
    return _TaxContext(lots, activity, cfg, left, as_of)


def _sell_tax_free(plan: _Plan, group: str, need: float) -> float:
    for h in sorted(plan.members(group), key=lambda h: -(h.value or 0.0)):
        if need <= _CENT or h.tax_type not in TAX_FREE:
            continue
        amount = min(h.value or 0.0, need)
        need -= amount
        plan.proceeds[h.account] = plan.proceeds.get(h.account, 0.0) + amount
        plan.tax_types[h.account] = h.tax_type
        plan.add(
            "Sell (tax-advantaged)",
            group,
            amount,
            account=h.account,
            symbol=h.symbol,
            tax_type=h.tax_type,
            est_tax=0.0,
            tax_note="tax-advantaged account: no tax on the sale",
            reason="out of band; tax-advantaged first",
        )
    return need


def _lot_ok(ctx: _TaxContext, lot: tax_lots.Lot, gain: float) -> str:
    """Why this lot portion is skipped ("" when it may be sold)."""
    if gain < 0 and ctx.activity is not None:
        check = tax_lots.wash_check(lot, ctx.lots, ctx.activity, ctx.cfg, ctx.as_of)
        if check["wash_sale_flag"]:
            return "wash-sale"
    over = ctx.budget_left is not None and ctx.gains + gain > ctx.budget_left + _CENT
    if gain > 0 and over:
        return "gains budget"
    return ""


def _sell_taxable(  # pylint: disable=too-many-locals
    plan: _Plan, ctx: _TaxContext, group: str, need: float
) -> float:
    for h in sorted(plan.members(group), key=lambda h: -(h.value or 0.0)):
        if need <= _CENT or h.tax_type != "taxable":
            continue
        room = h.value or 0.0
        mine = [
            lt
            for lt in ctx.lots
            if mask_label(lt.account) == h.account and lt.symbol == h.symbol
        ]
        if not mine:
            ctx.skipped["no lots"] = ctx.skipped.get("no lots", 0) + 1
        known = [
            lt
            for lt in mine
            if lt.basis is not None and lt.value and lt.gain is not None
        ]
        if len(known) < len(mine):
            ctx.skipped["basis unknown"] = ctx.skipped.get("basis unknown", 0) + 1
        known.sort(key=lambda lt: float(lt.gain or 0) / float(lt.value or 1))
        for lt in known:
            amount = min(float(lt.value or 0), need, room)
            if amount <= _CENT:
                continue
            gain = float(lt.gain or 0) * amount / float(lt.value or 1)
            why = _lot_ok(ctx, lt, gain)
            if why:
                ctx.skipped[why] = ctx.skipped.get(why, 0) + 1
                continue
            need -= amount
            room -= amount
            ctx.gains += max(gain, 0.0)
            plan.proceeds[h.account] = plan.proceeds.get(h.account, 0.0) + amount
            plan.tax_types[h.account] = "taxable"
            plan.add(
                "Sell (taxable)",
                group,
                amount,
                account=h.account,
                symbol=h.symbol,
                tax_type="taxable",
                **_tax_fields(plan.prefs, ctx, lt, gain),
            )
    return need


def _tax_fields(
    prefs: Prefs, ctx: _TaxContext, lot: tax_lots.Lot, gain: float
) -> dict[str, Any]:
    term = lot.term if lot.term in RATES else ""
    rate = prefs.rates.get(term) if term else None
    notes = []
    if rate is None:
        notes.append(
            f"tax unknown: no {RATES.get(term, 'ltcg_rate/stcg_rate')} " "(tax_inputs)"
        )
    if gain > 0 and ctx.budget_left is None:
        notes.append("gains budget unknown")
    wash = None
    if gain < 0 and ctx.activity is not None:
        wash = tax_lots.wash_check(lot, ctx.lots, ctx.activity, ctx.cfg, ctx.as_of)[
            "wash_sale"
        ]
    return {
        "realized_gain": _money(gain),
        "est_tax": None if rate is None else _money(gain * rate / 100),
        "tax_note": "; ".join(notes) or f"{term} gain at {rate:g} %",
        "wash_sale": wash,
        "reason": "out of band; lowest-gain lot first",
    }


def _buys(plan: _Plan, buys: dict[str, float]) -> None:
    sold = sum(plan.proceeds.values())
    wanted = sum(buys.values())
    if sold <= _CENT or wanted <= _CENT:
        return
    left = {g: v * min(1.0, sold / wanted) for g, v in buys.items()}
    order = sorted(plan.proceeds, key=lambda a: plan.tax_types.get(a) == "taxable")
    for account in order:
        cash = plan.proceeds[account]
        for group in sorted(left, key=lambda g: -left[g]):
            amount = min(cash, left[group])
            if amount <= _CENT:
                continue
            cash -= amount
            left[group] -= amount
            symbol = plan.buy_symbol(group, account)
            plan.add(
                "Buy",
                group,
                amount,
                account=account,
                symbol=symbol,
                tax_type=plan.tax_types.get(account),
                est_tax=0.0,
                tax_note="a buy realizes no tax",
                reason="underweight bucket; same account as the sale"
                + ("" if symbol else ": no holding in this bucket, pick one"),
            )


def _wash_source(
    cfg: tax_lots.OwnerConfig, symbol: str, planned: set[str], recent: set[str] | None
) -> str:
    """Why buying ``symbol`` now is a wash sale ("" when it is not)."""
    same = cfg.same_security(symbol)
    if same & planned:
        return (
            "loss sale of the same or a substantially identical security in this plan"
        )
    if recent and same & recent:
        return (
            "realized loss sale of the same or a substantially identical "
            "security within 30 days"
        )
    return ""


def _wash_buys(plan: _Plan, ctx: Any, target: Any, owner: str, household: str) -> None:
    """Check every buy against the plan's loss sales (any account) and the
    realized loss sales of the last 30 days: replace it with the owner's
    replacement for the symbol, or keep it with a ``wash_sale`` flag.
    """
    if not plan.buy_rows:
        return
    as_of = date.fromisoformat(plan.result.as_of)
    cfg = (
        ctx.cfg
        if isinstance(ctx, _TaxContext)
        else tax_lots.load_config(target, household, as_of)
    )
    recent: set[str] | None
    try:
        recent = tax_lots.recent_loss_sales(target, owner, as_of, cfg)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("pm rebalance: realized sales unavailable: %s", type(exc).__name__)
        recent = None
    planned = {s.strip().upper() for _, s in plan.loss_sales}
    flagged = replaced = 0
    for row, symbol in plan.buy_rows:
        if not symbol:
            continue
        why = _wash_source(cfg, symbol, planned, recent)
        if not why:
            if recent is None:
                row["wash_sale"] = "unknown: realized sales cannot be read"
            continue
        same = cfg.same_security(symbol)
        pick = next(
            (
                s
                for s in _replacements(cfg, symbol)
                if s not in same and not _wash_source(cfg, s, planned, recent)
            ),
            None,
        )
        if pick:
            row["symbol"] = mask_label(pick)
            row["wash_sale"] = f"avoided: {why}; bought the owner's replacement"
            row["reason"] += "; owner replacement (wash sale)"
            replaced += 1
            continue
        row["wash_sale"] = f"flagged: {why}; no eligible replacement in the owner map"
        flagged += 1
        for sale, sold in plan.loss_sales:
            if sold in same or same & cfg.same_security(sold):
                sale["wash_sale"] = (
                    "flagged: the plan buys the same or a substantially "
                    "identical security"
                )
    if replaced:
        plan.notes.append(f"{replaced} buys use the owner's replacement (wash sale)")
    if flagged:
        plan.notes.append(
            f"{flagged} buys flagged: wash sale with a loss sale "
            "(no eligible replacement in the owner map)"
        )


def _replacements(cfg: tax_lots.OwnerConfig, symbol: str) -> list[str]:
    """Return the owner's replacement symbols for ``symbol`` (AC-15 TLH map)."""
    return cfg.replacements.get(symbol.strip().upper(), [])


def _after(plan: _Plan) -> list[dict[str, Any]]:
    out = []
    for group, tgt in sorted(plan.targets.items()):
        value = plan.values.get(group, 0.0)
        drift_pp = round((value / plan.total - tgt.target) * 100, 2) + 0.0
        out.append(
            {
                "group": mask_label(group),
                "drift_pp": drift_pp,
                "band_pp": tgt.band_pp,
                "band_status": (
                    "out of band" if abs(drift_pp) > tgt.band_pp else "in band"
                ),
            }
        )
    return out


def proposal(target: Any, params: dict[str, str]) -> dict[str, Any]:
    """Build the preview: rows, drift after, total estimated tax and notes."""
    inputs, result = drift.compute(target, params)
    targets = _targets(result, inputs)
    meta = result.meta()
    blocker = _blocker(result, targets)
    if blocker:
        status = "unavailable" if result.status == "unavailable" else "unknown"
        LOG.info("pm rebalance: cannot propose (%s)", status)
        row = _row("cannot propose", reason=blocker, status=status)
        return meta | {
            "rows": [row],
            "after": [],
            "est_tax_total": None,
            "status": status,
            "notes": list(result.notes),
        }
    prefs = _prefs(inputs.config, date.fromisoformat(result.as_of).year)
    plan = _Plan(
        result,
        targets,
        prefs,
        {g.name: g.value or 0.0 for g in result.all_groups()},
        (result.total_value or 0.0) + (prefs.new_cash or 0.0),
        notes=list(result.notes),
    )
    _cash_first(plan)
    sells, buys, stuck = _needs(plan)
    if stuck > _CENT:
        plan.unplaced.append(
            (stuck, "no counterpart bucket with a target to sell from or buy into")
        )
    ctx: Any = None
    for group, wanted in sorted(sells.items()):
        need = _sell_tax_free(plan, group, wanted)
        if need > _CENT and not prefs.sell_taxable:
            plan.unplaced.append(
                (need, "taxable sales are off (tax_inputs: rebalance_sell_taxable)")
            )
            continue
        if need > _CENT:
            ctx = ctx or _tax_context(
                target, plan, params.get("owner", ""), inputs.household
            )
            if isinstance(ctx, str):
                plan.unplaced.append((need, ctx))
                continue
            need = _sell_taxable(plan, ctx, group, need)
            if need > _CENT:
                why = ", ".join(sorted(ctx.skipped)) or "no sellable taxable lot"
                plan.unplaced.append((need, f"taxable lots skipped: {why}"))
    _buys(plan, buys)
    _wash_buys(plan, ctx, target, params.get("owner", ""), inputs.household)
    if isinstance(ctx, _TaxContext) and ctx.skipped.get("wash-sale"):
        plan.notes.append(
            f"{ctx.skipped['wash-sale']} loss lots skipped: wash-sale flagged"
        )
    if plan.unplaced:
        amount = sum(a for a, _ in plan.unplaced)
        reasons = "; ".join(dict.fromkeys(r for _, r in plan.unplaced))
        plan.rows.append(
            _row(
                "cannot propose",
                amount=_money(amount),
                reason=reasons,
                status="partial",
            )
        )
    trades = [r for r in plan.rows if r["action"] != "cannot propose"]
    if not plan.rows:
        plan.rows.append(_row("no action", reason="every bucket is within its band"))
    for n, row in enumerate(plan.rows, 1):
        row["step"] = n
    taxes = [r["est_tax"] for r in trades]
    status = "partial" if plan.unplaced else result.status
    LOG.info(
        "pm rebalance: %d trades, %d unplaced, status %s",
        len(trades),
        len(plan.unplaced),
        status,
    )
    return meta | {
        "rows": plan.rows,
        "after": _after(plan),
        "est_tax_total": (_money(sum(taxes)) if None not in taxes else None),
        "status": status,
        "notes": plan.notes,
    }


def preview_rows(target: Any, params: dict[str, str]) -> list[dict[str, Any]]:
    """Widget rows: the proposal plus a Total row (estimated tax, drift after)."""
    doc = proposal(target, params)
    rows = [
        r | {"status": r["status"] if r["action"] != "no action" else doc["status"]}
        for r in doc["rows"]
    ]
    if any(r["action"].startswith(("Sell", "Buy")) for r in rows):
        after = ", ".join(
            f"{a['group']} {a['drift_pp']:+.1f} pp ({a['band_status']})"
            for a in doc["after"]
        )
        rows.append(
            _row(
                "Total",
                est_tax=doc["est_tax_total"],
                tax_note=(
                    "sum of the estimated tax"
                    if doc["est_tax_total"] is not None
                    else "some tax is unknown"
                ),
                reason=f"after: {after}. Preview only: nothing is traded.",
                status=doc["status"],
            )
        )
    return rows


# -- next actions -------------------------------------------------------------------
def _action(rule: str, action: str, detail: str, status: str = "ok") -> dict:
    return {
        "rank": 0,
        "rule": rule,
        "action": action,
        "detail": detail,
        "status": status,
    }


def _drift_actions(result: Rollup, inputs: Inputs) -> list[dict[str, Any]]:
    out = []
    for row in drift.drift_rows(result, inputs.config):
        if row["band_status"] == "out of band":
            out.append(
                _action(
                    "drift",
                    f"Rebalance {row['group']}",
                    f"{row['drift_pp']:+.1f} pp vs band ±{row['band_pp']:g} pp; "
                    "see the Rebalancing Proposal (preview only)",
                    row["status"],
                )
            )
        elif row["band_status"] == "unknown":
            out.append(
                _action(
                    "drift",
                    f"Resolve unknown drift for {row['group']}",
                    "a value or the total is unknown",
                    "unknown",
                )
            )
    return out


def _lot_actions(
    target: Any, result: Rollup, owner: str, household: str
) -> list[dict[str, Any]]:
    as_of = date.fromisoformat(result.as_of)
    try:
        lots = tax_lots.load_lots(target, None, as_of)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("pm next actions: lots unavailable: %s", type(exc).__name__)
        return [
            _action(
                "missing basis",
                "Check the tax lots",
                "lot tables cannot be read",
                "unavailable",
            )
        ]
    if not lots:
        return [
            _action(
                "missing basis",
                "Import tax lots",
                "no lot import: basis and harvest checks are unknown",
                "unknown",
            )
        ]
    out = []
    missing: dict[str, int] = {}
    for lt in lots:
        if lt.basis is None:
            missing[lt.account] = missing.get(lt.account, 0) + 1
    for account, n in sorted(missing.items()):
        out.append(
            _action(
                "missing basis",
                f"Import cost basis for {mask_account(account)}",
                f"{n} lots without basis: never sold by the proposal",
            )
        )
    rows = tax_lots.harvest_candidates(
        target, owner=owner, account="", as_of=as_of, household=household
    )
    for r in rows:
        if (
            r.get("loss") is not None
            and r["loss"] < 0
            and r.get("wash_sale_flag") is False
        ):
            out.append(
                _action(
                    "harvest",
                    f"Review harvest candidate {mask_label(r['symbol'])}",
                    f"loss {r['loss']:,.2f} in {r['account']}; "
                    f"replacement {r.get('replacement') or 'not mapped'}",
                    r.get("status", "ok"),
                )
            )
    unknown = sum(
        1 for r in rows if r.get("loss") is not None and r.get("wash_sale_flag") is None
    )
    if unknown:
        out.append(
            _action(
                "harvest",
                "Import activity for the wash-sale window",
                f"{unknown} loss lots have an unknown wash-sale check",
                "unknown",
            )
        )
    return out


def _stale_actions(result: Rollup) -> list[dict[str, Any]]:
    out = []
    if result.total_value is None:
        out.append(
            _action(
                "stale",
                "Import positions",
                f"no positions on or before {result.as_of}",
                "unknown",
            )
        )
    elif result.status == "stale":
        out.append(
            _action(
                "stale",
                "Refresh positions",
                f"positions as of {result.positions_as_of}",
                "stale",
            )
        )
    if result.config_status in ("stale", "unknown", "unavailable"):
        out.append(
            _action(
                "stale",
                (
                    "Review the owner configuration"
                    if result.config_status == "stale"
                    else "Import the owner configuration"
                ),
                f"configuration {result.config_status}",
                result.config_status,
            )
        )
    return out


def next_actions(target: Any, params: dict[str, str]) -> list[dict[str, Any]]:
    """Ranked next actions: drift, missing basis, harvest, stale sources."""
    inputs, result = drift.compute(target, params)
    rows = [
        *_drift_actions(result, inputs),
        *_lot_actions(target, result, params.get("owner", ""), inputs.household),
        *_stale_actions(result),
    ]
    if not rows:
        rows = [_action("none", "No actions", "every rule is clear")]
    for n, row in enumerate(rows, 1):
        row["rank"] = n
    LOG.info("pm rebalance next actions: %d rows", len(rows))
    return rows


def render(target: Any, view: str, params: dict[str, str]) -> Any:
    """Output of one view. KeyError: unknown view; ValueError: bad params."""
    if view == "rebalance_preview":
        return preview_rows(target, params)
    if view == "next_actions":
        return next_actions(target, params)
    raise KeyError(view)
