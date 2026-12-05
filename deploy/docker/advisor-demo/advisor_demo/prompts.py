"""Per-tab prompts for the mock assistant (every tab of every app has some).

Workspace lists an app's ``prompts`` when the app opens; the mock agent also
returns the current tab's prompts as suggestions after each answer, so the
right sidebar always offers questions that fit the tab in view.
"""

from __future__ import annotations

import re

ADVISOR = "Personal Financial Advisor"
TRADING = "Trading Intelligence"
PM = "Portfolio Manager"

# (app name, tab name) -> prompts
TAB_PROMPTS: dict[tuple[str, str], list[str]] = {
    (ADVISOR, "Overview"): [
        "Explain what changed in net worth this month",
        "What needs my review today?",
    ],
    (ADVISOR, "Accounts"): [
        "Which accounts are stale or unreconciled?",
        "Why does the brokerage balance differ from the statement?",
    ],
    (ADVISOR, "Documents & Review"): [
        "Which documents still need review?",
        "Show the source page for the selected field",
    ],
    (ADVISOR, "Portfolio"): [
        "How concentrated is my portfolio?",
        "What would selling the employer stock lots change?",
    ],
    (ADVISOR, "Tax & Retirement"): [
        "What is missing for the 2026 tax estimate?",
        "How much retirement contribution room is left?",
    ],
    (ADVISOR, "Plans & Goals"): [
        "Am I on track for retirement?",
        "Which goal is most underfunded?",
    ],
    (ADVISOR, "Reports"): [
        "Which reports are waiting for approval?",
        "What inputs went into the latest report?",
    ],
    (ADVISOR, "Settings & Health"): [
        "Which data sources are unhealthy?",
        "When was the last backup?",
    ],
    (ADVISOR, "Portfolio Intelligence"): [
        "Which held names have material news?",
        "Who are the largest institutional holders of the symbol?",
    ],
    (ADVISOR, "Stock Research"): [
        "Summarise the decision score for the symbol",
        "How does the symbol value against its peers?",
    ],
    (ADVISOR, "Data & Operations"): [
        "Which caches are stale?",
        "Which jobs failed in the last day?",
    ],
    (TRADING, "Market Overview"): [
        "What is the market regime today?",
        "Which sectors lead and lag?",
    ],
    (TRADING, "Screener & Signals"): [
        "Why is the symbol's signal long?",
        "Which watchlist names have the strongest confluence?",
    ],
    (TRADING, "Trade Plans & Paper Orders"): [
        "Size a paper position for the symbol at 0.5% risk",
        "Which paper batches await my approval?",
    ],
    (TRADING, "Intraday Session"): [
        "How is the paper session doing today?",
        "Which open paper positions are near their stops?",
    ],
    (TRADING, "Risk & Journal"): [
        "Which risk gates blocked trades today?",
        "Summarise today's journal",
    ],
    (TRADING, "Backtest & Validation"): [
        "Does the strategy pass walk-forward and CPCV?",
        "What is the deflated Sharpe verdict?",
    ],
    (PM, "Overview"): [
        "Which buckets are outside their drift band?",
        "Summarise managed assets by the current grouping",
    ],
    (PM, "Buckets"): [
        "What is in the largest bucket?",
        "Where does each asset class sit for tax purposes?",
    ],
    (PM, "Profiles & Models"): [
        "Which profile and model does each bucket use?",
        "Compare the Balanced and Growth profiles",
    ],
    (PM, "Allocation & Drift"): [
        "Explain the rebalancing proposal",
        "Which groups drifted the most?",
    ],
    (PM, "Risk & Analytics"): [
        "What happens in a 2008-style crash?",
        "What is the probability each goal is met?",
    ],
    (PM, "Performance & Attribution"): [
        "Which group performed best year to date?",
        "How do we compare with the 60/40 benchmark?",
    ],
    (PM, "Tax Lots & Harvesting"): [
        "Which lots can I harvest without a wash sale?",
        "How much of the gains budget is left?",
    ],
    (PM, "Trading Accounts"): [
        "What is in the live IBKR mirror?",
        "Which paper batches await approval?",
    ],
}

GENERIC = [
    "What needs my attention on this tab?",
    "Which numbers here are stale or unknown?",
]


def prompts_for(app: str | None, tab: str | None) -> list[str]:
    """Prompts for a tab; generic ones when the tab is unknown.

    A dashboard opened twice from the same app is named "App (2)"; the suffix
    is ignored.
    """
    name = re.sub(r"\s*\(\d+\)$", "", str(app or ""))
    return TAB_PROMPTS.get((name, str(tab or "")), GENERIC)


def app_prompts(app: str) -> list[str]:
    """Return the app-level prompt list: the first prompt of each tab."""
    return [p[0] for (a, _t), p in TAB_PROMPTS.items() if a == app]
