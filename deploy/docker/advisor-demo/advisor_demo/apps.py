"""apps.json: the curated Personal Financial Advisor app plus advanced apps.

Layouts use Workspace's 40-column grid. Widgets are shelf-packed left to right
in the order listed; each tab starts with the context bar so household, scope,
as-of date and scenario are always visible. Shared context is linked with
parameter groups, so changing it on one widget changes it on every widget of
the app.
"""

from __future__ import annotations

from typing import Any

from .agent import AGENT_ID
from .registry import PARAM_SPECS
from .widgets import REGISTRY

GRID_COLS = 40

PROMPTS = [
    "Explain what changed in net worth this month",
    "How concentrated is my portfolio?",
    "What is missing for the 2026 tax estimate?",
    "What needs my review today?",
]

# app name -> (description, [(tab id, tab name, [widget ids])])
APPS: list[tuple[str, str, list[tuple[str, str, list[str]]]]] = [
    (
        "Personal Financial Advisor",
        "Curated daily view of a FICTIONAL demo household: reconciled totals, accounts, "
        "document review, portfolio, tax, plans, reports and health. Synthetic data; "
        "the right-side assistant is a mock that echoes the context it receives.",
        [
            (
                "overview",
                "Overview",
                [
                    "adv_context_bar",
                    "adv_ov_kpis",
                    "adv_ov_coverage",
                    "adv_ov_networth",
                    "adv_ov_cashflow",
                    "adv_ov_allocation",
                    "adv_ov_obligations",
                    "adv_ov_attention",
                    "adv_ai_context",
                ],
            ),
            (
                "accounts",
                "Accounts",
                [
                    "adv_context_bar",
                    "adv_acct_kpis",
                    "adv_ai_context",
                    "adv_acct_table",
                    "adv_acct_recon",
                    "adv_acct_refresh_log",
                    "adv_acct_history",
                ],
            ),
            (
                "documents",
                "Documents & Review",
                [
                    "adv_context_bar",
                    "adv_doc_kpis",
                    "adv_ai_context",
                    "adv_doc_review",
                    "adv_doc_evidence",
                    "adv_doc_queue",
                    "adv_doc_missing",
                    "adv_doc_duplicates",
                    "adv_doc_lineage",
                ],
            ),
            (
                "portfolio",
                "Portfolio",
                [
                    "adv_context_bar",
                    "adv_pf_kpis",
                    "adv_ai_context",
                    "adv_pf_holdings",
                    "adv_pf_sector",
                    "adv_pf_concentration",
                    "adv_pf_performance",
                    "adv_pf_brinson",
                    "adv_pf_whatif",
                    "adv_pf_taxlots",
                ],
            ),
            (
                "tax",
                "Tax & Retirement",
                [
                    "adv_context_bar",
                    "adv_tax_kpis",
                    "adv_ai_context",
                    "adv_tax_compare",
                    "adv_tax_missing",
                    "adv_tax_brackets",
                    "adv_tax_payments",
                    "adv_tax_contrib",
                ],
            ),
            (
                "plans",
                "Plans & Goals",
                [
                    "adv_context_bar",
                    "adv_plan_goals",
                    "adv_plan_goal_chart",
                    "adv_plan_retirement",
                    "adv_plan_drift",
                    "adv_plan_espp",
                    "adv_plan_vesting",
                    "adv_ai_context",
                ],
            ),
            (
                "reports",
                "Reports",
                [
                    "adv_context_bar",
                    "adv_rep_list",
                    "adv_rep_manifest",
                    "adv_rep_preview",
                    "adv_rep_approvals",
                    "adv_ai_context",
                ],
            ),
            (
                "settings",
                "Settings & Health",
                [
                    "adv_context_bar",
                    "adv_set_cache",
                    "adv_set_sources",
                    "adv_set_access",
                    "adv_set_models",
                    "adv_set_backup",
                    "adv_ai_context",
                ],
            ),
        ],
    ),
    (
        "Advanced - Portfolio Intelligence",
        "Alerts, ownership, ETF X-ray and index membership for the demo book (synthetic).",
        [
            (
                "alerts",
                "Alerts",
                ["adv_context_bar", "pi_alerts", "pi_alert_rules", "adv_ai_context"],
            ),
            (
                "ownership",
                "Ownership",
                [
                    "adv_context_bar",
                    "pi_institutional",
                    "pi_insider",
                    "pi_congress",
                    "pi_nport",
                    "pi_plan_blocked",
                ],
            ),
            (
                "xray",
                "ETF X-ray & Index",
                [
                    "adv_context_bar",
                    "pi_etf_xray",
                    "pi_etf_overlap",
                    "pi_index_constituents",
                ],
            ),
        ],
    ),
    (
        "Advanced - Stock Research",
        "Deep dive on one ticker: profile, fundamentals, valuation, technicals and the "
        "P7 verdict, plus ticker comparison (synthetic).",
        [
            (
                "profile",
                "Profile & Fundamentals",
                [
                    "adv_context_bar",
                    "sr_profile",
                    "sr_kpis",
                    "sr_financials",
                    "sr_quality",
                ],
            ),
            (
                "valuation",
                "Valuation & Technicals",
                [
                    "adv_context_bar",
                    "sr_peers",
                    "sr_valuation",
                    "sr_technicals",
                    "adv_ai_context",
                ],
            ),
            (
                "verdict",
                "Verdict & Compare",
                ["adv_context_bar", "sr_verdict", "tt_votes", "sr_compare"],
            ),
        ],
    ),
    (
        "Advanced - TechTrade",
        "Segment screener, movers, confluence signals and paper trade plans with approval "
        "gates. Demo only; live routing out of scope.",
        [
            (
                "screener",
                "Screener & Movers",
                ["tt_banner", "adv_context_bar", "tt_screener", "tt_movers"],
            ),
            (
                "confluence",
                "Confluence",
                ["tt_banner", "adv_context_bar", "tt_confluence", "tt_votes"],
            ),
            (
                "plans",
                "Trade Plans & Batches",
                ["tt_banner", "adv_context_bar", "tt_plans", "tt_batches"],
            ),
        ],
    ),
    (
        "Advanced - Intraday Paper Trading",
        "Paper session status, positions with bracket exits, risk gates G1-G8, journal, "
        "EOD report and validate verdict (synthetic).",
        [
            (
                "session",
                "Session",
                ["tt_banner", "id_session", "id_snapshot", "id_alerts_mgr"],
            ),
            (
                "positions",
                "Positions & Risk",
                ["tt_banner", "id_positions", "id_risk_gates", "id_sector_counts"],
            ),
            (
                "journal",
                "Journal & EOD",
                ["tt_banner", "id_journal", "id_replay", "id_eod", "id_validate"],
            ),
        ],
    ),
    (
        "Advanced - Backtesting & Validation",
        "Reviewed-strategy backtests, walk-forward/CPCV, PBO/DSR verdicts, regimes and the "
        "analysis-to-Nautilus input placeholder (synthetic).",
        [
            (
                "backtests",
                "Backtests",
                ["adv_context_bar", "bt_verdicts", "bt_runs", "bt_equity"],
            ),
            (
                "validation",
                "Walk-forward & CPCV",
                ["adv_context_bar", "bt_walkforward", "bt_cpcv"],
            ),
            (
                "regimes",
                "Regimes & Nautilus",
                ["adv_context_bar", "bt_regime", "bt_nautilus"],
            ),
        ],
    ),
    (
        "Advanced - Data & Operations",
        "Admin view: cache coverage and freshness, warming jobs, jobs worker, readiness "
        "audit, MCP health and the feedback inbox (synthetic).",
        [
            (
                "cache",
                "Cache",
                ["ops_cache_kpis", "ops_coverage", "ops_freshness", "ops_warming"],
            ),
            ("ops", "Jobs & Readiness", ["ops_jobs", "ops_readiness", "ops_mcp"]),
            ("feedback", "Feedback", ["ops_feedback", "adv_ai_context"]),
        ],
    ),
]

SHARED_PARAMS = (
    "household_id",
    "account_scope",
    "as_of",
    "scenario",
    "hide_amounts",
    "symbol",
)


def _pack(widget_ids: list[str]) -> list[dict[str, Any]]:
    """Shelf-pack widgets into rows of GRID_COLS columns."""
    layout = []
    x = y = row_h = 0
    for wid in widget_ids:
        spec = REGISTRY[wid]
        w = min(spec.w, GRID_COLS)
        if x + w > GRID_COLS:
            x, y, row_h = 0, y + row_h, 0
        layout.append({"i": wid, "x": x, "y": y, "w": w, "h": spec.h})
        x += w
        row_h = max(row_h, spec.h)
    return layout


def build_apps() -> list[dict[str, Any]]:
    """Return apps.json."""
    apps = []
    for name, desc, tabs in APPS:
        used = {wid for _tid, _tn, ids in tabs for wid in ids}
        groups = []
        group_of: dict[str, str] = {}
        for n, param in enumerate(SHARED_PARAMS, start=1):
            members = sorted(w for w in used if param in REGISTRY[w].params)
            if not members:
                continue
            gname = f"Group {n}"
            group_of[param] = gname
            groups.append(
                {
                    "name": gname,
                    "type": "param",
                    "paramName": param,
                    "defaultValue": PARAM_SPECS[param]["value"],
                    "widgetIds": members,
                }
            )
        tab_objs: dict[str, Any] = {}
        for tid, tname, ids in tabs:
            layout = _pack(ids)
            for item in layout:
                params = REGISTRY[item["i"]].params
                item["groups"] = [
                    group_of[p] for p in SHARED_PARAMS if p in params and p in group_of
                ]
                if "view" in params:
                    item["state"] = {"params": {"view": f"{name} > {tname}"}}
            tab_objs[tid] = {"id": tid, "name": tname, "layout": layout}
        apps.append(
            {
                "name": name,
                "img": "",
                "img_dark": "",
                "img_light": "",
                "description": desc,
                "allowCustomization": True,
                "selected_agent": AGENT_ID,
                "prompts": PROMPTS,
                "tabs": tab_objs,
                "groups": groups,
            }
        )
    return apps
