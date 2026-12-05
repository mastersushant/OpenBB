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

from .registry import Params, col, widget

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
# Real since #1508: sector heat, breadth and regime come from the OpenBB
# Platform backend (see apps.REAL), so no mock is served here.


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
