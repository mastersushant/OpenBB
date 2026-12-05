"""Portfolio Manager stress scenarios on real holdings (#1503, AC-12).

A scenario is a named set of percentage shocks, per asset class (the AC-10
classes ``equity``, ``bonds``, ``cash``, ``other``) and/or per symbol. The
owner defines them as ``stress_scenario`` items of the owner configuration
(AC-02; template ``deploy/docker/advisor-templates/stress_scenarios.csv``,
imported through the wizard as "Stress scenarios (CSV)"). Three labelled
default scenarios (:data:`DEFAULTS`) are always shown; an owner scenario with
the same name replaces a default.

Each scenario is applied to the current holdings of the AC-09 rollup:

* a symbol shock wins over the asset-class shock;
* otherwise the holding's AC-10 classification (owner override, holding map,
  fund data) splits its value over classes, and each class share takes that
  class's shock;
* a holding (or class share) with no matching shock is **not shocked**: it is
  counted and its value reported, never treated as a 0% move;
* a holding with an unknown value is counted, never valued at 0.

Served by the import-wizard backend behind its bearer-token gate:
``/pm/risk_stress`` (``pm_rk_stress`` table, one row per scenario) and
``/pm/risk_stress_detail`` (per holding and scenario, AI context). Labels are
masked; logs carry counts only.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from . import drift
from .asset_class import CASH_SYMBOL, Classifier, FundData, fund_data_from_env
from .rollup import Holding, Rollup, mask_label

LOG = logging.getLogger("portfolio_utils.pm")

VIEWS = ("risk_stress", "risk_stress_detail")
KIND = "stress_scenario"
NOT_SHOCKED = "not shocked"


@dataclass
class Scenario:
    """A named set of shocks (percent) per asset class and per symbol."""

    name: str
    source: str  # "default" | "owner"
    by_class: dict[str, float] = field(default_factory=dict)
    by_symbol: dict[str, float] = field(default_factory=dict)


# Approximate peak-to-trough moves of broad indices, rounded and labelled as
# defaults; the owner replaces or adds scenarios through the configuration.
DEFAULTS = (
    Scenario(
        "2008 financial crisis (default)",
        "default",
        {"equity": -50.0, "bonds": 5.0, "cash": 0.0, "other": -25.0},
    ),
    Scenario(
        "2020-03 Covid crash (default)",
        "default",
        {"equity": -34.0, "bonds": -3.0, "cash": 0.0, "other": -20.0},
    ),
    Scenario(
        "2022 rates shock (default)",
        "default",
        {"equity": -25.0, "bonds": -17.0, "cash": 0.0, "other": -10.0},
    ),
)


def scenarios(config: dict[str, list[dict[str, Any]]]) -> list[Scenario]:
    """Owner scenarios (in config order), then the defaults they do not replace."""
    owner: dict[str, Scenario] = {}
    for item in config.get(KIND, []):
        name = str(item.get("scenario") or "").strip()
        if not name or not isinstance(item.get("shock_pct"), (int, float)):
            continue
        sc = owner.setdefault(name, Scenario(name, "owner"))
        if item.get("symbol"):
            sc.by_symbol[str(item["symbol"]).upper()] = float(item["shock_pct"])
        elif item.get("asset_class"):
            sc.by_class[str(item["asset_class"])] = float(item["shock_pct"])
    return list(owner.values()) + [d for d in DEFAULTS if d.name not in owner]


def _shares(h: Holding, clf: Classifier) -> tuple[tuple[str, float], ...]:
    if h.source == "bank" or h.symbol == CASH_SYMBOL:
        return (("cash", 1.0),)
    return clf.classify(h.symbol, h.asset_class).shares


def _plural(n: int, noun: str, tail: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'} {tail}"


def _apply(  # pylint: disable=too-many-locals
    sc: Scenario, result: Rollup, clf: Classifier
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    label = mask_label(sc.name) or ""
    impact = shocked = unshocked = 0.0
    n_shocked = n_not = n_unknown = 0
    by_bucket: dict[str, float] = {}
    detail = []
    for h in result.holdings:
        bucket = mask_label(h.bucket(result.group_by)) or ""
        row: dict[str, Any] = {
            "scenario": label,
            "symbol": h.symbol,
            "account": mask_label(h.account),
            "bucket": bucket,
            "shock_pct": None,
            "shock": NOT_SHOCKED,
            "pnl": None,
            "status": NOT_SHOCKED,
        }
        if h.value is None:
            n_unknown += 1
            row.update(shock="unknown value", status="unknown value")
            detail.append(row)
            continue
        sym = sc.by_symbol.get(h.symbol.upper())
        parts = (
            [(1.0, sym, f"symbol {h.symbol}")]
            if sym is not None
            else [
                (share, sc.by_class.get(cls), f"asset class {cls}")
                for cls, share in _shares(h, clf)
            ]
        )
        pnl, hit, miss = 0.0, [], 0.0
        for share, pct, why in parts:
            if pct is None:
                miss += h.value * share
                continue
            pnl += h.value * share * pct / 100.0
            shocked += h.value * share
            hit.append((pct, why))
        unshocked += miss
        if not hit:
            n_not += 1
            detail.append(row)
            continue
        n_shocked += 1
        impact += pnl
        by_bucket[bucket] = by_bucket.get(bucket, 0.0) + pnl
        row.update(
            shock_pct=hit[0][0] if len(hit) == 1 else None,
            shock=", ".join(f"{p:+g}% ({w})" for p, w in hit),
            pnl=round(pnl, 2),
            status="partly shocked" if miss else "shocked",
        )
        if miss:
            n_not += 1
        detail.append(row)
    notes = [
        _plural(n_not, "holding", NOT_SHOCKED) if n_not else "",
        _plural(n_unknown, "holding", "with unknown value") if n_unknown else "",
    ]
    reason = "; ".join(n for n in notes if n)
    known = shocked + unshocked
    worst = min(by_bucket.items(), key=lambda kv: kv[1], default=None)
    out: dict[str, Any] = {
        "scenario": label,
        "source": sc.source,
        "status": "partial" if reason else "ok",
        "impact": round(impact, 2),
        "impact_pct": round(impact / known * 100.0, 2) if known else None,
        "shocked_value": round(shocked, 2),
        "not_shocked_value": round(unshocked, 2),
        "unknown_values": n_unknown,
        "worst": worst[0] if worst and worst[1] < 0 else None,
        "reason": reason,
    }
    if not n_shocked:
        out.update(
            status="unknown",
            impact=None,
            impact_pct=None,
            reason="; ".join(x for x in ("no holding matched a shock", reason) if x),
        )
    return out, detail


def analyse(
    result: Rollup, config: dict[str, list[dict[str, Any]]], clf: Classifier
) -> dict[str, Any]:
    """Stress document: one row per scenario, plus the per-holding detail."""
    rows, detail = [], []
    for sc in scenarios(config):
        if not result.holdings:
            status = "unavailable" if result.status == "unavailable" else "unknown"
            rows.append(
                {
                    "scenario": mask_label(sc.name),
                    "source": sc.source,
                    "status": status,
                    "impact": None,
                    "impact_pct": None,
                    "reason": "no holdings",
                }
            )
            continue
        row, more = _apply(sc, result, clf)
        rows.append(row)
        detail.extend(more)
    LOG.info(
        "pm stress %s: %d scenarios (%d owner), %d holdings, %d unknown rows",
        result.group_by,
        len(rows),
        sum(1 for r in rows if r["source"] == "owner"),
        len(result.holdings),
        sum(1 for r in rows if r["status"] in ("unknown", "unavailable")),
    )
    return {
        "group_by": result.group_by,
        "positions_as_of": result.positions_as_of,
        "rows": rows,
        "detail": detail,
    }


def render(
    target: Any, view: str, params: dict[str, str], data: FundData | None = None
) -> Any:
    """Output of one view. KeyError: unknown view; ValueError: bad params."""
    if view not in VIEWS:
        raise KeyError(view)
    inputs, result = drift.compute(target, params)
    overrides = {
        str(o["symbol"]): str(o["asset_class"])
        for o in inputs.config.get("asset_class_override", [])
        if o.get("symbol") and o.get("asset_class")
    }
    data = data if data is not None else fund_data_from_env()
    doc = analyse(result, inputs.config, Classifier(overrides, data))
    return doc["rows"] if view == "risk_stress" else doc["detail"]
