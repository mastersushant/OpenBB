"""Trading Intelligence mocks and the cross-app navigation cards (synthetic).

Only views with no real widget on the stack are mocked here; the rest of the
Trading Intelligence app places the real techtrade ``tt_*`` and
``pi_paper_*`` widgets (Portfolio Intelligence) and OpenBB Platform market
widgets. Paper only: nothing in this module can submit an order.
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

from typing import Any

from .registry import Params, col, metric, widget

TI = ("household_id", "as_of")
TI_SYM = (*TI, "symbol")
SUB = "Trading Intelligence"
APP_NAMES = ("Personal Financial Advisor", "Trading Intelligence", "Portfolio Manager")


# === Navigation (chrome) =====================================================
@widget(
    "nav_apps",
    "Apps in this Workspace",
    "markdown",
    40,
    4,
    params=TI,
    sub="Chrome",
    desc="Links between the three advisor apps. The context header's app "
    "switcher opens each app in place.",
)
def nav_apps(_: Params) -> str:
    return (
        "**Apps:** 🧭 **Personal Financial Advisor** (household, documents, tax, "
        "plans) · 📈 **Trading Intelligence** (market, signals, *paper* trading) · "
        "🗂️ **Portfolio Manager** (buckets, models, drift, tax lots, walled-off "
        "trading accounts).  \n"
        "Switch with the **App** buttons in the context header, or open any of "
        "them from the [Apps page](/app). Household, as-of, scenario and symbol "
        "carry the same meaning in all three."
    )


@widget(
    "nav_pf_pm",
    "Managed in Portfolio Manager",
    "markdown",
    40,
    4,
    params=TI,
    sub="Chrome",
    desc="Portfolio summary card linking to the Portfolio Manager app.",
)
def nav_pf_pm(_: Params) -> str:
    return (
        "**Portfolio summary.** Buckets, profiles and models, allocation and "
        "drift, rebalancing previews, performance attribution, tax lots and "
        "harvesting, and the walled-off trading accounts are managed in "
        "**Portfolio Manager** → use the header's **App** switcher "
        "(or the [Apps page](/app)). Market research and paper trading live in "
        "**Trading Intelligence**."
    )


@widget(
    "ti_paper_guard",
    "PAPER ONLY",
    "markdown",
    40,
    2,
    params=TI,
    sub="Chrome",
    desc="Paper-only guard for the trading tabs.",
)
def ti_paper_guard(_: Params) -> str:
    return (
        "🧪 **PAPER ONLY.** Plans and batches are simulated and need your approval. "
        "There is **no live order routing** anywhere in this Workspace; the live "
        "IBKR account is a read-only mirror in Portfolio Manager → Trading Accounts."
    )


# === Market Overview =========================================================
@widget(
    "ti_mkt_heat",
    "Sector Heatmap",
    "table",
    40,
    6,
    params=TI,
    sub=SUB,
    desc="Sector performance over 1 day, 5 days and 1 month (the real sector "
    "snapshot route needs a date and returned an error on the stack).",
    columns=[
        col("sector", "Sector"),
        col("d1", "1D (%)", "num"),
        col("d5", "5D (%)", "num"),
        col("m1", "1M (%)", "num"),
    ],
)
def ti_mkt_heat(_: Params) -> list[dict[str, Any]]:
    rows = [
        ("Technology", 1.2, 2.8, 4.1),
        ("Financials", 0.4, 1.1, 3.0),
        ("Health Care", -0.3, 0.2, 1.4),
        ("Energy", -1.1, -2.4, -3.2),
        ("Industrials", 0.6, 1.5, 2.2),
        ("Utilities", -0.2, 0.1, 0.9),
    ]
    return [{"sector": s, "d1": a, "d5": b, "m1": c} for s, a, b, c in rows]


@widget(
    "ti_mkt_breadth",
    "Market Breadth",
    "metric",
    20,
    8,
    params=TI,
    sub=SUB,
    desc="Advancers/decliners, share above the 50-day average, new highs/lows.",
)
def ti_mkt_breadth(_: Params) -> list[dict[str, Any]]:
    return [
        metric("Adv / Dec", "1,912 / 1,104"),
        metric("% above 50d", "61%", "+4 pp"),
        metric("New highs / lows", "148 / 37"),
        metric("Up volume", "64%"),
    ]


@widget(
    "ti_mkt_regime",
    "Market Regime",
    "markdown",
    16,
    8,
    params=TI,
    sub=SUB,
    desc="Regime label and its inputs (no regime widget is served on the stack).",
)
def ti_mkt_regime(_: Params) -> str:
    return (
        "### Regime: **Risk-on, low volatility**\n"
        "- Trend: S&P 500 above its 50/200-day averages\n"
        "- Volatility: VIX 14.2 (20th percentile, 1y)\n"
        "- Breadth: 61% above 50-day\n"
        "- Rates: 10y flat over 1 month\n\n"
        "_Signals in this regime: long-biased confluence, normal sizing._"
    )


# === Screener & Signals ======================================================
@widget(
    "ti_scr_watch",
    "Watchlist",
    "table",
    40,
    6,
    params=TI_SYM,
    sub=SUB,
    desc="Your watchlist with the latest confluence signal and whether it is held.",
    columns=[
        col("symbol", "Symbol"),
        col("signal", "Signal"),
        col("votes", "Votes L/S"),
        col("held", "Held (advisor book)"),
        col("note", "Note"),
    ],
)
def ti_scr_watch(_: Params) -> list[dict[str, Any]]:
    rows = [
        ("NVDA", "LONG", "5/1", "yes", "near 20d high"),
        ("JPM", "LONG", "4/2", "yes", "ADX weak"),
        ("XOM", "SHORT", "1/4", "yes", "below 50d"),
        ("AMD", "NEUTRAL", "3/3", "no", "earnings in 9 days"),
    ]
    return [
        {"symbol": s, "signal": g, "votes": v, "held": h, "note": n}
        for s, g, v, h, n in rows
    ]


# === Trade Plans & Paper Orders ==============================================
@widget(
    "ti_plan_sizer",
    "Risk-% Position Sizer",
    "markdown",
    16,
    9,
    params=TI_SYM,
    sub=SUB,
    desc="Risk-percent sizing for the selected symbol on the paper account.",
)
def ti_plan_sizer(p: Params) -> str:
    sym = p.get("symbol") or "NVDA"
    return (
        f"### Size **{sym}** (paper)\n"
        "- Paper equity: 100,000 · risk per trade **0.5%** = 500\n"
        "- Entry 182.10 · stop 176.40 → risk/share 5.70\n"
        "- **Size: 87 shares** (cap 20% of equity respected)\n"
        "- Target 1: 193.50 (2R) · Target 2: 199.20 (3R)\n\n"
        "_Sizing preview only. Batches go to approval; no live routing._"
    )


# === Risk & Journal ==========================================================
@widget(
    "ti_risk_cooldowns",
    "Cooldowns & Caps",
    "table",
    40,
    4,
    params=TI,
    sub=SUB,
    desc="Per-symbol cooldowns after a stop-out and the session caps in force.",
    columns=[
        col("rule", "Rule"),
        col("scope", "Scope"),
        col("state", "State"),
        col("until", "Until"),
    ],
)
def ti_risk_cooldowns(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "rule": "Cooldown after stop",
            "scope": "XOM",
            "state": "active",
            "until": "14:30 ET",
        },
        {
            "rule": "Max open positions",
            "scope": "session",
            "state": "3 / 5",
            "until": "-",
        },
        {
            "rule": "Daily loss cap",
            "scope": "session",
            "state": "-0.4% / -2%",
            "until": "-",
        },
    ]
