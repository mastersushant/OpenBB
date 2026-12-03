"""apps.json: one Personal Financial Advisor app, real widgets first.

Owner direction (2026-12-03): place the REAL widget wherever one exists on the
stack's other backends (OpenBB Platform :6900, Portfolio :6902, Portfolio
Intelligence :6120) and mock only what is missing. Mocked widgets are titled
"MOCK — not built yet" so the two are distinguishable at a glance.

Workspace only resolves a gallery app's widgets against the app's own backend;
the build-time overlay (deploy/docker/workspace-patches, crossBackend.ts) lets
this backend's app place widgets served by the other connected backends, each
with its own URL and auth headers.

Layouts use Workspace's 40-column grid and are shelf-packed in list order.
Shared context (household, scope, as-of, scenario, amounts, symbol) is linked
with parameter groups and set once in the overlay's context header. The six
former Advanced apps are tabs with id prefix ``pfa-adv-`` that the header's
Advanced switch shows or hides.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from .agent import AGENT_ID
from .registry import PARAM_SPECS
from .widgets import REGISTRY

GRID_COLS = 40
APP_NAME = "Personal Financial Advisor"
APP_DESCRIPTION = (
    "Daily advisor view. Real widgets from the Portfolio, Portfolio Intelligence "
    "and OpenBB Platform backends where they exist; widgets titled 'MOCK — not "
    "built yet' are synthetic placeholders for views nobody has built. Set the "
    "context once in the header; Advanced tabs sit behind the Advanced switch."
)

PROMPTS = [
    "Explain what changed in net worth this month",
    "How concentrated is my portfolio?",
    "What is missing for the 2026 tax estimate?",
    "What needs my review today?",
]

# Advanced tabs carry this id prefix. The overlay patch hides them until the
# Advanced switch is on; Workspace itself has no conditional tabs or variants.
ADVANCED_TAB_PREFIX = "pfa-adv-"


class Real(NamedTuple):
    """A real widget on another backend (id, size and linkable params)."""

    backend: str
    w: int
    h: int
    params: tuple[str, ...] = ()


PORTFOLIO, PI = "Portfolio", "Portfolio Intelligence"
# Marker: the widget's `symbol` is a ticker-type param, linked through a
# Workspace ticker group that the context header keeps on its symbol.
TICKER = ("ticker",)
# Portfolio :6902 params, by their own names in that backend's widgets.json.
# `owner`, `account` and `symbol` are endpoint-type params (options from
# /portfolio/get_owners, get_accounts, get_symbols); `snapshot_date` is a date.
# The overlay header maps onto them: household -> owner, account scope ->
# account, as-of -> snapshot_date, symbol -> symbol (see REAL_PARAM_GROUPS).
OWNER, ACCOUNT, SNAPSHOT, EP_SYMBOL = "owner", "account", "snapshot_date", "ep_symbol"

# Real widgets placed in the app. Sizes come from each backend's widgets.json.
REAL: dict[str, Real] = {
    "portfolio_positions": Real(PORTFOLIO, 40, 18, (OWNER, ACCOUNT, SNAPSHOT)),
    "portfolio_summary": Real(PORTFOLIO, 40, 15, (OWNER, ACCOUNT)),
    "portfolio_allocation": Real(PORTFOLIO, 20, 12, (OWNER,)),
    "portfolio_cost_basis": Real(PORTFOLIO, 40, 18, (EP_SYMBOL, ACCOUNT)),
    "portfolio_tax_summary": Real(PORTFOLIO, 40, 12, (OWNER,)),
    "portfolio_performance": Real(PORTFOLIO, 20, 15, (OWNER,)),
    "portfolio_snapshots": Real(PORTFOLIO, 40, 12),
    "espp_purchases": Real(PORTFOLIO, 40, 15),
    "stock_fundamentals": Real(PORTFOLIO, 20, 14, (EP_SYMBOL,)),
    "stock_valuation": Real(PORTFOLIO, 20, 14, (EP_SYMBOL,)),
    "stock_technicals": Real(PORTFOLIO, 20, 10, (EP_SYMBOL,)),
    "stock_decision": Real(PORTFOLIO, 20, 10, (EP_SYMBOL,)),
    "stock_relative": Real(PORTFOLIO, 40, 16, (EP_SYMBOL,)),
    "pi_alerts_panel": Real(PI, 30, 10),
    "pi_event_calendar": Real(PI, 30, 12),
    "pi_news_ribbon": Real(PI, 30, 10),
    "pi_xray_sector": Real(PI, 20, 9),
    "pi_xray_country": Real(PI, 20, 9),
    "pi_lookthrough_top25": Real(PI, 24, 12),
    "pi_concentration_gauge": Real(PI, 8, 6),
    "pi_risk_dashboard": Real(PI, 12, 6),
    "pi_brinson_attribution": Real(PI, 40, 9),
    "pi_whatif_card": Real(PI, 20, 10, TICKER),
    "pi_institutional_ownership": Real(PI, 30, 10, TICKER),
    "pi_insider_trading": Real(PI, 40, 10, TICKER),
    "pi_equity_profile_header": Real(PI, 40, 4, TICKER),
    "pi_equity_key_stats": Real(PI, 20, 10, TICKER),
    "pi_equity_financial_charts": Real(PI, 40, 10, TICKER),
    "pi_peer_multiples": Real(PI, 30, 10, TICKER),
    "tt_engine_status": Real(PI, 20, 8),
    "tt_scan_table": Real(PI, 30, 12, TICKER),
    "tt_segment_movers": Real(PI, 20, 8),
    "tt_signal_card": Real(PI, 15, 8, TICKER),
    "tt_plan_card": Real(PI, 15, 8, TICKER),
    "tt_order_legs": Real(PI, 30, 8, TICKER),
    "pi_paper_blotter": Real(PI, 32, 10),
    "pi_paper_perf_kpis": Real(PI, 12, 6),
    "pi_paper_performance": Real(PI, 32, 10),
    "pi_paper_ticket": Real(PI, 16, 8, TICKER),
    "tt_audit_journal": Real(PI, 30, 10, TICKER),
    "tt_validation_verdict": Real(PI, 20, 8, TICKER),
    "tt_simulate_result": Real(PI, 30, 10, TICKER),
    "tt_tuning_report": Real(PI, 30, 10, TICKER),
    "pi_backtest_button": Real(PI, 16, 6),
    "pi_provider_health": Real(PI, 40, 7),
    "pi_data_provenance": Real(PI, 40, 3),
}

# Real widgets whose params the header cannot drive, with the reason. They
# stay independent (each keeps its own param control and default).
UNMAPPED_REAL: dict[str, str] = {
    **{
        wid: "PI account_id (text; a PI paper/analysis account, not a header field)"
        for wid in (
            "pi_xray_sector",
            "pi_xray_country",
            "pi_lookthrough_top25",
            "pi_concentration_gauge",
            "pi_event_calendar",
            "pi_risk_dashboard",
            "pi_paper_blotter",
            "pi_paper_performance",
            "pi_paper_perf_kpis",
            "pi_news_ribbon",
            "pi_alerts_panel",
            "pi_backtest_button",
        )
    },
    "pi_brinson_attribution": "window and benchmark_symbol (no header field)",
    "portfolio_snapshots": "no params",
    "espp_purchases": "no params",
    "tt_engine_status": "no params",
    "tt_segment_movers": "no params",
    "pi_provider_health": "no params",
    "pi_data_provenance": "no params",
}

CTX_BAR = "adv_context_bar"

# (tab id, tab name, [widget ids]); ids in REAL are real, the rest are mocks.
TABS: list[tuple[str, str, list[str]]] = [
    (
        "overview",
        "Overview",
        [
            CTX_BAR,
            "adv_ov_kpis",
            "adv_ov_coverage",
            "adv_ov_networth",
            "adv_ov_cashflow",
            "portfolio_allocation",
            "adv_ov_obligations",
            "pi_alerts_panel",
        ],
    ),
    (
        "accounts",
        "Accounts",
        [
            CTX_BAR,
            "adv_acct_kpis",
            "portfolio_summary",
            "adv_acct_recon",
            "adv_acct_refresh_log",
            "portfolio_snapshots",
        ],
    ),
    (
        "documents",
        "Documents & Review",
        [
            CTX_BAR,
            "adv_doc_review",
            "adv_doc_evidence",
            "adv_doc_kpis",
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
            CTX_BAR,
            "pi_risk_dashboard",
            "pi_concentration_gauge",
            "portfolio_performance",
            "portfolio_positions",
            "pi_xray_sector",
            "pi_whatif_card",
            "pi_brinson_attribution",
            "portfolio_cost_basis",
        ],
    ),
    (
        "tax",
        "Tax & Retirement",
        [
            CTX_BAR,
            "adv_tax_kpis",
            "portfolio_tax_summary",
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
            CTX_BAR,
            "adv_plan_goals",
            "adv_plan_goal_chart",
            "adv_plan_retirement",
            "adv_plan_drift",
            "espp_purchases",
            "adv_plan_vesting",
        ],
    ),
    (
        "reports",
        "Reports",
        [
            CTX_BAR,
            "adv_rep_list",
            "adv_rep_manifest",
            "adv_rep_preview",
            "adv_rep_approvals",
        ],
    ),
    (
        "settings",
        "Settings & Health",
        [
            CTX_BAR,
            "adv_set_cache",
            "pi_provider_health",
            "adv_set_access",
            "adv_set_models",
            "adv_set_backup",
        ],
    ),
    (
        ADVANCED_TAB_PREFIX + "portfolio-intelligence",
        "Portfolio Intelligence",
        [
            CTX_BAR,
            "pi_alerts_panel",
            "pi_event_calendar",
            "pi_news_ribbon",
            "pi_alert_rules",
            "pi_institutional_ownership",
            "pi_insider_trading",
            "pi_congress",
            "pi_nport",
            "pi_plan_blocked",
            "pi_lookthrough_top25",
            "pi_xray_country",
            "pi_etf_overlap",
            "pi_index_constituents",
        ],
    ),
    (
        ADVANCED_TAB_PREFIX + "stock-research",
        "Stock Research",
        [
            CTX_BAR,
            "pi_equity_profile_header",
            "pi_equity_key_stats",
            "stock_decision",
            "pi_equity_financial_charts",
            "stock_fundamentals",
            "stock_valuation",
            "stock_technicals",
            "tt_votes",
            "pi_peer_multiples",
            "stock_relative",
        ],
    ),
    (
        ADVANCED_TAB_PREFIX + "techtrade",
        "TechTrade",
        [
            CTX_BAR,
            "tt_engine_status",
            "tt_segment_movers",
            "tt_scan_table",
            "tt_signal_card",
            "tt_plan_card",
            "tt_votes",
            "tt_order_legs",
            "tt_batches",
        ],
    ),
    (
        ADVANCED_TAB_PREFIX + "intraday-paper-trading",
        "Intraday Paper Trading",
        [
            CTX_BAR,
            "pi_paper_perf_kpis",
            "id_snapshot",
            "pi_paper_blotter",
            "pi_paper_ticket",
            "pi_paper_performance",
            "id_alerts_mgr",
            "id_risk_gates",
            "id_sector_counts",
            "tt_audit_journal",
            "tt_validation_verdict",
            "id_eod",
        ],
    ),
    (
        ADVANCED_TAB_PREFIX + "backtesting-validation",
        "Backtesting & Validation",
        [
            CTX_BAR,
            "bt_verdicts",
            "pi_backtest_button",
            "bt_runs",
            "tt_simulate_result",
            "tt_tuning_report",
            "bt_walkforward",
            "bt_cpcv",
            "bt_regime",
            "bt_nautilus",
        ],
    ),
    (
        ADVANCED_TAB_PREFIX + "data-operations",
        "Data & Operations",
        [
            CTX_BAR,
            "ops_cache_kpis",
            "pi_provider_health",
            "pi_data_provenance",
            "ops_coverage",
            "ops_freshness",
            "ops_warming",
            "ops_jobs",
            "ops_readiness",
            "ops_mcp",
            "ops_feedback",
        ],
    ),
]

# Hide-amounts is NOT here: it is a per-device display preference held by the
# overlay (localStorage, keyed by user), never shared dashboard state.
SHARED_PARAMS = (
    "household_id",
    "account_scope",
    "as_of",
    "scenario",
    "symbol",
    "pdf_anchor",
)

# Groups linking the real Portfolio widgets' own params, which the header
# drives through its mapping (overlay AdvisorContextHeader.tsx, REAL_TARGETS):
# marker -> (group name, Workspace group type, real param name, default).
# Owner and account start empty: the header picks the first owner from the
# backend's owners endpoint at runtime, so no real value is ever in apps.json.
REAL_PARAM_GROUPS: dict[str, tuple[str, str, str, str]] = {
    OWNER: ("Owner", "endpointParam", "owner", ""),
    ACCOUNT: ("Account", "endpointParam", "account", ""),
    SNAPSHOT: (
        "Snapshot date",
        "param",
        "snapshot_date",
        PARAM_SPECS["as_of"]["value"],
    ),
    EP_SYMBOL: (
        "Symbol (Portfolio)",
        "endpointParam",
        "symbol",
        PARAM_SPECS["symbol"]["value"],
    ),
}


def _size(wid: str) -> tuple[int, int]:
    if wid in REAL:
        return REAL[wid].w, REAL[wid].h
    return REGISTRY[wid].w, REGISTRY[wid].h


def _params(wid: str) -> tuple[str, ...]:
    return REAL[wid].params if wid in REAL else REGISTRY[wid].params


def placed_ids() -> set[str]:
    """Return every widget id placed in some tab (real and mocked)."""
    return {wid for _tid, _tn, ids in TABS for wid in ids}


def placed_mock_ids() -> set[str]:
    """Return the mocked widgets placed in some tab (all widgets.json serves)."""
    return {wid for wid in placed_ids() if wid not in REAL}


def _pack(widget_ids: list[str]) -> list[dict[str, Any]]:
    """Shelf-pack widgets into rows of GRID_COLS columns."""
    layout = []
    x = y = row_h = 0
    for wid in widget_ids:
        w, h = _size(wid)
        w = min(w, GRID_COLS)
        if x + w > GRID_COLS:
            x, y, row_h = 0, y + row_h, 0
        layout.append({"i": wid, "x": x, "y": y, "w": w, "h": h})
        x += w
        row_h = max(row_h, h)
    return layout


TICKER_GROUP = "Ticker"


def build_apps() -> list[dict[str, Any]]:
    """Return apps.json: one app; Advanced tabs sit behind the header switch."""
    used = placed_ids()
    groups: list[dict[str, Any]] = []
    group_of: dict[str, str] = {}
    tickers = sorted(w for w in used if "ticker" in _params(w))
    for n, param in enumerate(SHARED_PARAMS, start=1):
        members = sorted(w for w in used if param in _params(w))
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
    if tickers:
        groups.append(
            {
                "name": TICKER_GROUP,
                "type": "ticker",
                "defaultValue": PARAM_SPECS["symbol"]["value"],
                "widgetIds": tickers,
            }
        )
    for marker, (gname, gtype, param, default) in REAL_PARAM_GROUPS.items():
        members = sorted(w for w in used if marker in _params(w))
        if not members:
            continue
        group_of[marker] = gname
        groups.append(
            {
                "name": gname,
                "type": gtype,
                "paramName": param,
                "defaultValue": default,
                "widgetIds": members,
            }
        )
    tab_objs: dict[str, Any] = {}
    for tid, tname, ids in TABS:
        layout = _pack(ids)
        for item in layout:
            params = _params(item["i"])
            item["groups"] = (
                [group_of[p] for p in SHARED_PARAMS if p in params and p in group_of]
                + ([TICKER_GROUP] if "ticker" in params else [])
                + [group_of[m] for m in REAL_PARAM_GROUPS if m in params]
            )
        tab_objs[tid] = {"id": tid, "name": tname, "layout": layout}
    return [
        {
            "name": APP_NAME,
            "img": "",
            "img_dark": "",
            "img_light": "",
            "description": APP_DESCRIPTION,
            "allowCustomization": True,
            "selected_agent": AGENT_ID,
            "prompts": PROMPTS,
            "tabs": tab_objs,
            "groups": groups,
        }
    ]
