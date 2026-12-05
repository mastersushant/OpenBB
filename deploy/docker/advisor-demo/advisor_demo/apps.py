"""apps.json: three advisor apps, real widgets first (#1487).

The owner approved the three-app model on 2026-12-03 (local mockup):

* **Personal Financial Advisor**: household, accounts, documents, a Portfolio
  summary that links to Portfolio Manager, tax, plans, reports, settings;
  Advanced tabs (Portfolio Intelligence, Stock Research, Data & Operations)
  sit behind the header's Advanced switch (tab id prefix ``pfa-adv-``).
* **Trading Intelligence**: market overview, screener and signals, paper
  plans and orders, the intraday session, risk and journal, backtests.
* **Portfolio Manager**: buckets (pivotable by goal, sleeve, account/tax
  bucket or tag through the header's Group-by), profiles and models,
  allocation and drift, risk, performance, tax lots, and the walled-off
  Trading Accounts (paper, plus a read-only Live IBKR mirror).

Real widgets served by the stack's other backends (OpenBB Platform under
``/openbb``, Portfolio under ``/portfolio-api``, Portfolio Intelligence under
``/intel``) are placed wherever one exists; everything else is a mock titled
"MOCK — not built yet". Workspace only resolves a gallery app's widgets
against the app's own backend; the build-time overlay
(deploy/docker/workspace-patches, crossBackend.ts) lets these apps place
widgets that another connected backend serves, with that backend's own URL
and auth headers.

Layouts use Workspace's 40-column grid and are shelf-packed in list order.
Shared context (household, scope, as-of, scenario, symbol, group-by) is
linked with parameter groups and set once in the overlay's context header,
which also carries the app switcher.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from . import prompts
from .agent import AGENT_ID
from .registry import PARAM_SPECS
from .widgets import REGISTRY

GRID_COLS = 40

# Advanced tabs carry this id prefix. The overlay patch hides them until the
# Advanced switch is on; Workspace itself has no conditional tabs or variants.
ADVANCED_TAB_PREFIX = "pfa-adv-"


class Real(NamedTuple):
    """A real widget on another backend (id, size, linkable params, state)."""

    backend: str
    w: int
    h: int
    params: tuple[str, ...] = ()
    # Initial widget state written into the layout item (e.g. fixed params).
    state: dict[str, Any] | None = None


PORTFOLIO, PI = "Portfolio", "Portfolio Intelligence"
# The import-wizard service (gateway /import, #1488); its connection name in
# seed_workspace.py.
IMPORT = "Document Import"
# Marker: the widget's `symbol` is a ticker-type param, linked through a
# Workspace ticker group that the context header keeps on its symbol.
TICKER = ("ticker",)
# Portfolio :6902 params, by their own names in that backend's widgets.json.
# `owner`, `account` and `symbol` are endpoint-type params (options from
# /portfolio/get_owners, get_accounts, get_symbols); `snapshot_date` is a date.
# The overlay header maps onto them: household -> owner, account scope ->
# account, as-of -> snapshot_date, symbol -> symbol (see REAL_PARAM_GROUPS).
OWNER, ACCOUNT, SNAPSHOT, EP_SYMBOL = "owner", "account", "snapshot_date", "ep_symbol"
# The import wizard's own `upload_id` (endpoint options from /options/uploads):
# links the step tracker and the preview to the same upload. Not a header field.
UPLOAD = "upload_id"
# Owner-config readouts (#1493) take the header's shared params by name.
CONFIG_PARAMS = ("household_id", "as_of", "group_by")
# Net worth widgets (#1496) follow household, account scope and as-of.
NETWORTH_PARAMS = ("household_id", "account_scope", "as_of")
# Bucket rollup views (#1500) also take the header's account scope.
ROLLUP_PARAMS = ("household_id", "account_scope", "as_of", "group_by")
# Tax-year widgets (#1505): owner, account, as-of and household.
TAX_YEAR_PARAMS = (OWNER, ACCOUNT, SNAPSHOT, "household_id")

# Real widgets placed in the app. Sizes come from each backend's widgets.json.
REAL: dict[str, Real] = {
    "portfolio_positions": Real(PORTFOLIO, 40, 18, (OWNER, ACCOUNT, SNAPSHOT)),
    "portfolio_summary": Real(PORTFOLIO, 40, 15, (OWNER, ACCOUNT)),
    "portfolio_allocation": Real(PORTFOLIO, 20, 12, (OWNER,)),
    "portfolio_cost_basis": Real(PORTFOLIO, 40, 18, (EP_SYMBOL, ACCOUNT)),
    "portfolio_tax_summary": Real(PORTFOLIO, 40, 12, (OWNER,)),
    "portfolio_performance": Real(PORTFOLIO, 20, 15, (OWNER,)),
    "portfolio_snapshots": Real(PORTFOLIO, 40, 12),
    # Bank cash flow and obligations from bank_transactions (#1497, AC-06).
    "adv_ov_cashflow": Real(PORTFOLIO, 20, 10, (OWNER, SNAPSHOT)),
    "adv_ov_obligations": Real(PORTFOLIO, 26, 8, (OWNER, SNAPSHOT)),
    "espp_purchases": Real(PORTFOLIO, 40, 15),
    "stock_fundamentals": Real(PORTFOLIO, 20, 14, (EP_SYMBOL,)),
    "stock_valuation": Real(PORTFOLIO, 20, 14, (EP_SYMBOL,)),
    "stock_technicals": Real(PORTFOLIO, 20, 10, (EP_SYMBOL,)),
    "stock_decision": Real(PORTFOLIO, 20, 10, (EP_SYMBOL,)),
    "stock_relative": Real(PORTFOLIO, 40, 16, (EP_SYMBOL,)),
    "pi_alerts_panel": Real(PI, 30, 10, (OWNER, ACCOUNT)),
    "pi_event_calendar": Real(PI, 30, 12, (OWNER, ACCOUNT)),
    "pi_news_ribbon": Real(PI, 30, 10, (OWNER, ACCOUNT)),
    "pi_xray_sector": Real(PI, 20, 9, (OWNER, ACCOUNT)),
    "pi_xray_country": Real(PI, 20, 9, (OWNER, ACCOUNT)),
    "pi_lookthrough_top25": Real(PI, 24, 12, (OWNER, ACCOUNT)),
    "pi_concentration_gauge": Real(PI, 8, 6, (OWNER, ACCOUNT)),
    "pi_risk_dashboard": Real(PI, 12, 6, (OWNER, ACCOUNT)),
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
    # Data and ops health (#1514, AC-23): read-only, token-gated /pi/ops/*
    # routes on the same backend. Global to the stack, so no header params.
    "adv_set_cache": Real(PI, 40, 5),
    "ops_cache_kpis": Real(PI, 40, 5),
    "ops_coverage": Real(PI, 24, 10),
    "ops_freshness": Real(PI, 16, 10),
    "ops_warming": Real(PI, 20, 9),
    "ops_jobs": Real(PI, 20, 9),
    "ops_readiness": Real(PI, 24, 9),
    "ops_mcp": Real(PI, 16, 9),
    "pi_plan_blocked": Real(PI, 20, 10),
    # Document import wizard (#1488), the primary flow on Documents & Review.
    # The preview carries disableRetrievalForCopilot (it shows source rows);
    # the agent never requests it either (agent.NO_RETRIEVAL).
    "import_wizard": Real(IMPORT, 20, 16, (UPLOAD,)),
    "import_preview": Real(IMPORT, 20, 16, (UPLOAD,)),
    "import_quarantine": Real(IMPORT, 20, 9),
    "import_duplicates": Real(IMPORT, 20, 9),
    "import_history": Real(IMPORT, 40, 9),
    # Fidelity history imports (#1495, AC-04): aggregates and upcoming events
    # over the accepted account history and stock-plan exports, served by the
    # import-wizard backend. Header context: owner, account, as-of (and, in
    # PM, the Group-by pivot: "account" splits income per account).
    "pm_pf_income": Real(IMPORT, 20, 10, (OWNER, ACCOUNT, SNAPSHOT, "group_by")),
    "adv_plan_vesting": Real(IMPORT, 16, 8, (OWNER, ACCOUNT, SNAPSHOT)),
    # Owner configuration readouts (#1493, AC-02), served by the same backend
    # under /pm/config/*. Their params carry the header's shared names
    # (household_id, as_of, group_by), so they join the shared groups directly.
    "pm_pr_profiles": Real(IMPORT, 40, 8, CONFIG_PARAMS),
    "pm_pr_assign": Real(IMPORT, 24, 9, CONFIG_PARAMS),
    "pm_pr_compare": Real(IMPORT, 16, 9, CONFIG_PARAMS),
    "pm_pr_models": Real(IMPORT, 24, 8, CONFIG_PARAMS),
    "pm_pr_people": Real(IMPORT, 16, 8, CONFIG_PARAMS),
    "pm_bk_sleeves": Real(IMPORT, 40, 8, CONFIG_PARAMS),
    # Bucket rollup views (#1500, AC-09), same backend under /pm/*. They also
    # follow the header's account scope.
    "pm_ov_kpis": Real(IMPORT, 40, 9, ROLLUP_PARAMS),
    "pm_ov_sunburst": Real(IMPORT, 20, 15, ROLLUP_PARAMS),
    "pm_ov_groups": Real(IMPORT, 20, 15, ROLLUP_PARAMS),
    "pm_bk_list": Real(IMPORT, 14, 18, ROLLUP_PARAMS),
    "pm_bk_detail": Real(IMPORT, 26, 18, ROLLUP_PARAMS),
    "pm_bk_holdings": Real(IMPORT, 20, 12, ROLLUP_PARAMS),
    "pm_bk_tags": Real(IMPORT, 40, 8, ROLLUP_PARAMS),
    # Allocation, drift and asset location (#1501, AC-10), same backend.
    "pm_ov_drift": Real(IMPORT, 22, 8, ROLLUP_PARAMS),
    "pm_al_matrix": Real(IMPORT, 40, 9, ROLLUP_PARAMS),
    "pm_al_bands": Real(IMPORT, 16, 12, ROLLUP_PARAMS),
    "pm_bk_location": Real(IMPORT, 40, 12, ROLLUP_PARAMS[:3]),
    "adv_plan_drift": Real(IMPORT, 16, 10, ROLLUP_PARAMS[:3]),
    # Rebalancing proposal and next actions (#1507, AC-16), same backend.
    # PREVIEW ONLY: no order or export button, no broker call.
    "pm_al_rebal": Real(IMPORT, 24, 12, ROLLUP_PARAMS),
    "pm_ov_actions": Real(IMPORT, 18, 8, ROLLUP_PARAMS),
    # Performance and benchmark per group (#1502, AC-11), same backend under
    # /pm/returns and /pm/benchmark; the period and blend are widget params.
    "pm_pf_twr": Real(IMPORT, 24, 10, ROLLUP_PARAMS),
    "pm_pf_bench": Real(IMPORT, 16, 10, ROLLUP_PARAMS),
    # Risk analytics on real holdings (#1503, AC-12), same backend.
    "pm_rk_corr": Real(IMPORT, 13, 10, ROLLUP_PARAMS),
    "pm_rk_dd": Real(IMPORT, 20, 10, ROLLUP_PARAMS),
    "pm_rk_factor": Real(IMPORT, 14, 10, ROLLUP_PARAMS),
    "pm_rk_stress": Real(IMPORT, 40, 8, ROLLUP_PARAMS),
    # Goals, funding progress and Monte Carlo projections (#1504, AC-13), same
    # backend (/advisor/goals, /advisor/goal_progress,
    # /advisor/retirement_projection, /pm/goal_fan, /pm/goal_success).
    # Projections, not advice. They follow household, account scope, as-of.
    "adv_plan_goals": Real(IMPORT, 24, 8, NETWORTH_PARAMS),
    "adv_plan_goal_chart": Real(IMPORT, 16, 8, NETWORTH_PARAMS),
    "adv_plan_retirement": Real(IMPORT, 24, 10, NETWORTH_PARAMS),
    "pm_bk_fan": Real(IMPORT, 20, 12, NETWORTH_PARAMS),
    "pm_rk_mc": Real(IMPORT, 20, 10, NETWORTH_PARAMS),
    # Account register, coverage, reconciliation and refresh log (#1492). Served
    # by the import-wizard backend (it owns receipts and the publish target).
    "adv_acct_kpis": Real(IMPORT, 28, 5, (ACCOUNT, SNAPSHOT)),
    "adv_ov_coverage": Real(IMPORT, 12, 5, (ACCOUNT, SNAPSHOT)),
    "adv_acct_recon": Real(IMPORT, 22, 8, (ACCOUNT, SNAPSHOT)),
    "adv_acct_refresh_log": Real(IMPORT, 18, 8, (ACCOUNT,)),
    # Net worth and balance register (#1496): header params by their shared names.
    "adv_ov_kpis": Real(IMPORT, 28, 5, NETWORTH_PARAMS),
    "adv_ov_networth": Real(IMPORT, 20, 10, NETWORTH_PARAMS),
    # Tax lots and harvesting (#1506, AC-15): gains budget and harvest
    # candidates (preview only) over imported lots, realized gains and
    # activity plus the owner configuration's budget and TLH map.
    "pm_tx_kpis": Real(
        IMPORT, 40, 4, (OWNER, ACCOUNT, SNAPSHOT, "household_id", "group_by")
    ),
    "pm_tx_tlh": Real(
        IMPORT, 40, 7, (OWNER, ACCOUNT, SNAPSHOT, "household_id", "group_by")
    ),
    # Document intake register (#1498): derived from the same evidence store.
    # The header's household drives `owner`; the checklist also takes the
    # as-of date (`snapshot_date`). `adv_doc_duplicates` is retired:
    # import_duplicates shows the same duplicates and the lineage shows
    # corrections.
    "adv_doc_kpis": Real(IMPORT, 28, 9, (OWNER,)),
    "adv_doc_queue": Real(IMPORT, 40, 9, (OWNER,)),
    "adv_doc_lineage": Real(IMPORT, 20, 6, (OWNER,)),
    "adv_doc_missing": Real(IMPORT, 20, 8, (OWNER, SNAPSHOT)),
    # Field review and evidence viewer (#1499): real accepted facts and their
    # stored sources. Clicking a field sets the shared pdf_anchor group. The
    # viewer carries disableRetrievalForCopilot (raw documents, source rows).
    "adv_doc_review": Real(IMPORT, 22, 16, (UPLOAD, "pdf_anchor")),
    "adv_doc_evidence": Real(IMPORT, 18, 16, ("pdf_anchor",)),
    # Tax year status, rough estimate and contributions (#1505, AC-14) from the
    # owner tax inputs, imported realized gains and cited tables in code.
    "adv_tax_kpis": Real(IMPORT, 28, 5, TAX_YEAR_PARAMS),
    "adv_tax_compare": Real(IMPORT, 40, 10, TAX_YEAR_PARAMS),
    "adv_tax_missing": Real(IMPORT, 20, 8, TAX_YEAR_PARAMS),
    "adv_tax_brackets": Real(IMPORT, 20, 8, TAX_YEAR_PARAMS),
    "adv_tax_payments": Real(IMPORT, 20, 7, TAX_YEAR_PARAMS),
    "adv_tax_contrib": Real(IMPORT, 20, 7, TAX_YEAR_PARAMS),
    # Report list and input manifest (#1516, AC-25 part a): ids, hashes, dates
    # and masked labels only. The export preview and approval queue stay MOCK.
    "adv_rep_list": Real(IMPORT, 24, 9, ("household_id",)),
    "adv_rep_manifest": Real(IMPORT, 16, 9, (OWNER, SNAPSHOT, "household_id")),
}

# The bucket rollup widgets (#1500), in their Overview / Buckets order.
ROLLUP_WIDGETS = (
    "pm_ov_kpis",
    "pm_ov_sunburst",
    "pm_ov_groups",
    "pm_bk_list",
    "pm_bk_detail",
    "pm_bk_holdings",
    "pm_bk_tags",
)

# The allocation and drift widgets (#1501), in their app order.
DRIFT_WIDGETS = (
    "pm_ov_drift",
    "pm_al_matrix",
    "pm_al_bands",
    "pm_bk_location",
    "adv_plan_drift",
)

# The tax-year widgets (#1505), in their Tax & Retirement order.
TAX_YEAR_WIDGETS = (
    "adv_tax_kpis",
    "adv_tax_compare",
    "adv_tax_missing",
    "adv_tax_brackets",
    "adv_tax_payments",
    "adv_tax_contrib",
)
# The rebalancing preview widgets (#1507), in their app order.
REBALANCE_WIDGETS = ("pm_ov_actions", "pm_al_rebal")
# The risk widgets (#1503), in their app order.
RISK_WIDGETS = ("pm_rk_factor", "pm_rk_corr", "pm_rk_dd", "pm_rk_stress")
# The goals and projection widgets (#1504), in their app order.
GOAL_WIDGETS = (
    "adv_plan_goals",
    "adv_plan_goal_chart",
    "adv_plan_retirement",
    "pm_bk_fan",
    "pm_rk_mc",
)

# The owner-config widgets (#1493), in their Profiles & Models order.
CONFIG_WIDGETS = (
    "pm_pr_profiles",
    "pm_pr_assign",
    "pm_pr_compare",
    "pm_pr_models",
    "pm_pr_people",
    "pm_bk_sleeves",
)

# The import wizard's widgets, in their Documents & Review order.
IMPORT_WIDGETS = (
    "import_wizard",
    "import_preview",
    "import_quarantine",
    "import_duplicates",
    "import_history",
)
# The intake register's widgets (#1498), in their Documents & Review order.
INTAKE_WIDGETS = (
    "adv_doc_kpis",
    "adv_doc_queue",
    "adv_doc_missing",
    "adv_doc_lineage",
)

# Real widgets whose params the header cannot drive, with the reason. They
# stay independent (each keeps its own param control and default).
UNMAPPED_REAL: dict[str, str] = {
    **{
        wid: "PI paper account (a paper book, not an owner or account the header names)"
        for wid in (
            "pi_paper_blotter",
            "pi_paper_performance",
            "pi_paper_perf_kpis",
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

OPENBB = "OpenBB Platform"
# Public market data from the OpenBB Platform backend (fmp_cached provider).
INDEX_SYMBOLS = "^GSPC,^IXIC,^DJI,^RUT,^VIX"
REAL.update(
    {
        "equity_price_quote_fmp_cached_obb": Real(
            OPENBB, 40, 6, state={"params": {"symbol": INDEX_SYMBOLS}}
        ),
        "equity_discovery_gainers_fmp_cached_obb": Real(OPENBB, 20, 9),
        "equity_discovery_losers_fmp_cached_obb": Real(OPENBB, 20, 9),
        "equity_discovery_active_fmp_cached_obb": Real(OPENBB, 20, 9),
        "equity_calendar_earnings_fmp_cached_obb": Real(OPENBB, 24, 9),
        # Text `symbol`: joins the header's symbol param group directly.
        "equity_ownership_government_trades_fmp_cached_obb": Real(
            OPENBB, 20, 12, ("symbol",)
        ),
        "index_constituents_fmp_cached_obb": Real(
            OPENBB, 20, 12, state={"params": {"symbol": "sp500"}}
        ),
        # Trading Intelligence market overview (#1508, AC-17). The sector
        # snapshot defaults to the latest trading day that has one; breadth
        # (cached EOD bars only) and the regime history follow the header's
        # as-of by name.
        "fmp_cached_sector_performance_snapshot_fmp_cached_obb": Real(OPENBB, 20, 9),
        "fmp_cached_market_breadth_custom_obb": Real(OPENBB, 20, 9, ("as_of",)),
        "regime_history_fmp_cached_obb": Real(OPENBB, 20, 9, ("as_of",)),
        "pi_charting": Real(PI, 40, 12, TICKER),
        "pi_risk_vol_chart": Real(PI, 24, 8, (OWNER, ACCOUNT)),
        "tt_export_button": Real(PI, 10, 4),
        "tt_execute_paper_status": Real(PI, 20, 12),
    }
)
UNMAPPED_REAL.update(
    {
        "equity_price_quote_fmp_cached_obb": "index symbols fixed in the layout",
        "equity_discovery_gainers_fmp_cached_obb": "no context params",
        "equity_discovery_losers_fmp_cached_obb": "no context params",
        "equity_discovery_active_fmp_cached_obb": "no context params",
        "equity_calendar_earnings_fmp_cached_obb": "date range (no header field)",
        "index_constituents_fmp_cached_obb": "index fixed to sp500 in the layout",
        "fmp_cached_sector_performance_snapshot_fmp_cached_obb": (
            "snapshot `date` (the header as-of has another name); it defaults "
            "to the latest trading day"
        ),
        "tt_export_button": "no params",
        "tt_execute_paper_status": "no params",
    }
)

CTX_BAR = "adv_context_bar"
NAV = "nav_apps"
PAPER = "ti_paper_guard"

Tab = tuple[str, str, list[str]]


class App(NamedTuple):
    """One app template: name, description and tabs (id, name, widget ids)."""

    name: str
    description: str
    tabs: list[Tab]


ADVISOR = App(
    prompts.ADVISOR,
    "Daily advisor view. Real widgets from the Portfolio, Portfolio Intelligence "
    "and OpenBB Platform backends where they exist; widgets titled 'MOCK — not "
    "built yet' are synthetic placeholders. Set the context once in the header; "
    "Advanced tabs sit behind the Advanced switch. Portfolio management and "
    "trading live in their own apps (header app switcher).",
    [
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
                NAV,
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
                *IMPORT_WIDGETS,
                "adv_doc_review",
                "adv_doc_evidence",
                *INTAKE_WIDGETS,
            ],
        ),
        (
            "portfolio",
            "Portfolio",
            [
                CTX_BAR,
                "nav_pf_pm",
                "pi_risk_dashboard",
                "pi_concentration_gauge",
                "portfolio_performance",
                "portfolio_positions",
                "pi_xray_sector",
                "pi_whatif_card",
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
                "equity_ownership_government_trades_fmp_cached_obb",
                "pi_nport",
                "pi_plan_blocked",
                "pi_lookthrough_top25",
                "pi_xray_country",
                "pi_etf_overlap",
                "index_constituents_fmp_cached_obb",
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
    ],
)

TRADING = App(
    prompts.TRADING,
    "Market research and PAPER trading. Real techtrade, paper-trading and "
    "OpenBB Platform market widgets where they exist; 'MOCK — not built yet' "
    "marks the gaps. No live order routing anywhere.",
    [
        (
            "ti-market",
            "Market Overview",
            [
                CTX_BAR,
                "equity_price_quote_fmp_cached_obb",
                "fmp_cached_sector_performance_snapshot_fmp_cached_obb",
                "equity_discovery_gainers_fmp_cached_obb",
                "equity_discovery_losers_fmp_cached_obb",
                "fmp_cached_market_breadth_custom_obb",
                "equity_discovery_active_fmp_cached_obb",
                "equity_calendar_earnings_fmp_cached_obb",
                "regime_history_fmp_cached_obb",
                NAV,
            ],
        ),
        (
            "ti-screener",
            "Screener & Signals",
            [
                CTX_BAR,
                "tt_engine_status",
                "tt_segment_movers",
                "tt_scan_table",
                "tt_export_button",
                "tt_signal_card",
                "tt_votes",
                "ti_scr_watch",
            ],
        ),
        (
            "ti-plans",
            "Trade Plans & Paper Orders",
            [
                CTX_BAR,
                PAPER,
                "ti_plan_sizer",
                "tt_plan_card",
                "tt_order_legs",
                "tt_batches",
                "tt_execute_paper_status",
            ],
        ),
        (
            "ti-intraday",
            "Intraday Session",
            [
                CTX_BAR,
                PAPER,
                "pi_paper_perf_kpis",
                "id_snapshot",
                "pi_paper_blotter",
                "pi_paper_ticket",
                "id_positions",
                "pi_charting",
                "pi_paper_performance",
                "id_alerts_mgr",
            ],
        ),
        (
            "ti-risk",
            "Risk & Journal",
            [
                CTX_BAR,
                "id_risk_gates",
                "id_sector_counts",
                "ti_risk_cooldowns",
                "tt_audit_journal",
                "id_replay",
                "id_eod",
            ],
        ),
        (
            "ti-backtest",
            "Backtest & Validation",
            [
                CTX_BAR,
                "bt_verdicts",
                "pi_backtest_button",
                "bt_runs",
                "bt_equity",
                "tt_validation_verdict",
                "tt_simulate_result",
                "tt_tuning_report",
                "bt_walkforward",
                "bt_cpcv",
                "regime_history_fmp_cached_obb",
                "bt_nautilus",
            ],
        ),
    ],
)

PM_APP = App(
    prompts.PM,
    "Buckets, profiles, models, drift, risk, attribution and tax lots, pivoted "
    "by the header's Group-by. Rebalancing and harvesting are previews only. "
    "Trading Accounts are walled off: paper plus a read-only Live IBKR mirror.",
    [
        (
            "pm-overview",
            "Overview",
            [
                CTX_BAR,
                "pm_ov_kpis",
                "pm_ov_sunburst",
                "pm_ov_groups",
                "pm_ov_drift",
                "pm_ov_actions",
                "portfolio_summary",
                NAV,
            ],
        ),
        (
            "pm-buckets",
            "Buckets",
            [
                CTX_BAR,
                "pm_bk_list",
                "pm_bk_detail",
                "pm_bk_fan",
                "pm_bk_holdings",
                "pm_bk_sleeves",
                "pm_bk_location",
                "pm_bk_tags",
            ],
        ),
        (
            "pm-profiles",
            "Profiles & Models",
            [
                CTX_BAR,
                "pm_pr_profiles",
                "pm_pr_assign",
                "pm_pr_compare",
                "pm_pr_models",
                "pm_pr_people",
            ],
        ),
        (
            "pm-allocation",
            "Allocation & Drift",
            [
                CTX_BAR,
                "pm_al_matrix",
                "pm_al_bands",
                "pm_al_rebal",
                "portfolio_allocation",
            ],
        ),
        (
            "pm-risk",
            "Risk & Analytics",
            [
                CTX_BAR,
                "pi_risk_dashboard",
                "pi_concentration_gauge",
                "pi_xray_sector",
                "pm_rk_factor",
                "pm_rk_corr",
                "pi_risk_vol_chart",
                "pm_rk_dd",
                "pm_rk_mc",
                "pm_rk_stress",
            ],
        ),
        (
            "pm-performance",
            "Performance & Attribution",
            [
                CTX_BAR,
                "pm_pf_twr",
                "pm_pf_bench",
                "pi_brinson_attribution",
                "portfolio_performance",
                "pm_pf_income",
            ],
        ),
        (
            "pm-tax",
            "Tax Lots & Harvesting",
            [
                CTX_BAR,
                "pm_tx_kpis",
                "portfolio_cost_basis",
                "pm_tx_tlh",
                "portfolio_tax_summary",
            ],
        ),
        (
            "pm-trading-accounts",
            "Trading Accounts",
            [
                CTX_BAR,
                "pm_tr_guard",
                "pi_paper_perf_kpis",
                "pi_paper_blotter",
                "tt_batches",
                "pm_tr_ibkr_kpis",
                "pm_tr_ibkr_pos",
                "pm_tr_ibkr_orders",
                "pm_tr_ibkr_exec",
            ],
        ),
    ],
)

APPS: list[App] = [ADVISOR, TRADING, PM_APP]
# The Advisor app's tabs (kept for callers that predate the three apps).
TABS = ADVISOR.tabs
APP_NAME = ADVISOR.name
# Trading Accounts is walled off: no Group-by pivot and no order ticket.
WALLED_TAB = "pm-trading-accounts"
ORDER_WIDGETS = {"pi_paper_ticket", "tt_execute_bridge"}

# Hide-amounts is NOT here: it is a per-device display preference held by the
# overlay (localStorage, keyed by user), never shared dashboard state.
SHARED_PARAMS = (
    "household_id",
    "account_scope",
    "as_of",
    "scenario",
    "symbol",
    "pdf_anchor",
    "group_by",
)


# Groups linking the real Portfolio widgets' own params, which the header
# drives through its mapping (overlay AdvisorContextHeader.tsx, REAL_TARGETS):
# marker -> (group name, Workspace group type, real param name, default).
# Owner and account start empty: the header picks the first owner from the
# backend's owners endpoint at runtime, so no real value is ever in apps.json.
# Upload is the exception: a group local to Documents & Review that links the
# import wizard's step tracker and preview (#1488); the header never sets it.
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
    UPLOAD: ("Upload", "param", "upload_id", ""),
}


def _size(wid: str) -> tuple[int, int]:
    if wid in REAL:
        return REAL[wid].w, REAL[wid].h
    return REGISTRY[wid].w, REGISTRY[wid].h


def _params(wid: str) -> tuple[str, ...]:
    return REAL[wid].params if wid in REAL else REGISTRY[wid].params


def placed_ids(app: App | None = None) -> set[str]:
    """Return every widget id placed in some tab (real and mocked)."""
    return {
        wid
        for a in ([app] if app else APPS)
        for _tid, _tn, ids in a.tabs
        for wid in ids
    }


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
        item: dict[str, Any] = {"i": wid, "x": x, "y": y, "w": w, "h": h}
        state = REAL[wid].state if wid in REAL else None
        if state:
            item["state"] = state
        layout.append(item)
        x += w
        row_h = max(row_h, h)
    return layout


TICKER_GROUP = "Ticker"


def build_app(app: App) -> dict[str, Any]:
    """Return one app template with its own parameter groups."""
    used = placed_ids(app)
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
    for tid, tname, ids in app.tabs:
        layout = _pack(ids)
        for item in layout:
            params = _params(item["i"])
            item["groups"] = (
                [group_of[p] for p in SHARED_PARAMS if p in params and p in group_of]
                + ([TICKER_GROUP] if "ticker" in params else [])
                + [group_of[m] for m in REAL_PARAM_GROUPS if m in params]
            )
        tab_objs[tid] = {"id": tid, "name": tname, "layout": layout}
    return {
        "name": app.name,
        "img": "",
        "img_dark": "",
        "img_light": "",
        "description": app.description,
        "allowCustomization": True,
        "selected_agent": AGENT_ID,
        "prompts": prompts.app_prompts(app.name),
        "tabs": tab_objs,
        "groups": groups,
    }


def build_apps() -> list[dict[str, Any]]:
    """Return apps.json: the Advisor, Trading Intelligence and PM apps."""
    return [build_app(app) for app in APPS]
