"""Portfolio Manager bucket widgets over the rollup engine (#1500, AC-09).

Served by the import-wizard backend (Document Import connection) behind its
bearer-token gate, under ``/pm/<view>``:

==================  ======================  =====================================
widget id           view                    output
==================  ======================  =====================================
``pm_ov_kpis``      ``kpis``                metric cards
``pm_ov_sunburst``  ``sunburst``            chart: goal -> sleeve -> holding
``pm_ov_groups``    ``groups``              chart: weight per bucket of the pivot
``pm_bk_list``      ``buckets``             table: bucket, value, weight, count
``pm_bk_detail``    ``bucket_detail``       markdown: one bucket (``bucket``)
``pm_bk_holdings``  ``holdings_by_bucket``  table: each holding and its buckets
``pm_bk_tags``      ``tags``                table: tag, holdings, value, weight
(no widget)         ``rollup``              JSON rollup document (AI, AC-10/16)
==================  ======================  =====================================

Every view honours the header's ``household_id`` (configured household),
``account_scope`` (all, taxable, retirement, cash), ``as_of`` (the config
version in force and the latest positions snapshot at that date) and
``group_by`` (goal, sleeve, account, tag). Table rows carry
``config_version``, ``config_as_of``, ``positions_as_of`` and ``status``
(``ok``, ``stale``, ``unknown``, ``unavailable``). Unknown values are null,
never 0. Unassigned holdings are a visible ``Unassigned`` row.

The Largest drift card (AC-10, #1501) is the first :func:`drift.drift_rows`
row with a drift on the ``group_by`` pivot (out of band first, then largest
absolute drift): its masked bucket and drift in pp. It is ``unknown`` only
when no bucket has a drift (no target bands, or unknown weights).
Harvestable losses (AC-15, #1506) are not built yet, so that card shows
``unknown``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any

from portfolio_utils.import_wizard.owner_config import DIMENSIONS

from . import drift, factor, goals, performance, rebalance, risk, stress
from .asset_class import COLUMNS
from .rollup import (
    ACCOUNT_SCOPES,
    DIMENSION_LABELS,
    UNASSIGNED,
    Group,
    Rollup,
    compute,
    mask_label,
    worst,
)

CATEGORY = "Portfolio Manager"

PARAMS: list[dict[str, Any]] = [
    {
        "paramName": "household_id",
        "label": "Household",
        "type": "text",
        "value": "",
        "show": False,
        "description": "Household (set in the context header). A store with one "
        "configured household always shows it.",
    },
    {
        "paramName": "account_scope",
        "label": "Accounts",
        "type": "text",
        "value": "all",
        "show": False,
        "description": "Account scope (set in the context header): all, taxable, "
        "retirement or cash accounts of the owner's register.",
        "options": [{"label": s, "value": s} for s in ACCOUNT_SCOPES],
    },
    {
        "paramName": "as_of",
        "label": "As of",
        "type": "date",
        "value": "",
        "show": False,
        "description": "Latest positions on or before this date, under the "
        "configuration in force at it (empty: today).",
    },
    {
        "paramName": "group_by",
        "label": "Group by",
        "type": "text",
        "value": "goal",
        "show": False,
        "description": "Portfolio Manager pivot (goal, sleeve, account or tag).",
        "options": [{"label": d, "value": d} for d in DIMENSIONS],
    },
]
BUCKET_PARAM = {
    "paramName": "bucket",
    "label": "Bucket",
    "type": "text",
    "value": "",
    "description": "Bucket of the selected pivot (empty: the largest).",
}


def _col(fld: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": fld, "headerName": header, **kw}


def _money(fld: str, header: str) -> dict[str, Any]:
    return _col(fld, header, cellDataType="number", formatterFn="int")


def _pct(fld: str, header: str) -> dict[str, Any]:
    return _col(fld, header, cellDataType="number", formatterFn="percent")


_META_DEFS = [
    _col("config_version", "Config version", cellDataType="number", width=90),
    _col("config_as_of", "Config as of", width=110),
    _col("positions_as_of", "Positions as of", width=110),
    _col("status", "Status", width=100),
]


def _spec(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    name: str,
    desc: str,
    wtype: str,
    view: str,
    size: tuple[int, int],
    sub: str,
    cols: list[dict[str, Any]] | None = None,
    params: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "name": name,
        "description": desc,
        "type": wtype,
        "endpoint": f"pm/{view}",
        "gridData": {"w": size[0], "h": size[1]},
        "params": params or PARAMS,
        "subCategory": sub,
    }
    if cols is not None:
        spec["data"] = {"table": {"showAll": True, "columnsDefs": cols + _META_DEFS}}
    return spec


OVERVIEW, BUCKETS = "Portfolio Manager · Overview", "Portfolio Manager · Buckets"
GROUP_COLS = [
    _col("bucket", "Bucket"),
    _money("value", "Market value"),
    _pct("weight", "Weight"),
    _col("holdings", "Holdings", cellDataType="number"),
    _col("unknown_values", "Unknown values", cellDataType="number"),
]

ROLLUP_WIDGETS: dict[str, dict[str, Any]] = {
    "pm_ov_kpis": _spec(
        "Managed Assets KPIs",
        "Managed assets, buckets on the selected pivot, unassigned holdings, the "
        "configuration version, largest drift and harvestable losses.",
        "metric",
        "kpis",
        (40, 9),
        OVERVIEW,
    ),
    "pm_ov_sunburst": _spec(
        "Managed Assets: Goal → Sleeve → Holding",
        "Sunburst of managed assets: goal bucket, then strategy sleeve, then "
        "holding (Unassigned where the owner has not mapped one).",
        "chart",
        "sunburst",
        (20, 15),
        OVERVIEW,
    ),
    "pm_ov_groups": _spec(
        "Rollup by Group-by",
        "Weight of each bucket on the header's Group-by pivot, Unassigned included.",
        "chart",
        "groups",
        (20, 15),
        OVERVIEW,
    ),
    "pm_bk_list": _spec(
        "Buckets",
        "Buckets of the selected pivot with market value, weight and holding "
        "count; the Unassigned row lists holdings the owner has not mapped.",
        "table",
        "buckets",
        (14, 18),
        BUCKETS,
        GROUP_COLS + [_col("symbols", "Symbols", width=200)],
    ),
    "pm_bk_detail": _spec(
        "Bucket Detail",
        "One bucket of the selected pivot (default: the largest): value, weight, "
        "holdings, status and configuration version.",
        "markdown",
        "bucket_detail",
        (26, 18),
        BUCKETS,
        params=PARAMS + [BUCKET_PARAM],
    ),
    "pm_bk_holdings": _spec(
        "Holdings by Bucket",
        "Each holding with its bucket on the pivot, goal, sleeve, account tax "
        "type and tag (mapped = has a holding-map entry).",
        "table",
        "holdings_by_bucket",
        (20, 12),
        BUCKETS,
        [
            _col("symbol", "Symbol"),
            _col("account", "Account"),
            _col("bucket", "Bucket (pivot)"),
            _col("goal", "Goal"),
            _col("sleeve", "Sleeve"),
            _col("tax_type", "Tax type"),
            _col("tag", "Tag"),
            _money("value", "Market value"),
            _col("mapped", "Mapped"),
        ],
    ),
    "pm_bk_tags": _spec(
        "Tags",
        "The owner's tags across buckets: holdings, market value and weight "
        "(Unassigned: holdings without a tag).",
        "table",
        "tags",
        (40, 8),
        BUCKETS,
        GROUP_COLS + [_col("symbols", "Holdings", width=240)],
    ),
}
# Allocation, drift and asset location (#1501, AC-10), served by pm.drift.
ALLOC = "Portfolio Manager · Allocation & Drift"
PLANS = "Plans & Goals"
NO_PIVOT = [p for p in PARAMS if p["paramName"] != "group_by"]
_CLASS_DEFS = [_money(c, c.capitalize()) for c in COLUMNS] + [
    _money("total", "Total"),
    _col("unknown_values", "Unknown values", cellDataType="number"),
    _col("classification", "Classification", width=110),
]
_DRIFT_DEFS = [
    _col("group", "Group"),
    _pct("actual", "Actual"),
    _pct("target", "Target"),
    _col("drift_pp", "Drift (pp)", cellDataType="number"),
    _col("band_pp", "Band ± (pp)", cellDataType="number"),
    _col("band_source", "Band source", width=100),
    _col("band_status", "Drift status", width=110),
]
DRIFT_WIDGETS: dict[str, dict[str, Any]] = {
    "pm_ov_drift": _spec(
        "Drift Alerts",
        "Each bucket of the Group-by pivot against its target band (owner band, "
        "or ±5 pp labelled default): out of band first, largest drift first.",
        "table",
        "drift",
        (22, 8),
        OVERVIEW,
        _DRIFT_DEFS,
    ),
    "pm_al_matrix": _spec(
        "Allocation Matrix (pivot × asset class)",
        "Market value per Group-by bucket and asset class; funds nobody "
        "classified are 'unclassified'. Rows sum to the Total row.",
        "table",
        "allocation_matrix",
        (40, 9),
        ALLOC,
        [_col("group", "Group")] + _CLASS_DEFS,
    ),
    "pm_al_bands": _spec(
        "Drift vs Band",
        "Drift (pp) of each Group-by bucket against its band (owner band or "
        "the ±5 pp default).",
        "chart",
        "drift_bands",
        (16, 12),
        ALLOC,
    ),
    "pm_bk_location": _spec(
        "Asset Location (account/tax × asset class)",
        "Market value per account tax bucket and asset class, for tax-aware "
        "asset location. Rows sum to the Total row.",
        "table",
        "asset_location",
        (40, 12),
        BUCKETS,
        [_col("tax_bucket", "Account / tax bucket")] + _CLASS_DEFS,
        params=NO_PIVOT,
    ),
    "adv_plan_drift": dict(
        _spec(
            "Target Allocation & Drift",
            "Household asset-class mix vs the owner's asset-class targets; drift "
            "beyond the band (default ±5 pp) is flagged.",
            "chart",
            "target_drift",
            (16, 10),
            PLANS,
            params=NO_PIVOT,
        ),
        endpoint="advisor/target_drift",
    ),
}

# Rebalancing proposal and next actions (#1507, AC-16): PREVIEW ONLY.
REBALANCE_WIDGETS: dict[str, dict[str, Any]] = {
    "pm_al_rebal": _spec(
        "Rebalancing Proposal (preview only)",
        "Trades that bring out-of-band buckets back to target: new cash first, "
        "then tax-advantaged accounts, then the lowest-gain taxable lots (owner "
        "opt-in; wash-sale and gains-budget aware). PREVIEW ONLY: no order "
        "button, nothing is sent to any broker.",
        "table",
        "rebalance_preview",
        (24, 12),
        ALLOC,
        [
            _col("step", "Step", cellDataType="number", width=70),
            _col("action", "Action"),
            _col("account", "Account"),
            _col("group", "Bucket"),
            _col("symbol", "Symbol", width=90),
            _money("amount", "Amount"),
            _money("realized_gain", "Realized gain"),
            _money("est_tax", "Est. tax"),
            _col("tax_note", "Tax note"),
            _col("wash_sale", "Wash sale"),
            _col("reason", "Why"),
        ],
    ),
    "pm_ov_actions": _spec(
        "Next Actions",
        "Ranked actions: out-of-band drift, lots without basis, harvest "
        "candidates and stale sources. Previews only: nothing is traded.",
        "table",
        "next_actions",
        (18, 8),
        OVERVIEW,
        [
            _col("rank", "#", cellDataType="number", width=60),
            _col("rule", "Rule", width=110),
            _col("action", "Action"),
            _col("detail", "Detail"),
        ],
    ),
}

PERF = "Portfolio Manager · Performance & Attribution"
PERIOD_PARAM = {
    "paramName": "period",
    "label": "Period",
    "type": "text",
    "value": performance.DEFAULT_PERIOD,
    "description": "Return period ending at the as-of date (mtd, qtd, ytd, 1y, "
    "3y or all snapshots).",
    "options": [{"label": p, "value": p} for p in performance.PERIODS],
}
BLEND_PARAM = {
    "paramName": "blend",
    "label": "Benchmark blend",
    "type": "text",
    "value": "",
    "description": "Benchmark as SYMBOL:weight pairs, e.g. SPY:60,AGG:40 (empty: "
    "the owner's configured benchmark, else 60/40 SPY/AGG).",
}
_PERF_DEFS = [
    _col("group", "Group"),
    _pct("twr", "TWR"),
    _pct("mwr", "MWR"),
    _pct("mwr_annualized", "MWR (annualized)"),
    _pct("benchmark_return", "Benchmark"),
    _pct("excess", "TWR − benchmark"),
    _col("benchmark", "Benchmark blend"),
    _col("benchmark_basis", "Benchmark basis", width=110),
    _money("net_flows", "Net flows"),
    _money("start_value", "Start value"),
    _money("end_value", "End value"),
    _col("measured_from", "From", width=100),
    _col("measured_to", "To", width=100),
    _col("flow_coverage", "Flows", width=120),
    _col("benchmark_status", "Benchmark status", width=110),
    _col("status", "Status", width=100),
]
PERFORMANCE_WIDGETS: dict[str, dict[str, Any]] = {
    "pm_pf_twr": dict(
        _spec(
            "TWR / MWR by Group",
            "Time-weighted (linked Modified Dietz) and money-weighted (XIRR) "
            "returns per Group-by bucket over the period, with the benchmark "
            "return and the excess. Flows come from the imported Fidelity "
            "history; without it MWR is unknown and TWR is value-only.",
            "table",
            "returns",
            (24, 10),
            PERF,
            params=PARAMS + [PERIOD_PARAM, BLEND_PARAM],
        ),
        data={"table": {"showAll": True, "columnsDefs": _PERF_DEFS}},
    ),
    "pm_pf_bench": _spec(
        "Benchmark Comparison",
        "Managed assets (or one bucket) vs the benchmark blend, growth of 100 "
        "from the start of the period.",
        "chart",
        "benchmark",
        (16, 10),
        PERF,
        params=PARAMS + [PERIOD_PARAM, BLEND_PARAM, BUCKET_PARAM],
    ),
}

# Risk analytics on real holdings (#1503, AC-12), served by pm.risk.
RISK = "Portfolio Manager · Risk & Analytics"
LEVEL_PARAM = {
    "paramName": "level",
    "label": "Level",
    "type": "text",
    "value": "bucket",
    "description": "Correlate the Group-by buckets, or the largest holdings.",
    "options": [{"label": lv, "value": lv} for lv in risk.LEVELS],
}
RISK_WIDGETS: dict[str, dict[str, Any]] = {
    "pm_rk_corr": _spec(
        "Correlation Matrix",
        "Pairwise correlation of 1y daily returns of the Group-by buckets (or the "
        "largest holdings), at current weights; unknown where history is short.",
        "chart",
        "risk_correlation",
        (13, 10),
        RISK,
        params=PARAMS + [LEVEL_PARAM],
    ),
    "pm_rk_dd": _spec(
        "Drawdown",
        "Drawdown from the running peak of managed assets (Total) and each "
        "Group-by bucket: today's holdings at current weights over 1y of daily "
        "closes; partial/unknown when prices are missing.",
        "chart",
        "risk_drawdown",
        (20, 10),
        RISK,
    ),
    "pm_rk_factor": _spec(
        "Factor Exposures",
        "OLS betas of each Group-by bucket and the Total on market (SPY), size "
        "(IWM-SPY) and value (IWD-IWF) over 1y of daily split-adjusted price "
        "returns, with R² and the observation count; unknown below 60 returns.",
        "table",
        "risk_factors",
        (14, 10),
        RISK,
        [
            _col("series", "Series"),
            _col("beta_market", "Beta market", cellDataType="number"),
            _col("beta_size", "Beta size", cellDataType="number"),
            _col("beta_value", "Beta value", cellDataType="number"),
            _col("r2", "R²", cellDataType="number"),
            _col("observations", "Observations", cellDataType="number"),
            _col("status", "Status", width=90),
            _col("reason", "Reason", width=220),
            _col("basis", "Basis", width=220),
        ],
    ),
    "pm_rk_stress": _spec(
        "Stress Scenarios",
        "Owner-defined and labelled default shocks per asset class or symbol "
        "applied to current holdings; holdings with no matching shock are "
        "'not shocked', never 0.",
        "table",
        "risk_stress",
        (40, 8),
        RISK,
        [
            _col("scenario", "Scenario", width=200),
            _col("source", "Source", width=80),
            _money("impact", "Impact"),
            _col("impact_pct", "Impact (%)", cellDataType="number"),
            _money("shocked_value", "Shocked value"),
            _money("not_shocked_value", "Not shocked value"),
            _col("worst", "Worst bucket"),
            _col("status", "Status", width=90),
            _col("reason", "Reason", width=220),
        ],
    ),
}

# Goals, funding progress and Monte Carlo projections (#1504, AC-13), served
# by pm.goals. Projections, not advice.
GOAL_PARAM = {
    "paramName": "goal",
    "label": "Goal",
    "type": "text",
    "value": "",
    "description": "Goal to project (empty: the first projectable goal by "
    "priority).",
}
_GOAL_DEFS = [
    _col("goal", "Goal"),
    _col("priority", "Priority", cellDataType="number", width=80),
    _money("target", "Target"),
    _col("target_date", "Target date", width=110),
    _money("current", "Funded value"),
    _col("funded_pct", "Funded (%)", cellDataType="number", width=100),
    _money("monthly_contribution", "Monthly contribution"),
    _col("contribution_source", "Contribution source", width=120),
    _money("p10", "P10 at target date"),
    _money("p50", "P50 at target date"),
    _money("p90", "P90 at target date"),
    _col("success_pct", "P(goal met) (%)", cellDataType="number", width=110),
    _col("on_track", "On track", width=90),
    _col("status", "Goal status", width=130),
    _col("reason", "Reason", width=220),
    _col("expected_return_pct", "Return assumption (%)", cellDataType="number"),
    _col("volatility_pct", "Volatility assumption (%)", cellDataType="number"),
    _col("mix_source", "Mix source", width=120),
    _col("assumptions_version", "Assumptions version", width=170),
    _col("data_status", "Data status", width=100),
    _col("basis", "Basis", width=150),
]


def _goal_spec(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    name: str,
    desc: str,
    wtype: str,
    view: str,
    size: tuple[int, int],
    sub: str,
    endpoint: str,
    params: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    spec = _spec(name, desc, wtype, view, size, sub, params=params or NO_PIVOT)
    spec["endpoint"] = endpoint
    return spec


_PROJ_NOTE = (
    " Projection, not advice: seeded Monte Carlo under labelled capital-market "
    "assumptions (owner-editable), nominal, before taxes and fees."
)
GOAL_WIDGETS: dict[str, dict[str, Any]] = {
    "adv_plan_goals": dict(
        _goal_spec(
            "Goals",
            "The owner's goals with funding progress (goal buckets and linked "
            "assets), P10/P50/P90 at the target date and the probability of "
            "meeting the target. Unfunded or unknown goals say so." + _PROJ_NOTE,
            "table",
            "goals",
            (24, 8),
            PLANS,
            "advisor/goals",
        ),
        data={"table": {"showAll": True, "columnsDefs": _GOAL_DEFS}},
    ),
    "adv_plan_goal_chart": _goal_spec(
        "Goal Progress",
        "Funded % of each goal's target (current goal-bucket and linked asset "
        "values); goals with unknown funding are named, never drawn as 0.",
        "chart",
        "goal_progress",
        (16, 8),
        PLANS,
        "advisor/goal_progress",
    ),
    "adv_plan_retirement": _goal_spec(
        "Retirement Projection",
        "P10/P50/P90 bands of the retirement goal's funded value to its target "
        "date." + _PROJ_NOTE,
        "chart",
        "retirement_projection",
        (24, 10),
        PLANS,
        "advisor/retirement_projection",
    ),
    "pm_bk_fan": _goal_spec(
        "Goal Projection (fan)",
        "Projected value of one goal bucket: median with a 10-90% band and the "
        "target." + _PROJ_NOTE,
        "chart",
        "goal_fan",
        (20, 12),
        BUCKETS,
        "pm/goal_fan",
        params=NO_PIVOT + [GOAL_PARAM],
    ),
    "pm_rk_mc": _goal_spec(
        "Goal Success Probability",
        "Monte Carlo probability that each goal meets its target by its date; "
        "goals that cannot be projected are named with the reason." + _PROJ_NOTE,
        "chart",
        "goal_success",
        (20, 10),
        RISK,
        "pm/goal_success",
    ),
}

VIEWS = (
    "kpis",
    "sunburst",
    "groups",
    "buckets",
    "bucket_detail",
    "holdings_by_bucket",
    "tags",
    "rollup",
)


def widgets_manifest_entries() -> dict[str, dict[str, Any]]:
    """Manifest entries for the import-wizard backend's widgets.json."""
    out = {
        wid: dict(spec, category=CATEGORY, source="pm-rollup")
        for wid, spec in ROLLUP_WIDGETS.items()
    }
    out.update(
        {
            wid: dict(spec, category=CATEGORY, source="pm-drift")
            for wid, spec in DRIFT_WIDGETS.items()
        }
    )
    out.update(
        {
            wid: dict(spec, category=CATEGORY, source="pm-rebalance")
            for wid, spec in REBALANCE_WIDGETS.items()
        }
    )
    out.update(
        {
            wid: dict(spec, category=CATEGORY, source="pm-performance")
            for wid, spec in PERFORMANCE_WIDGETS.items()
        }
    )
    out.update(
        {
            wid: dict(spec, category=CATEGORY, source="pm-risk")
            for wid, spec in RISK_WIDGETS.items()
        }
    )
    out.update(
        {
            wid: dict(spec, category=CATEGORY, source="pm-goals")
            for wid, spec in GOAL_WIDGETS.items()
        }
    )
    return out


def _as_of(value: str) -> str:
    text = (value or "").strip()
    day = date.fromisoformat(text[:10]) if text else datetime.now(timezone.utc).date()
    return day.isoformat()


GROUP_COLS_FIELDS = (
    "bucket",
    "value",
    "weight",
    "holdings",
    "unknown_values",
    "symbols",
)


def _rows(result: Rollup, groups: list[Group]) -> list[dict[str, Any]]:
    meta = result.meta()
    if not groups:
        return [
            dict.fromkeys(GROUP_COLS_FIELDS)
            | {"bucket": f"(no holdings: {result.status})"}
            | meta
        ]
    return [
        g.as_dict() | meta | {"status": worst([g.status, result.config_status])}
        for g in groups
    ]


def _figure(traces: list[dict[str, Any]], title: str, **layout: Any) -> dict[str, Any]:
    return {"data": traces, "layout": {"title": {"text": title}, **layout}}


def _caption(result: Rollup) -> str:
    return (
        f"config v{result.config_version or '?'} · positions "
        f"{result.positions_as_of or 'none'} · {result.status}"
    )


def _largest_drift(
    result: Rollup, config: dict[str, list[dict[str, Any]]] | None
) -> str:
    for row in drift.drift_rows(result, config or {}):
        if row["drift_pp"] is not None:
            return f"{row['group']} {row['drift_pp']:+.2f} pp"
    return "unknown"


def _kpis(
    result: Rollup,
    _params: dict[str, str],
    config: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    un = result.unassigned
    total = result.total_value
    cards: list[dict[str, Any]] = [
        {
            "label": "Managed assets",
            "value": f"{total:,.0f}" if total is not None else "unknown",
        },
        {
            "label": f"Buckets ({DIMENSION_LABELS[result.group_by]})",
            "value": len(result.groups),
        },
        {
            "label": "Unassigned holdings",
            "value": un.holdings if un else 0,
            "delta": f"{un.weight:.1%}" if un and un.weight is not None else None,
        },
        {"label": "Largest drift", "value": _largest_drift(result, config)},
        {"label": "Harvestable losses", "value": "unknown"},
        {
            "label": "Config version",
            "value": result.config_version if result.config_version else "unknown",
        },
        {"label": "Status", "value": result.status},
    ]
    return [{k: v for k, v in c.items() if v is not None} for c in cards]


def _sunburst(result: Rollup, _params: dict[str, str]) -> dict[str, Any]:
    # Opaque ids (n0, n1, ...): masked path-like ids could collide. Only the
    # labels carry (masked) names.
    ids: list[str] = []
    labels: list[str | None] = []
    parents: list[str] = []
    values: list[float] = []
    nodes: dict[tuple[str, ...], str] = {}

    def add(label: str | None, parent: str, value: float) -> str:
        ids.append(f"n{len(ids)}")
        labels.append(label)
        parents.append(parent)
        values.append(value)
        return ids[-1]

    for h in result.holdings:
        if h.value is None:
            continue
        goal, sleeve = h.bucket("goal"), h.bucket("sleeve")
        if (goal,) not in nodes:
            nodes[(goal,)] = add(mask_label(goal), "", 0)
        if (goal, sleeve) not in nodes:
            nodes[(goal, sleeve)] = add(mask_label(sleeve), nodes[(goal,)], 0)
        add(h.symbol, nodes[(goal, sleeve)], h.value)
    trace = {
        "type": "sunburst",
        "ids": ids,
        "labels": labels,
        "parents": parents,
        "values": values,
        "branchvalues": "remainder",
    }
    return _figure([trace], f"Managed assets by goal and sleeve · {_caption(result)}")


def _groups(result: Rollup, _params: dict[str, str]) -> dict[str, Any]:
    groups = result.all_groups()
    trace = {
        "type": "bar",
        "x": [mask_label(g.name) for g in groups],
        "y": [
            round(g.weight * 100, 2) if g.weight is not None else None for g in groups
        ],
        "name": "Weight %",
    }
    label = DIMENSION_LABELS[result.group_by].lower()
    return _figure(
        [trace],
        f"Weight by {label} (%) · {_caption(result)}",
        yaxis={"ticksuffix": "%"},
    )


def _buckets(result: Rollup, _params: dict[str, str]) -> list[dict[str, Any]]:
    return _rows(result, result.all_groups())


def _detail(result: Rollup, params: dict[str, str]) -> str:
    wanted = (params.get("bucket") or "").strip()
    groups = result.all_groups()
    group = result.group(wanted) if wanted else (groups[0] if groups else None)
    if group is None:
        what = "this bucket is not on the selected pivot" if wanted else "no holdings"
        return f"No bucket to show ({what}). Status: **{result.status}**."
    members = [h for h in result.holdings if h.bucket(result.group_by) == group.name]
    value = f"{group.value:,.0f}" if group.value is not None else "unknown"
    weight = f"{group.weight:.1%}" if group.weight is not None else "unknown"
    lines = [
        f"### {mask_label(group.name)}",
        f"Pivot: **{DIMENSION_LABELS[result.group_by]}** · {group.holdings} "
        f"holdings · market value **{value}** ({weight} of managed assets)",
        "",
        f"- Status: {worst([group.status, result.config_status])}"
        + (f" ({group.unknown_values} unknown values)" if group.unknown_values else ""),
        f"- Configuration: v{result.config_version or '?'} as of "
        f"{result.config_as_of or 'none'}; positions as of "
        f"{result.positions_as_of or 'none'}",
        "- Holdings: "
        + (", ".join(f"{h.symbol} ({h.account})" for h in members) or "none"),
    ]
    if group.name == UNASSIGNED:
        lines.append(
            "- These holdings have no mapping on this pivot: add them to "
            "`holding_map.csv` (or the account register) and re-import."
        )
    return "\n".join(lines)


def _holdings(result: Rollup, _params: dict[str, str]) -> list[dict[str, Any]]:
    meta = result.meta()
    rows = [
        h.as_dict(result.group_by) | meta | {"status": h.status}
        for h in sorted(result.holdings, key=lambda h: -(h.value or 0.0))
    ]
    return rows or [{"symbol": f"(no holdings: {result.status})"} | meta]


def _tags(result: Rollup, _params: dict[str, str]) -> list[dict[str, Any]]:
    return _buckets(result if result.group_by == "tag" else result.pivot("tag"), {})


def _rollup_doc(result: Rollup, _params: dict[str, str]) -> dict[str, Any]:
    return result.as_dict()


_RENDER: dict[str, Callable[[Rollup, dict[str, str]], Any]] = {
    "kpis": _kpis,
    "sunburst": _sunburst,
    "groups": _groups,
    "buckets": _buckets,
    "bucket_detail": _detail,
    "holdings_by_bucket": _holdings,
    "tags": _tags,
    "rollup": _rollup_doc,
}


def render(target: Any, view: str, params: dict[str, str]) -> Any:
    """Output of one view. KeyError: unknown view; ValueError: bad params."""
    if view in drift.VIEWS:
        return drift.render(target, view, params)
    if view in rebalance.VIEWS:
        return rebalance.render(target, view, params)
    if view in performance.VIEWS:
        return performance.render(target, view, params)
    if view in risk.VIEWS:
        return risk.render(target, view, params)
    if view in factor.VIEWS:
        return factor.render(target, view, params)
    if view in stress.VIEWS:
        return stress.render(target, view, params)
    if view in goals.VIEWS:
        return goals.render(target, view, params)
    if view not in _RENDER:
        raise KeyError(view)
    if view == "kpis":
        inputs, result = drift.compute(target, params)
        return _kpis(result, params, inputs.config)
    result = compute(
        target,
        group_by=params.get("group_by", ""),
        as_of=_as_of(params.get("as_of", "")),
        household_id=params.get("household_id", ""),
        account_scope=params.get("account_scope", ""),
    )
    return _RENDER[view](result, params)
