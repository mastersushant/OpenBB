"""Portfolio Manager app widgets (synthetic MOCKs for views nobody has built).

Buckets roll up the synthetic holdings in ``data.HOLDINGS`` four ways (goal,
strategy sleeve, account/tax bucket, tag). Every widget that shows a rollup
honours the header's ``group_by`` pivot. The Trading Accounts widgets are
walled off: they never take ``group_by`` and never offer an order control
(the Live IBKR views are a read-only mirror).
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

from collections import defaultdict
from typing import Any

from . import data
from .registry import (
    CTX,
    CTX_PM,
    Params,
    amt,
    col,
    figure,
    metric,
    money,
    scale,
    sparse,
    widget,
)

SUB = "Portfolio Manager"
SUB_TR = "Portfolio Manager · Trading Accounts (walled off)"

# symbol -> (goal bucket, strategy sleeve, account/tax bucket, tag, asset class)
BUCKETS: dict[str, tuple[str, str, str, str, str]] = {
    "VTI": ("Retirement", "Core equity", "Taxable", "core", "US equity"),
    "VXUS": ("Retirement", "Core equity", "Taxable", "core", "Intl equity"),
    "BND": ("Retirement", "Core bonds", "Taxable", "core", "Bonds"),
    "EXMP": ("Near-term goals", "Employer stock", "Taxable", "employer", "US equity"),
    "NVDA": ("Growth", "Satellite growth", "Taxable", "satellite", "US equity"),
    "MSFT": ("Growth", "Satellite growth", "Taxable", "satellite", "US equity"),
    "JNJ": ("Income", "Dividend income", "Taxable", "income", "US equity"),
    "XOM": ("Income", "Dividend income", "Taxable", "income", "US equity"),
    "JPM": ("Income", "Dividend income", "Taxable", "income", "US equity"),
    "SCHD": ("Income", "Dividend income", "Tax-free (Roth)", "income", "US equity"),
    "TDF2050": ("Retirement", "Target date", "Tax-deferred", "core", "Balanced fund"),
}
DIMS = {"goal": 0, "sleeve": 1, "account": 2, "tag": 3}
DIM_LABEL = {
    "goal": "Goal",
    "sleeve": "Strategy sleeve",
    "account": "Account / tax bucket",
    "tag": "Tag",
}
# Target weights (fraction of managed assets) per pivot value.
TARGETS: dict[str, dict[str, float]] = {
    "goal": {
        "Retirement": 0.62,
        "Growth": 0.12,
        "Income": 0.16,
        "Near-term goals": 0.10,
    },
    "sleeve": {
        "Core equity": 0.28,
        "Core bonds": 0.12,
        "Target date": 0.30,
        "Satellite growth": 0.10,
        "Dividend income": 0.14,
        "Employer stock": 0.06,
    },
    "account": {"Taxable": 0.55, "Tax-deferred": 0.35, "Tax-free (Roth)": 0.10},
    "tag": {"core": 0.68, "satellite": 0.10, "income": 0.16, "employer": 0.06},
}
BAND = 0.05  # +/- drift band, fraction of managed assets
ASSET_CLASSES = ("US equity", "Intl equity", "Bonds", "Balanced fund")


def _dim(p: Params) -> str:
    g = p.get("group_by", "goal")
    return g if g in DIMS else "goal"


def _holdings(p: Params) -> list[dict[str, Any]]:
    """Synthetic holdings with their bucket assignments, scaled by scope."""
    k = scale(p)
    rows = []
    for sym, name, _sector, qty, _basis, price, acct in data.HOLDINGS:
        if sparse(p) and sym not in ("VTI", "BND", "SCHD"):
            continue
        goal, sleeve, tax, tag, asset = BUCKETS[sym]
        rows.append(
            {
                "symbol": sym,
                "name": name,
                "account": acct,
                "goal": goal,
                "sleeve": sleeve,
                "tax": tax,
                "tag": tag,
                "asset": asset,
                "value": round(qty * price * k),
            }
        )
    return rows


def _key(row: dict[str, Any], dim: str) -> str:
    return row["tax"] if dim == "account" else row[dim]


def _rollup(p: Params) -> list[tuple[str, float, float, int]]:
    """(group, value, weight, holdings) for the selected pivot, largest first."""
    dim = _dim(p)
    rows = _holdings(p)
    total = sum(r["value"] for r in rows) or 1.0
    agg: dict[str, list[float]] = defaultdict(lambda: [0.0, 0])
    for r in rows:
        a = agg[_key(r, dim)]
        a[0] += r["value"]
        a[1] += 1
    out = [(g, v, v / total, int(n)) for g, (v, n) in agg.items()]
    return sorted(out, key=lambda t: -t[1])


def _drift(p: Params) -> list[dict[str, Any]]:
    dim = _dim(p)
    targets = TARGETS[dim]
    weights = {g: w for g, _v, w, _n in _rollup(p)}
    rows = []
    for g in sorted(set(targets) | set(weights)):
        actual, target = weights.get(g, 0.0), targets.get(g, 0.0)
        drift = actual - target
        status = "outside band" if abs(drift) > BAND else "within band"
        rows.append(
            {
                "group": g,
                "actual": round(actual, 4),
                "target": round(target, 4),
                "drift_pp": round(drift * 100, 2),
                "band_pp": BAND * 100,
                "status": ("⚠️ " if abs(drift) > BAND else "✅ ") + status,
            }
        )
    return sorted(rows, key=lambda r: -abs(r["drift_pp"]))


# === Overview ================================================================
@widget(
    "pm_ov_kpis",
    "Managed Assets KPIs",
    "metric",
    40,
    4,
    params=CTX_PM,
    sub=SUB,
    desc="Managed assets, number of groups for the selected pivot, the largest "
    "drift and harvestable losses.",
)
def pm_ov_kpis(p: Params) -> list[dict[str, Any]]:
    total = sum(r["value"] for r in _holdings(p))
    drift = _drift(p)
    worst = drift[0] if drift else None
    return [
        metric("Managed assets", money(total, p)),
        metric(f"Groups ({DIM_LABEL[_dim(p)]})", len(_rollup(p))),
        metric(
            "Largest drift",
            f"{worst['group']}: {worst['drift_pp']:+.1f} pp" if worst else "unknown",
        ),
        metric("Harvestable losses", money(None if sparse(p) else 3_420 * scale(p), p)),
    ]


@widget(
    "pm_ov_sunburst",
    "Managed Assets: Goal → Sleeve → Holding",
    "chart",
    20,
    15,
    params=CTX_PM,
    sub=SUB,
    desc="Sunburst of managed assets: goal bucket, then strategy sleeve, then holding.",
)
def pm_ov_sunburst(p: Params) -> dict[str, Any]:
    ids, labels, parents, values = [], [], [], []
    seen: set[str] = set()
    for r in _holdings(p):
        g, s = r["goal"], f"{r['goal']}/{r['sleeve']}"
        for node, label, parent in ((g, r["goal"], ""), (s, r["sleeve"], g)):
            if node not in seen:
                seen.add(node)
                ids.append(node)
                labels.append(label)
                parents.append(parent)
                values.append(0)
        ids.append(f"{s}/{r['symbol']}")
        labels.append(r["symbol"])
        parents.append(s)
        values.append(round(r["value"]))
    trace = {
        "type": "sunburst",
        "ids": ids,
        "labels": labels,
        "parents": parents,
        "values": values,
        "branchvalues": "remainder",
    }
    return figure([trace], "Managed assets by goal and sleeve (synthetic)")


@widget(
    "pm_ov_groups",
    "Rollup by Group-by",
    "chart",
    20,
    15,
    params=CTX_PM,
    sub=SUB,
    desc="Managed assets rolled up by the header's Group-by pivot.",
)
def pm_ov_groups(p: Params) -> dict[str, Any]:
    roll = _rollup(p)
    trace = {
        "type": "bar",
        "x": [g for g, *_ in roll],
        "y": [round(w * 100, 1) for _g, _v, w, _n in roll],
        "name": "Weight %",
    }
    return figure(
        [trace],
        f"Weight by {DIM_LABEL[_dim(p)].lower()} (%)",
        yaxis={"ticksuffix": "%"},
    )


DRIFT_COLS = [
    col("group", "Group"),
    col("actual", "Actual", "pct"),
    col("target", "Target", "pct"),
    col("drift_pp", "Drift (pp)", "num"),
    col("band_pp", "Band ± (pp)", "num"),
    col("status", "Status"),
]


@widget(
    "pm_ov_drift",
    "Drift Alerts",
    "table",
    22,
    8,
    params=CTX_PM,
    sub=SUB,
    desc="Groups whose weight is outside the ±5 pp drift band, largest first.",
    columns=DRIFT_COLS,
)
def pm_ov_drift(p: Params) -> list[dict[str, Any]]:
    return _drift(p)


@widget(
    "pm_ov_actions",
    "Next Actions",
    "markdown",
    18,
    8,
    params=CTX_PM,
    sub=SUB,
    desc="Suggested next actions. Previews only: nothing is traded.",
)
def pm_ov_actions(p: Params) -> str:
    drift = [r for r in _drift(p) if "outside" in r["status"]]
    lines = [f"**Next actions** (grouped by {DIM_LABEL[_dim(p)].lower()})", ""]
    lines += [f"- Rebalance **{r['group']}**: {r['drift_pp']:+.1f} pp" for r in drift]
    lines += [
        "- Review 2 EXMP lots with missing basis before any sale",
        "- Harvest candidate: BND (loss, no wash-sale conflict)",
        "",
        "_Previews only. The Portfolio Manager never places orders._",
    ]
    return "\n".join(lines)


# === Buckets =================================================================
@widget(
    "pm_bk_list",
    "Buckets",
    "table",
    14,
    18,
    params=CTX_PM,
    sub=SUB,
    desc="Buckets for the selected pivot with value, weight and holding count.",
    columns=[
        col("bucket", "Bucket"),
        col("value", "Value", "money"),
        col("weight", "Weight", "pct"),
        col("holdings", "Holdings", "num"),
    ],
)
def pm_bk_list(p: Params) -> list[dict[str, Any]]:
    return [
        {"bucket": g, "value": amt(v, p), "weight": round(w, 4), "holdings": n}
        for g, v, w, n in _rollup(p)
    ]


@widget(
    "pm_bk_detail",
    "Bucket Detail",
    "markdown",
    26,
    18,
    params=CTX_PM,
    sub=SUB,
    desc="Detail of the largest bucket for the selected pivot: purpose, target, "
    "holdings and its profile/model.",
)
def pm_bk_detail(p: Params) -> str:
    roll = _rollup(p)
    if not roll:
        return "No buckets for this household and scope."
    g, v, w, n = roll[0]
    dim = _dim(p)
    members = [r["symbol"] for r in _holdings(p) if _key(r, dim) == g]
    target = TARGETS[dim].get(g)
    return "\n".join(
        [
            f"### {g}",
            f"Pivot: **{DIM_LABEL[dim]}** · {n} holdings · value **{money(v, p)}** "
            f"({w:.1%} of managed assets)",
            "",
            f"- Target weight: {target:.0%}" if target is not None else "- No target",
            "- Profile: Balanced · Model: Core 60/40 (synthetic)",
            f"- Holdings: {', '.join(members)}",
            "- Funding rule: new cash goes to the most underweight bucket first",
        ]
    )


@widget(
    "pm_bk_fan",
    "Goal Projection (fan)",
    "chart",
    20,
    12,
    params=CTX_PM,
    sub=SUB,
    desc="Projected value of the retirement goal bucket: median with a 10-90% band.",
)
def pm_bk_fan(p: Params) -> dict[str, Any]:
    start = sum(r["value"] for r in _holdings(p) if r["goal"] == "Retirement")
    years = list(range(2026, 2046, 2))
    mid = [start * 1.055**i for i in range(0, 20, 2)]
    lo = [m * (1 - 0.025 * i) for i, m in enumerate(mid)]
    hi = [m * (1 + 0.03 * i) for i, m in enumerate(mid)]
    traces = [
        {"x": years, "y": [round(v) for v in hi], "name": "90th pct", "mode": "lines"},
        {
            "x": years,
            "y": [round(v) for v in lo],
            "name": "10th pct",
            "mode": "lines",
            "fill": "tonexty",
        },
        {"x": years, "y": [round(v) for v in mid], "name": "Median", "mode": "lines"},
    ]
    return figure(traces, "Retirement bucket projection (USD, synthetic)")


@widget(
    "pm_bk_holdings",
    "Holdings by Bucket",
    "table",
    20,
    12,
    params=CTX_PM,
    sub=SUB,
    desc="Each holding with its goal, sleeve, account/tax bucket and tag.",
    columns=[
        col("symbol", "Symbol"),
        col("bucket", "Bucket (pivot)"),
        col("goal", "Goal"),
        col("sleeve", "Sleeve"),
        col("tax", "Account/tax"),
        col("tag", "Tag"),
        col("value", "Value", "money"),
    ],
)
def pm_bk_holdings(p: Params) -> list[dict[str, Any]]:
    dim = _dim(p)
    return [
        {
            "symbol": r["symbol"],
            "bucket": _key(r, dim),
            "goal": r["goal"],
            "sleeve": r["sleeve"],
            "tax": r["tax"],
            "tag": r["tag"],
            "value": amt(r["value"], p),
        }
        for r in sorted(_holdings(p), key=lambda r: -r["value"])
    ]


@widget(
    "pm_bk_sleeves",
    "Strategy Sleeves",
    "table",
    40,
    8,
    params=CTX_PM,
    sub=SUB,
    desc="Strategy sleeves: mandate, model and rebalancing rule.",
    columns=[
        col("sleeve", "Sleeve"),
        col("mandate", "Mandate"),
        col("model", "Model"),
        col("rule", "Rebalance rule"),
        col("weight", "Weight", "pct"),
    ],
)
def pm_bk_sleeves(p: Params) -> list[dict[str, Any]]:
    total = sum(r["value"] for r in _holdings(p)) or 1.0
    by: dict[str, float] = defaultdict(float)
    for r in _holdings(p):
        by[r["sleeve"]] += r["value"]
    mandate = {
        "Core equity": ("Broad market beta", "Core 60/40", "±5 pp band"),
        "Core bonds": ("Duration ballast", "Core 60/40", "±5 pp band"),
        "Target date": ("Glide path (fund-managed)", "TDF 2050", "fund rebalances"),
        "Satellite growth": ("Conviction names", "Growth tilt", "trim above 8%"),
        "Dividend income": ("Yield + quality", "Income model", "quarterly"),
        "Employer stock": ("ESPP / RSU", "None", "sell down to 5%"),
    }
    return [
        {
            "sleeve": s,
            "mandate": mandate[s][0],
            "model": mandate[s][1],
            "rule": mandate[s][2],
            "weight": round(v / total, 4),
        }
        for s, v in sorted(by.items(), key=lambda t: -t[1])
    ]


@widget(
    "pm_bk_location",
    "Asset Location (account/tax × asset class)",
    "table",
    40,
    12,
    params=CTX_PM,
    sub=SUB,
    desc="Where each asset class sits by account/tax bucket, for tax-aware location.",
    columns=[col("tax", "Account / tax bucket")]
    + [col(a.lower().replace(" ", "_"), a, "money") for a in ASSET_CLASSES],
)
def pm_bk_location(p: Params) -> list[dict[str, Any]]:
    grid: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in _holdings(p):
        grid[r["tax"]][r["asset"]] += r["value"]
    return [
        {
            "tax": t,
            **{a.lower().replace(" ", "_"): amt(row[a], p) for a in ASSET_CLASSES},
        }
        for t, row in sorted(grid.items())
    ]


@widget(
    "pm_bk_tags",
    "Tags",
    "table",
    40,
    8,
    params=CTX_PM,
    sub=SUB,
    desc="Your own tags across buckets (one holding can carry one tag here).",
    columns=[
        col("tag", "Tag"),
        col("holdings", "Holdings"),
        col("value", "Value", "money"),
    ],
)
def pm_bk_tags(p: Params) -> list[dict[str, Any]]:
    by: dict[str, list[Any]] = defaultdict(lambda: [[], 0.0])
    for r in _holdings(p):
        by[r["tag"]][0].append(r["symbol"])
        by[r["tag"]][1] += r["value"]
    return [
        {"tag": t, "holdings": ", ".join(s), "value": amt(v, p)}
        for t, (s, v) in sorted(by.items())
    ]


# === Profiles & Models =======================================================
PROFILES = [
    ("Conservative", 0.30, 0.60, 0.10, "-12%", "Near-term goals"),
    ("Balanced", 0.60, 0.35, 0.05, "-22%", "Retirement, Income"),
    ("Growth", 0.85, 0.12, 0.03, "-35%", "Growth"),
]


@widget(
    "pm_pr_profiles",
    "Risk Profiles",
    "table",
    40,
    8,
    params=CTX_PM,
    sub=SUB,
    desc="Risk profiles: equity/bond/cash mix, drawdown tolerance and the buckets "
    "that use each.",
    columns=[
        col("profile", "Profile"),
        col("equity", "Equity", "pct"),
        col("bonds", "Bonds", "pct"),
        col("cash", "Cash", "pct"),
        col("max_dd", "Drawdown tolerance"),
        col("used_by", "Used by"),
    ],
)
def pm_pr_profiles(_: Params) -> list[dict[str, Any]]:
    return [
        {"profile": n, "equity": e, "bonds": b, "cash": c, "max_dd": d, "used_by": u}
        for n, e, b, c, d, u in PROFILES
    ]


@widget(
    "pm_pr_assign",
    "Bucket → Profile → Model",
    "table",
    24,
    9,
    params=CTX_PM,
    sub=SUB,
    desc="Which profile and model portfolio each bucket of the selected pivot uses.",
    columns=[
        col("bucket", "Bucket"),
        col("profile", "Profile"),
        col("model", "Model"),
        col("owner", "Member"),
    ],
)
def pm_pr_assign(p: Params) -> list[dict[str, Any]]:
    profile = {"Near-term goals": "Conservative", "Growth": "Growth"}
    model = {"Conservative": "Capital preservation", "Growth": "Growth tilt"}
    out = []
    for g, *_ in _rollup(p):
        prof = profile.get(g, "Balanced")
        out.append(
            {
                "bucket": g,
                "profile": prof,
                "model": model.get(prof, "Core 60/40"),
                "owner": "Member A" if g != "Near-term goals" else "Joint",
            }
        )
    return out


@widget(
    "pm_pr_compare",
    "Profile Mix Comparison",
    "chart",
    16,
    9,
    params=CTX_PM,
    sub=SUB,
    desc="Equity / bonds / cash by profile.",
)
def pm_pr_compare(_: Params) -> dict[str, Any]:
    names = [r[0] for r in PROFILES]
    traces = [
        {"type": "bar", "x": names, "y": [r[i] * 100 for r in PROFILES], "name": lab}
        for i, lab in ((1, "Equity"), (2, "Bonds"), (3, "Cash"))
    ]
    return figure(traces, "Profile mix (%)", barmode="stack")


@widget(
    "pm_pr_models",
    "Model Portfolios",
    "table",
    24,
    8,
    params=CTX_PM,
    sub=SUB,
    desc="Model portfolios and their constituents (synthetic).",
    columns=[
        col("model", "Model"),
        col("constituents", "Constituents"),
        col("expense", "Expense ratio (%)", "num"),
    ],
)
def pm_pr_models(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "model": "Core 60/40",
            "constituents": "VTI 40 · VXUS 20 · BND 40",
            "expense": 0.04,
        },
        {
            "model": "Growth tilt",
            "constituents": "VTI 60 · VXUS 25 · BND 15",
            "expense": 0.05,
        },
        {"model": "Income model", "constituents": "SCHD 50 · BND 50", "expense": 0.05},
        {
            "model": "Capital preservation",
            "constituents": "BND 70 · cash 30",
            "expense": 0.03,
        },
    ]


@widget(
    "pm_pr_people",
    "Household Members",
    "table",
    16,
    8,
    params=CTX_PM,
    sub=SUB,
    desc="Household members and their roles (synthetic labels, no names).",
    columns=[col("member", "Member"), col("role", "Role"), col("buckets", "Buckets")],
)
def pm_pr_people(p: Params) -> list[dict[str, Any]]:
    rows = [{"member": "Member A", "role": "Owner", "buckets": "Retirement, Growth"}]
    if not sparse(p):
        rows.append({"member": "Member B", "role": "Co-owner", "buckets": "Income"})
        rows.append({"member": "Joint", "role": "Joint", "buckets": "Near-term goals"})
    return rows


# === Allocation & Drift ======================================================
@widget(
    "pm_al_matrix",
    "Allocation Matrix (pivot × asset class)",
    "table",
    40,
    9,
    params=CTX_PM,
    sub=SUB,
    desc="Rows follow the header's Group-by pivot; columns are asset classes.",
    columns=[col("group", "Group")]
    + [col(a.lower().replace(" ", "_"), a, "money") for a in ASSET_CLASSES]
    + [col("total", "Total", "money")],
)
def pm_al_matrix(p: Params) -> list[dict[str, Any]]:
    dim = _dim(p)
    grid: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in _holdings(p):
        grid[_key(r, dim)][r["asset"]] += r["value"]
    return [
        {
            "group": g,
            **{a.lower().replace(" ", "_"): amt(row[a], p) for a in ASSET_CLASSES},
            "total": amt(sum(row.values()), p),
        }
        for g, row in sorted(grid.items())
    ]


@widget(
    "pm_al_bands",
    "Drift vs Band",
    "chart",
    16,
    12,
    params=CTX_PM,
    sub=SUB,
    desc="Drift of each group against its ±5 pp band.",
)
def pm_al_bands(p: Params) -> dict[str, Any]:
    d = _drift(p)
    trace = {
        "type": "bar",
        "orientation": "h",
        "y": [r["group"] for r in d],
        "x": [r["drift_pp"] for r in d],
        "name": "Drift (pp)",
    }
    return figure([trace], "Drift (pp); band ±5", xaxis={"ticksuffix": " pp"})


@widget(
    "pm_al_rebal",
    "Rebalancing Proposal (preview only)",
    "table",
    24,
    12,
    params=CTX_PM,
    sub=SUB,
    desc="Tax-aware, cash-flow-first rebalancing proposal. PREVIEW ONLY: there is "
    "no order button and nothing is sent to any broker.",
    columns=[
        col("step", "Step", "num"),
        col("action", "Action"),
        col("symbol", "Symbol"),
        col("amount", "Amount", "money"),
        col("tax", "Est. tax", "money"),
        col("why", "Why"),
    ],
)
def pm_al_rebal(p: Params) -> list[dict[str, Any]]:
    k = scale(p)
    steps = [
        ("Direct new cash", "BND", 4_000, 0, "cash flow first: bonds underweight"),
        ("Sell (tax-deferred)", "TDF2050", 6_500, 0, "no tax in 401(k)"),
        ("Buy (tax-deferred)", "BND", 6_500, 0, "restore bond band"),
        ("Trim (taxable)", "NVDA", 3_000, 520, "satellite above 8% cap; LT lot"),
    ]
    return [
        {
            "step": i,
            "action": a,
            "symbol": s,
            "amount": amt(v * k, p),
            "tax": amt(t * k, p),
            "why": w,
        }
        for i, (a, s, v, t, w) in enumerate(steps, start=1)
    ]


# === Risk & Analytics ========================================================
@widget(
    "pm_rk_factor",
    "Factor Exposures",
    "chart",
    14,
    10,
    params=CTX_PM,
    sub=SUB,
    desc="Beta and style factor loadings of managed assets (synthetic).",
)
def pm_rk_factor(_: Params) -> dict[str, Any]:
    f = ["Market", "Size", "Value", "Momentum", "Quality", "Low vol"]
    trace = {"type": "bar", "x": f, "y": [0.92, -0.15, 0.08, 0.21, 0.18, -0.06]}
    return figure([trace], "Factor loadings")


@widget(
    "pm_rk_corr",
    "Correlation Matrix",
    "chart",
    13,
    10,
    params=CTX_PM,
    sub=SUB,
    desc="Pairwise return correlations of the largest holdings (synthetic).",
)
def pm_rk_corr(_: Params) -> dict[str, Any]:
    s = ["VTI", "VXUS", "BND", "NVDA", "EXMP"]
    z = [
        [1.0, 0.82, -0.1, 0.71, 0.55],
        [0.82, 1.0, -0.05, 0.58, 0.47],
        [-0.1, -0.05, 1.0, -0.12, -0.08],
        [0.71, 0.58, -0.12, 1.0, 0.49],
        [0.55, 0.47, -0.08, 0.49, 1.0],
    ]
    trace = {"type": "heatmap", "x": s, "y": s, "z": z, "zmin": -1, "zmax": 1}
    return figure([trace], "Correlation (1y daily)")


@widget(
    "pm_rk_dd",
    "Drawdown",
    "chart",
    20,
    10,
    params=CTX_PM,
    sub=SUB,
    desc="Drawdown of managed assets from the running peak.",
)
def pm_rk_dd(_: Params) -> dict[str, Any]:
    dd = [0, -1.2, -3.8, -2.1, -0.4, -5.6, -8.9, -6.2, -2.7, -1.1, -0.3, -1.9]
    trace = {"x": data.MONTHS, "y": dd, "mode": "lines", "fill": "tozeroy"}
    return figure([trace], "Drawdown (%)", yaxis={"ticksuffix": "%"})


@widget(
    "pm_rk_mc",
    "Goal Success Probability",
    "chart",
    20,
    10,
    params=CTX_PM,
    sub=SUB,
    desc="Monte Carlo probability that each goal bucket meets its target.",
)
def pm_rk_mc(_: Params) -> dict[str, Any]:
    goals = ["Retirement", "Growth", "Income", "Near-term goals"]
    trace = {"type": "bar", "x": goals, "y": [78, 64, 88, 93], "name": "P(success) %"}
    return figure([trace], "P(goal met) % (1,000 paths)", yaxis={"range": [0, 100]})


@widget(
    "pm_rk_stress",
    "Stress Scenarios",
    "table",
    40,
    8,
    params=CTX_PM,
    sub=SUB,
    desc="Estimated impact of historical and hypothetical shocks.",
    columns=[
        col("scenario", "Scenario"),
        col("impact_pct", "Impact (%)", "num"),
        col("impact", "Impact", "money"),
        col("worst", "Worst bucket"),
    ],
)
def pm_rk_stress(p: Params) -> list[dict[str, Any]]:
    total = sum(r["value"] for r in _holdings(p))
    shocks = [
        ("2008 GFC replay", -31.5, "Growth"),
        ("2020 Covid crash", -19.8, "Growth"),
        ("Rates +200 bp", -7.4, "Retirement"),
        ("Employer stock -50%", -4.1, "Near-term goals"),
    ]
    return [
        {"scenario": s, "impact_pct": i, "impact": amt(total * i / 100, p), "worst": w}
        for s, i, w in shocks
    ]


# === Performance & Attribution ===============================================
@widget(
    "pm_pf_twr",
    "TWR / MWR by Group",
    "table",
    24,
    10,
    params=CTX_PM,
    sub=SUB,
    desc="Time- and money-weighted returns per group of the selected pivot.",
    columns=[
        col("group", "Group"),
        col("twr_ytd", "TWR YTD (%)", "num"),
        col("mwr_ytd", "MWR YTD (%)", "num"),
        col("twr_1y", "TWR 1Y (%)", "num"),
    ],
)
def pm_pf_twr(p: Params) -> list[dict[str, Any]]:
    out = []
    for i, (g, *_r) in enumerate(_rollup(p)):
        base = 6.0 + (len(g) % 7) * 1.3 - i * 0.4
        out.append(
            {
                "group": g,
                "twr_ytd": round(base, 2),
                "mwr_ytd": round(base - 0.6, 2),
                "twr_1y": round(base + 2.1, 2),
            }
        )
    return out


@widget(
    "pm_pf_bench",
    "Benchmark Comparison",
    "chart",
    16,
    10,
    params=CTX_PM,
    sub=SUB,
    desc="Managed assets vs a blended 60/40 benchmark (growth of 100).",
)
def pm_pf_bench(_: Params) -> dict[str, Any]:
    port = [
        100,
        101.2,
        99.8,
        102.5,
        104.1,
        101.0,
        97.3,
        99.9,
        103.4,
        105.2,
        106.0,
        107.4,
    ]
    bench = [
        100,
        100.8,
        100.1,
        101.9,
        103.0,
        101.4,
        98.9,
        100.6,
        102.7,
        103.9,
        104.5,
        105.6,
    ]
    traces = [
        {"x": data.MONTHS, "y": port, "name": "Managed", "mode": "lines"},
        {"x": data.MONTHS, "y": bench, "name": "60/40 blend", "mode": "lines"},
    ]
    return figure(traces, "Growth of 100")


@widget(
    "pm_pf_income",
    "Income (dividends and interest)",
    "chart",
    20,
    10,
    params=CTX_PM,
    sub=SUB,
    desc="Monthly dividend and interest income.",
)
def pm_pf_income(p: Params) -> dict[str, Any]:
    k = scale(p)
    base = [210, 95, 480, 230, 110, 520, 240, 120, 560, 250, 125, 610]
    trace = {"type": "bar", "x": data.MONTHS, "y": [round(v * k) for v in base]}
    return figure([trace], "Income (USD)")


# === Tax Lots & Harvesting ===================================================
@widget(
    "pm_tx_kpis",
    "Gains Budget",
    "metric",
    40,
    4,
    params=CTX_PM,
    sub=SUB,
    desc="Realized short/long-term gains YTD, harvestable losses and the remaining "
    "gains budget.",
)
def pm_tx_kpis(p: Params) -> list[dict[str, Any]]:
    k = scale(p)
    return [
        metric("Realized ST gains YTD", money(1_240 * k, p)),
        metric("Realized LT gains YTD", money(8_910 * k, p)),
        metric("Harvestable losses", money(None if sparse(p) else 3_420 * k, p)),
        metric("Gains budget left", money(15_000 - 10_150 * k, p)),
    ]


@widget(
    "pm_tx_tlh",
    "Harvest Candidates (preview only)",
    "table",
    40,
    7,
    params=CTX_PM,
    sub=SUB,
    desc="Lots with unrealized losses, wash-sale flags and a replacement. Previews "
    "only: nothing is sold.",
    columns=[
        col("lot", "Lot"),
        col("symbol", "Symbol"),
        col("loss", "Unrealized loss", "money"),
        col("term", "Term"),
        col("wash_sale", "Wash-sale check"),
        col("replacement", "Replacement"),
    ],
)
def pm_tx_tlh(p: Params) -> list[dict[str, Any]]:
    if sparse(p):
        return []
    k = scale(p)
    return [
        {
            "lot": "L-BND-002",
            "symbol": "BND",
            "loss": amt(-2_310 * k, p),
            "term": "LT",
            "wash_sale": "✅ clear (no buys ±30 days)",
            "replacement": "AGG",
        },
        {
            "lot": "L-VXUS-003",
            "symbol": "VXUS",
            "loss": amt(-1_110 * k, p),
            "term": "ST",
            "wash_sale": "⚠️ dividend reinvest in 401(k) within 30 days",
            "replacement": "IXUS",
        },
    ]


# === Trading Accounts (walled off) ===========================================
@widget(
    "pm_tr_guard",
    "TRADING ACCOUNTS: walled off",
    "markdown",
    40,
    5,
    params=CTX,
    sub=SUB_TR,
    desc="Policy banner for the walled-off Trading Accounts tab.",
)
def pm_tr_guard(_: Params) -> str:
    return (
        "## 🧱 TRADING ACCOUNTS · WALLED OFF\n"
        "These accounts are **excluded from every bucket, drift and rebalancing "
        "view** above. **Paper**: simulated orders, each batch needs your approval. "
        "**Live IBKR**: a **read-only mirror** (positions, open orders, executions); "
        "there is no order ticket and no live order routing anywhere in this "
        "Workspace."
    )


@widget(
    "pm_tr_ibkr_kpis",
    "Live IBKR Mirror (read-only)",
    "metric",
    40,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Read-only mirror of the live IBKR account: net liquidation, cash, "
    "positions and last sync.",
)
def pm_tr_ibkr_kpis(p: Params) -> list[dict[str, Any]]:
    return [
        metric("Net liquidation", money(48_250, p)),
        metric("Cash", money(12_400, p)),
        metric("Positions", 4),
        metric("Last sync", "2026-11-30 16:05 ET"),
        metric("Mode", "READ-ONLY"),
    ]


@widget(
    "pm_tr_ibkr_pos",
    "Live IBKR Positions (read-only)",
    "table",
    40,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Positions mirrored from IBKR. Read-only.",
    columns=[
        col("symbol", "Symbol"),
        col("qty", "Qty", "num"),
        col("avg_cost", "Avg cost", "num"),
        col("market_value", "Market value", "money"),
        col("upnl", "Unrealized P&L", "money"),
    ],
)
def pm_tr_ibkr_pos(p: Params) -> list[dict[str, Any]]:
    rows = [("JPM", 40, 250.1, 10_756, 752), ("XOM", 60, 118.4, 6_756, -348)]
    rows += [("MSFT", 20, 470.2, 9_566, 162), ("NVDA", 50, 176.0, 9_105, 305)]
    return [
        {
            "symbol": s,
            "qty": q,
            "avg_cost": c,
            "market_value": amt(v, p),
            "upnl": amt(u, p),
        }
        for s, q, c, v, u in rows
    ]


@widget(
    "pm_tr_ibkr_orders",
    "Live IBKR Open Orders (view only)",
    "table",
    20,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Open orders as IBKR reports them. View only: no cancel, modify or submit.",
    columns=[
        col("order", "Order"),
        col("symbol", "Symbol"),
        col("side", "Side"),
        col("qty", "Qty", "num"),
        col("type", "Type"),
        col("status", "Status"),
    ],
)
def pm_tr_ibkr_orders(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "order": "IB-0001",
            "symbol": "XOM",
            "side": "SELL",
            "qty": 60,
            "type": "STP 109.50",
            "status": "Submitted (at broker)",
        }
    ]


@widget(
    "pm_tr_ibkr_exec",
    "Live IBKR Executions (read-only)",
    "table",
    20,
    6,
    params=CTX,
    sub=SUB_TR,
    desc="Recent executions as IBKR reports them.",
    columns=[
        col("time", "Time"),
        col("symbol", "Symbol"),
        col("side", "Side"),
        col("qty", "Qty", "num"),
        col("price", "Price", "num"),
    ],
)
def pm_tr_ibkr_exec(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "time": "2026-11-28 10:14",
            "symbol": "NVDA",
            "side": "BUY",
            "qty": 50,
            "price": 176.0,
        },
        {
            "time": "2026-11-26 15:41",
            "symbol": "MSFT",
            "side": "BUY",
            "qty": 20,
            "price": 470.2,
        },
    ]
