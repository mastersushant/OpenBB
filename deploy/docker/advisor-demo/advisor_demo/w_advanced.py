"""Widgets for the Advanced / Research apps (synthetic)."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

from typing import Any

from . import data, settings_status
from .registry import Params, col, figure, metric, widget

ADV = ("household_id", "as_of")
ADV_SYM = (*ADV, "symbol")
DEMO_ONLY = (
    "> 🧪 **DEMO ONLY · PAPER ONLY.** Live order routing is out of scope. "
    "Nothing here is submitted anywhere."
)


def _sym(p: Params) -> str:
    return p.get("symbol") or "NVDA"


# === Portfolio Intelligence ================================================
@widget(
    "pi_alerts",
    "Alerts on Held Names",
    "newsfeed",
    20,
    12,
    params=ADV,
    sub="Portfolio Intelligence",
    desc="Material news, 8-K filings and concentration alerts for held symbols.",
)
def pi_alerts(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "title": f"[{s}] {t}",
            "date": d,
            "author": kind,
            "excerpt": body,
            "body": f"{body}\n\n_Synthetic alert. Source link: evidence://alerts/{s}_",
        }
        for d, s, t, body, kind in data.NEWS_ALERTS
    ]


@widget(
    "pi_alert_rules",
    "Alert Rules",
    "table",
    20,
    12,
    params=ADV,
    sub="Portfolio Intelligence",
    desc="Configured alert rules and when each last fired.",
    columns=[
        col("rule", "Rule"),
        col("scope", "Scope"),
        col("threshold", "Threshold"),
        col("last", "Last fired"),
        col("state", "State"),
    ],
)
def pi_alert_rules(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "rule": "8-K material event",
            "scope": "held names",
            "threshold": "Items 1-9",
            "last": "2026-11-30",
            "state": "🟢 on",
        },
        {
            "rule": "Sector concentration",
            "scope": "book",
            "threshold": "> 35%",
            "last": "2026-11-29",
            "state": "🟢 on",
        },
        {
            "rule": "Single-name weight",
            "scope": "book",
            "threshold": "> 10%",
            "last": "never",
            "state": "🟢 on",
        },
        {
            "rule": "Insider selling cluster",
            "scope": "held names",
            "threshold": "3 in 30d",
            "last": "2026-10-14",
            "state": "🟢 on",
        },
        {
            "rule": "Earnings transcript keywords",
            "scope": "held names",
            "threshold": "-",
            "last": "-",
            "state": "⛔ unavailable on current data plan",
        },
    ]


@widget(
    "pi_institutional",
    "Institutional Holders (13F)",
    "table",
    20,
    10,
    params=ADV_SYM,
    sub="Portfolio Intelligence",
    desc="Largest 13F filers in the selected symbol, quarter over quarter.",
    columns=[
        col("holder", "Holder"),
        col("shares_m", "Shares (M)", "num"),
        col("change", "QoQ change", "pct"),
        col("pct_out", "% outstanding", "pct"),
        col("filed", "Filed", "date"),
    ],
)
def pi_institutional(_: Params) -> list[dict[str, Any]]:
    rows = [
        ("Index Fund Co (fictional)", 2110.5, 0.012, 0.086),
        ("Big Asset Mgmt (fictional)", 1890.2, -0.004, 0.077),
        ("State Street-like (fictional)", 980.7, 0.021, 0.040),
        ("Growth Partners (fictional)", 420.3, -0.081, 0.017),
    ]
    return [
        {"holder": h, "shares_m": s, "change": c, "pct_out": o, "filed": "2026-11-14"}
        for h, s, c, o in rows
    ]


@widget(
    "pi_insider",
    "Insider Transactions",
    "table",
    20,
    10,
    params=ADV_SYM,
    sub="Portfolio Intelligence",
    desc="Form 4 insider buys and sells (synthetic).",
    columns=[
        col("date", "Date", "date"),
        col("insider", "Insider"),
        col("role", "Role"),
        col("type", "Type"),
        col("shares", "Shares", "num"),
        col("price", "Price", "num"),
        col("plan", "10b5-1"),
    ],
)
def pi_insider(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "date": "2026-11-28",
            "insider": "Director A",
            "role": "Director",
            "type": "Sell",
            "shares": 12000,
            "price": 181.2,
            "plan": "yes",
        },
        {
            "date": "2026-11-12",
            "insider": "Officer B",
            "role": "EVP",
            "type": "Sell",
            "shares": 4500,
            "price": 176.9,
            "plan": "yes",
        },
        {
            "date": "2026-10-03",
            "insider": "Director C",
            "role": "Director",
            "type": "Buy",
            "shares": 800,
            "price": 162.4,
            "plan": "no",
        },
    ]


@widget(
    "pi_congress",
    "Congressional Trades (Senate / House)",
    "table",
    20,
    10,
    params=ADV_SYM,
    sub="Portfolio Intelligence",
    desc="Disclosed trades by members of Congress (synthetic names).",
    columns=[
        col("disclosed", "Disclosed", "date"),
        col("member", "Member"),
        col("chamber", "Chamber"),
        col("type", "Type"),
        col("range", "Amount range"),
    ],
)
def pi_congress(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "disclosed": "2026-11-20",
            "member": "Sen. Example (fictional)",
            "chamber": "Senate",
            "type": "Purchase",
            "range": "$15k-$50k",
        },
        {
            "disclosed": "2026-11-06",
            "member": "Rep. Sample (fictional)",
            "chamber": "House",
            "type": "Sale (partial)",
            "range": "$1k-$15k",
        },
    ]


@widget(
    "pi_nport",
    "Fund Holdings (N-PORT)",
    "table",
    20,
    10,
    params=ADV_SYM,
    sub="Portfolio Intelligence",
    desc="Mutual funds and ETFs reporting the symbol in N-PORT filings.",
    columns=[
        col("fund", "Fund"),
        col("weight", "Weight in fund", "pct"),
        col("value_m", "Value ($M)", "num"),
        col("period", "Period"),
    ],
)
def pi_nport(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "fund": "Total US Market ETF",
            "weight": 0.061,
            "value_m": 98_200,
            "period": "2026-09",
        },
        {
            "fund": "Tech Select ETF (fictional)",
            "weight": 0.142,
            "value_m": 10_300,
            "period": "2026-09",
        },
        {
            "fund": "Target Date 2050 Fund (fictional)",
            "weight": 0.031,
            "value_m": 640,
            "period": "2026-09",
        },
    ]


@widget(
    "pi_plan_blocked",
    "Unavailable on Current Data Plan",
    "markdown",
    20,
    10,
    params=ADV_SYM,
    sub="Portfolio Intelligence",
    desc="Items the current market-data plan cannot serve. Shown explicitly instead "
    "of as empty widgets.",
)
def pi_plan_blocked(p: Params) -> str:
    return (
        f"#### ⛔ Unavailable on current data plan · {_sym(p)}\n"
        "| Item | Needed tier | What you see instead |\n|---|---|---|\n"
        "| Earnings call transcripts | higher tier | this notice |\n"
        "| Full institutional holder list | higher tier | top holders only (13F widget) |\n"
        "| Transcript keyword alerts | higher tier | rule shown as unavailable |\n\n"
        "_Unavailable ≠ empty ≠ zero. Nothing is inferred for these items._"
    )


@widget(
    "pi_etf_xray",
    "ETF Look-through X-ray",
    "chart",
    20,
    10,
    params=ADV,
    sub="Portfolio Intelligence",
    desc="Effective exposure to underlying names after looking through ETFs and funds.",
)
def pi_etf_xray(_: Params) -> dict[str, Any]:
    names = ["NVDA", "EXMP", "MSFT", "AAPL", "AMZN", "JPM", "Other"]
    direct = [2.9, 8.7, 3.4, 0, 0, 1.6, 0]
    via = [2.1, 0, 2.2, 2.6, 1.5, 0.6, 0]
    return figure(
        [
            {"type": "bar", "x": names[:-1], "y": direct[:-1], "name": "Direct %"},
            {"type": "bar", "x": names[:-1], "y": via[:-1], "name": "Via ETFs %"},
        ],
        "Effective exposure (% of book)",
        barmode="stack",
    )


@widget(
    "pi_etf_overlap",
    "ETF Overlap",
    "table",
    20,
    10,
    params=ADV,
    sub="Portfolio Intelligence",
    desc="Pairwise holdings overlap between held funds.",
    columns=[
        col("pair", "Pair"),
        col("overlap", "Overlap", "pct"),
        col("top", "Top shared names"),
    ],
)
def pi_etf_overlap(_: Params) -> list[dict[str, Any]]:
    return [
        {"pair": "VTI / SCHD", "overlap": 0.18, "top": "JPM, XOM, JNJ"},
        {"pair": "VTI / TDF2050", "overlap": 0.54, "top": "NVDA, MSFT, AAPL"},
        {"pair": "VXUS / TDF2050", "overlap": 0.27, "top": "intl large caps"},
    ]


@widget(
    "pi_index_constituents",
    "Index Constituents",
    "table",
    40,
    9,
    params=ADV,
    sub="Portfolio Intelligence",
    desc="Held names and their membership/weight in reference indices.",
    columns=[
        col("symbol", "Symbol"),
        col("sp500", "S&P 500 weight", "pct"),
        col("ndx", "Nasdaq-100 weight", "pct"),
        col("dow", "Dow member"),
        col("held", "Held weight", "pct"),
    ],
)
def pi_index_constituents(_: Params) -> list[dict[str, Any]]:
    return [
        {"symbol": "NVDA", "sp500": 0.071, "ndx": 0.092, "dow": "yes", "held": 0.029},
        {"symbol": "MSFT", "sp500": 0.064, "ndx": 0.083, "dow": "yes", "held": 0.034},
        {"symbol": "JPM", "sp500": 0.015, "ndx": None, "dow": "yes", "held": 0.016},
        {"symbol": "XOM", "sp500": 0.009, "ndx": None, "dow": "no", "held": 0.013},
        {"symbol": "JNJ", "sp500": 0.009, "ndx": None, "dow": "yes", "held": 0.016},
        {"symbol": "EXMP", "sp500": None, "ndx": None, "dow": "no", "held": 0.087},
    ]


# === Stock Research / Deep Dive ============================================
@widget(
    "sr_profile",
    "Company Profile",
    "markdown",
    16,
    8,
    params=ADV_SYM,
    sub="Stock Research",
    desc="Profile header for the selected symbol (synthetic).",
)
def sr_profile(p: Params) -> str:
    s = _sym(p)
    return (
        f"### {s} · synthetic profile\n"
        "**Sector:** Technology · **Industry:** Semiconductors · **Exchange:** NASDAQ  \n"
        "**Price:** $182.10 (+1.4%) · **Market cap:** $4.4T · **52w:** 98.2 – 195.0  \n"
        "**Held:** yes (2.9% of book, 2 lots) · **Data:** demo snapshot 2026-11-29"
    )


@widget(
    "sr_kpis",
    "Fundamentals & Quality",
    "metric",
    24,
    5,
    params=ADV_SYM,
    sub="Stock Research",
    desc="Key fundamental and quality metrics.",
)
def sr_kpis(_: Params) -> list[dict[str, Any]]:
    return [
        metric("Revenue growth (TTM)", "61%", "+8 pp"),
        metric("Gross margin", "74.8%"),
        metric("ROIC", "68%"),
        metric("Piotroski F", "8 / 9"),
        metric("Altman Z", "18.2", "safe"),
    ]


@widget(
    "sr_financials",
    "Revenue, Income & Margin",
    "chart",
    24,
    10,
    params=ADV_SYM,
    sub="Stock Research",
    desc="Five fiscal years of revenue, net income and margin.",
)
def sr_financials(_: Params) -> dict[str, Any]:
    yrs = ["FY22", "FY23", "FY24", "FY25", "FY26"]
    return figure(
        [
            {
                "type": "bar",
                "x": yrs,
                "y": [26.9, 27.0, 60.9, 130.5, 196.0],
                "name": "Revenue $B",
            },
            {
                "type": "bar",
                "x": yrs,
                "y": [9.8, 4.4, 29.8, 72.9, 108.0],
                "name": "Net income $B",
            },
            {
                "type": "scatter",
                "x": yrs,
                "y": [36, 16, 49, 56, 55],
                "name": "Net margin %",
                "yaxis": "y2",
            },
        ],
        "Financials (synthetic)",
        barmode="group",
        yaxis2={"overlaying": "y", "side": "right", "ticksuffix": "%"},
    )


@widget(
    "sr_quality",
    "Quality Checklist",
    "table",
    16,
    10,
    params=ADV_SYM,
    sub="Stock Research",
    desc="PASS/CAUTION/FAIL red-flag checks.",
    columns=[col("check", "Check"), col("result", "Result"), col("detail", "Detail")],
)
def sr_quality(_: Params) -> list[dict[str, Any]]:
    return [
        {"check": "Share count dilution", "result": "PASS", "detail": "-0.4% YoY"},
        {"check": "Accruals quality", "result": "PASS", "detail": "CFO > NI"},
        {
            "check": "Customer concentration",
            "result": "CAUTION",
            "detail": "top 2 = 34%",
        },
        {"check": "Inventory build", "result": "CAUTION", "detail": "+48% vs rev +61%"},
        {"check": "Going concern / restatement", "result": "PASS", "detail": "none"},
    ]


@widget(
    "sr_peers",
    "Valuation vs Peers",
    "table",
    24,
    9,
    params=ADV_SYM,
    sub="Stock Research",
    desc="Multiples and growth against a peer set.",
    columns=[
        col("symbol", "Symbol"),
        col("pe", "P/E", "num"),
        col("fwd_pe", "Fwd P/E", "num"),
        col("ev_sales", "EV/Sales", "num"),
        col("gm", "Gross margin %", "num"),
        col("growth", "Rev growth %", "num"),
    ],
)
def sr_peers(_: Params) -> list[dict[str, Any]]:
    return [
        {"symbol": s, "pe": pe, "fwd_pe": f, "ev_sales": e, "gm": g, "growth": gr}
        for s, pe, f, e, g, gr in data.PEERS
    ]


@widget(
    "sr_valuation",
    "Fair-value Range",
    "chart",
    16,
    9,
    params=ADV_SYM,
    sub="Stock Research",
    desc="DCF, multiples and analyst ranges vs price.",
)
def sr_valuation(_: Params) -> dict[str, Any]:
    methods = ["DCF (base)", "Peer multiples", "Analyst targets"]
    return figure(
        [
            {
                "type": "bar",
                "orientation": "h",
                "y": methods,
                "x": [70, 55, 60],
                "base": [140, 150, 165],
                "name": "Range",
            },
            {
                "type": "scatter",
                "mode": "markers",
                "y": methods,
                "x": [182.1] * 3,
                "name": "Price",
                "marker": {"size": 12, "symbol": "diamond"},
            },
        ],
        "Fair value range ($/share)",
    )


@widget(
    "sr_technicals",
    "Technicals",
    "chart",
    24,
    10,
    params=ADV_SYM,
    sub="Stock Research",
    desc="Price with SMA20/SMA50 (synthetic series).",
)
def sr_technicals(_: Params) -> dict[str, Any]:
    days = [f"2026-{m:02d}-{d:02d}" for m in (9, 10, 11) for d in (1, 8, 15, 22)]
    px = [158, 162, 160, 167, 171, 169, 175, 178, 174, 180, 179, 182]
    sma20 = [None, None, 160, 163, 166, 168, 171, 174, 175, 177, 178, 180]
    sma50 = [None, None, None, None, 162, 164, 166, 168, 170, 172, 173, 175]
    return figure(
        [
            {"type": "scatter", "x": days, "y": px, "name": "Close"},
            {
                "type": "scatter",
                "x": days,
                "y": sma20,
                "name": "SMA20",
                "line": {"dash": "dot"},
            },
            {
                "type": "scatter",
                "x": days,
                "y": sma50,
                "name": "SMA50",
                "line": {"dash": "dash"},
            },
        ],
        "Price & moving averages",
    )


@widget(
    "sr_verdict",
    "P7 Verdict",
    "markdown",
    16,
    10,
    params=ADV_SYM,
    sub="Stock Research",
    desc="Seven-phase pipeline verdict with entry, stop and staged-entry levels. "
    "Reference levels, not advice.",
)
def sr_verdict(p: Params) -> str:
    return (
        f"### {_sym(p)} · P7 verdict: **ACCUMULATE ON PULLBACK** (score 71/100)\n"
        "| Level | Price | Rule |\n|---|---|---|\n"
        "| Entry 1 (40%) | $176.00 | SMA20 retest |\n"
        "| Entry 2 (35%) | $168.50 | SMA50 retest |\n"
        "| Entry 3 (25%) | $158.00 | prior breakout |\n"
        "| Stop | $149.00 | below 50d swing low |\n"
        "| Trim | $210.00 | +2 ATR above fair value |\n\n"
        "_You are your own decision-maker. Synthetic demo levels._"
    )


@widget(
    "sr_compare",
    "Ticker Comparison",
    "table",
    40,
    8,
    params=ADV_SYM,
    sub="Stock Research",
    desc="Side-by-side comparison of up to four tickers.",
    columns=[
        col("metric", "Metric", pinned="left"),
        col("NVDA", "NVDA"),
        col("AMD", "AMD"),
        col("AVGO", "AVGO"),
        col("MSFT", "MSFT"),
    ],
)
def sr_compare(_: Params) -> list[dict[str, Any]]:
    rows = [
        ("P7 verdict", "ACCUMULATE", "HOLD", "ACCUMULATE", "HOLD"),
        ("Composite score", "71", "58", "68", "62"),
        ("Fwd P/E", "32.1", "28.4", "26.0", "31.5"),
        ("Rev growth", "61%", "24%", "19%", "15%"),
        ("Red flags", "0 FAIL / 2 CAUTION", "1 CAUTION", "0", "0"),
        ("Held", "yes", "no", "no", "yes"),
    ]
    return [dict(zip(("metric", "NVDA", "AMD", "AVGO", "MSFT"), r)) for r in rows]


# === TechTrade ==============================================================
@widget(
    "tt_banner",
    "Demo-only Banner",
    "markdown",
    40,
    2,
    params=ADV,
    sub="TechTrade",
    desc="Paper-only / live routing out of scope.",
)
def tt_banner(_: Params) -> str:
    return DEMO_ONLY


@widget(
    "tt_screener",
    "Segment Screener",
    "table",
    24,
    10,
    params=ADV,
    sub="TechTrade",
    desc="Screened symbols by market segment with signal and liquidity.",
    columns=[
        col("symbol", "Symbol", pinned="left"),
        col("segment", "Segment"),
        col("chg", "1d %", "num"),
        col("rvol", "Rel. volume", "num"),
        col("signal", "Signal"),
        col("score", "Confluence", "num"),
    ],
)
def tt_screener(_: Params) -> list[dict[str, Any]]:
    extra = [
        ("AMD", "Semis", 2.1, 1.6, "LONG", 4),
        ("BAC", "Banks", 0.8, 1.1, "NEUTRAL", 3),
        ("CVX", "Energy", -1.4, 1.3, "SHORT", 4),
    ]
    base = [
        (s, seg, 1.2 if d == "LONG" else -0.9, 1.4, d, v)
        for s, seg, d, v, _a, _w in data.SIGNALS
    ]
    return [
        {"symbol": s, "segment": g, "chg": c, "rvol": r, "signal": d, "score": v}
        for s, g, c, r, d, v in base + extra
    ]


@widget(
    "tt_movers",
    "Top Movers by Segment",
    "chart",
    16,
    10,
    params=ADV,
    sub="TechTrade",
    desc="Strongest mover per segment from the latest EOD snapshot.",
)
def tt_movers(_: Params) -> dict[str, Any]:
    seg = ["Semis", "Software", "Banks", "Energy", "Pharma", "Retail"]
    return figure(
        [
            {
                "type": "bar",
                "x": seg,
                "y": [3.8, 1.9, 1.2, -2.4, 0.9, -1.1],
                "text": ["NVDA", "MSFT", "JPM", "XOM", "JNJ", "TGT"],
                "name": "% change",
            }
        ],
        "Top mover per segment (EOD, %)",
    )


@widget(
    "tt_confluence",
    "Confluence Signals",
    "table",
    24,
    9,
    params=ADV,
    sub="TechTrade",
    desc="Direction with per-indicator vote counts.",
    columns=[
        col("symbol", "Symbol"),
        col("segment", "Segment"),
        col("direction", "Direction"),
        col("for", "Votes for", "num"),
        col("against", "Votes against", "num"),
        col("why", "Why"),
    ],
)
def tt_confluence(_: Params) -> list[dict[str, Any]]:
    return [
        {"symbol": s, "segment": g, "direction": d, "for": f, "against": a, "why": w}
        for s, g, d, f, a, w in data.SIGNALS
    ]


@widget(
    "tt_votes",
    "Why Long? Indicator Votes",
    "table",
    16,
    9,
    params=ADV_SYM,
    sub="TechTrade",
    desc="Per-indicator vote for the selected symbol.",
    columns=[
        col("indicator", "Indicator"),
        col("value", "Value"),
        col("vote", "Vote"),
        col("rule", "Rule"),
    ],
)
def tt_votes(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "indicator": "EMA 20/50",
            "value": "20 > 50",
            "vote": "👍 long",
            "rule": "cross up",
        },
        {
            "indicator": "MACD",
            "value": "+1.8 / signal +1.1",
            "vote": "👍 long",
            "rule": "MACD > signal",
        },
        {"indicator": "RSI 14", "value": "61", "vote": "👍 long", "rule": "50-70"},
        {
            "indicator": "OBV",
            "value": "rising 10d",
            "vote": "👍 long",
            "rule": "slope > 0",
        },
        {"indicator": "ADX", "value": "27", "vote": "👍 long", "rule": "> 25 trend"},
        {
            "indicator": "Bollinger",
            "value": "near upper",
            "vote": "👎 extended",
            "rule": "< upper band",
        },
    ]


@widget(
    "tt_plans",
    "Trade Plans",
    "table",
    24,
    9,
    params=ADV,
    sub="TechTrade",
    desc="Plans with market or limit entries, stop, target and R:R.",
    columns=[
        col("symbol", "Symbol"),
        col("side", "Side"),
        col("entry_type", "Entry"),
        col("entry", "Entry px", "num"),
        col("stop", "Stop", "num"),
        col("target", "Target", "num"),
        col("rr", "R:R", "num"),
        col("qty", "Qty", "num"),
    ],
)
def tt_plans(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "symbol": "NVDA",
            "side": "BUY",
            "entry_type": "LIMIT",
            "entry": 178.5,
            "stop": 171.0,
            "target": 196.0,
            "rr": 2.3,
            "qty": 40,
        },
        {
            "symbol": "JPM",
            "side": "BUY",
            "entry_type": "MARKET",
            "entry": 268.9,
            "stop": 259.0,
            "target": 290.0,
            "rr": 2.1,
            "qty": 25,
        },
        {
            "symbol": "XOM",
            "side": "SELL SHORT",
            "entry_type": "LIMIT",
            "entry": 113.5,
            "stop": 118.0,
            "target": 104.0,
            "rr": 2.1,
            "qty": 60,
        },
    ]


@widget(
    "tt_batches",
    "Paper Order Batches",
    "table",
    16,
    9,
    params=ADV,
    sub="TechTrade",
    desc="Paper batches and their approval gates. Nothing executes without approval.",
    columns=[
        col("batch", "Batch"),
        col("orders", "Orders", "num"),
        col("gates", "Gates"),
        col("approval", "Approval"),
        col("state", "State"),
    ],
)
def tt_batches(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "batch": "PB-1130-01",
            "orders": 3,
            "gates": "G1-G8 ✅",
            "approval": "required",
            "state": "⏳ awaiting approval",
        },
        {
            "batch": "PB-1129-02",
            "orders": 2,
            "gates": "G4 ❌ sector cap",
            "approval": "blocked",
            "state": "⛔ blocked",
        },
        {
            "batch": "PB-1128-01",
            "orders": 4,
            "gates": "G1-G8 ✅",
            "approval": "approved",
            "state": "✅ paper-filled",
        },
    ]


# === Intraday paper trading =================================================
@widget(
    "id_session",
    "Session Status",
    "metric",
    40,
    5,
    params=ADV,
    sub="Intraday Paper",
    desc="Market session state, paper equity and open risk.",
)
def id_session(_: Params) -> list[dict[str, Any]]:
    return [
        metric("Session", "OPEN (early close 13:00 ET)"),
        metric("Pre-market", "done"),
        metric("Paper equity", "$100,842", "+0.84%"),
        metric("Open risk", "1.6% of equity"),
        metric("Kill switch", "armed"),
    ]


@widget(
    "id_snapshot",
    "Market Snapshot",
    "table",
    20,
    9,
    params=ADV,
    sub="Intraday Paper",
    desc="Index and sector ETF snapshot (synthetic, delayed).",
    columns=[
        col("symbol", "Symbol"),
        col("last", "Last", "num"),
        col("chg", "Chg %", "num"),
        col("breadth", "Breadth"),
    ],
)
def id_snapshot(_: Params) -> list[dict[str, Any]]:
    return [
        {"symbol": s, "last": last, "chg": c, "breadth": b}
        for s, last, c, b in (
            ("SPY", 684.2, 0.42, "62% up"),
            ("QQQ", 611.9, 0.71, "68% up"),
            ("IWM", 241.3, -0.18, "48% up"),
            ("XLK", 289.4, 0.95, "74% up"),
            ("XLE", 88.1, -1.10, "22% up"),
        )
    ]


@widget(
    "id_alerts_mgr",
    "Alerts Manager",
    "table",
    20,
    9,
    params=ADV,
    sub="Intraday Paper",
    desc="Intraday price and signal alerts.",
    columns=[
        col("symbol", "Symbol"),
        col("condition", "Condition"),
        col("state", "State"),
        col("fired", "Fired at"),
    ],
)
def id_alerts_mgr(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "symbol": "NVDA",
            "condition": "crosses 180.00 up",
            "state": "fired",
            "fired": "10:14 ET",
        },
        {"symbol": "XOM", "condition": "RSI < 35", "state": "armed", "fired": "-"},
        {"symbol": "JPM", "condition": "VWAP reclaim", "state": "armed", "fired": "-"},
    ]


@widget(
    "id_positions",
    "Paper Positions (bracket exits)",
    "table",
    40,
    8,
    params=ADV,
    sub="Intraday Paper",
    desc="Live paper positions with bracket stop and target.",
    columns=[
        col("symbol", "Symbol"),
        col("side", "Side"),
        col("qty", "Qty", "num"),
        col("entry", "Entry", "num"),
        col("last", "Last", "num"),
        col("stop", "Stop", "num"),
        col("target", "Target", "num"),
        col("upnl", "Unrealized $", "num"),
        col("bracket", "Bracket"),
    ],
)
def id_positions(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "symbol": "NVDA",
            "side": "LONG",
            "qty": 40,
            "entry": 178.6,
            "last": 182.1,
            "stop": 174.0,
            "target": 188.0,
            "upnl": 140.0,
            "bracket": "OCO working",
        },
        {
            "symbol": "JPM",
            "side": "LONG",
            "qty": 25,
            "entry": 266.8,
            "last": 268.9,
            "stop": 262.0,
            "target": 276.0,
            "upnl": 52.5,
            "bracket": "OCO working",
        },
        {
            "symbol": "XOM",
            "side": "SHORT",
            "qty": 60,
            "entry": 113.2,
            "last": 112.6,
            "stop": 116.0,
            "target": 108.0,
            "upnl": 36.0,
            "bracket": "OCO working",
        },
    ]


@widget(
    "id_risk_gates",
    "Risk Gates G1-G8",
    "table",
    24,
    10,
    params=ADV,
    sub="Intraday Paper",
    desc="Pre-trade risk gates with current values.",
    columns=[
        col("gate", "Gate"),
        col("rule", "Rule"),
        col("current", "Current"),
        col("state", "State"),
    ],
)
def id_risk_gates(_: Params) -> list[dict[str, Any]]:
    gates = [
        ("G1", "Session open & not halted", "open", "✅"),
        ("G2", "Daily loss < 2%", "+0.84%", "✅"),
        ("G3", "Max open positions 6", "3", "✅"),
        ("G4", "Max 2 per sector", "Semis 1 · Banks 1 · Energy 1", "✅"),
        ("G5", "Max 1 per symbol", "all 1", "✅"),
        ("G6", "Position risk ≤ 0.75%", "max 0.6%", "✅"),
        ("G7", "No entry 15 min before close", "early close 13:00", "⚠️ 12:45 cutoff"),
        ("G8", "Validated strategy only", "PBO 0.18 / DSR 0.97", "✅"),
    ]
    return [{"gate": g, "rule": r, "current": c, "state": s} for g, r, c, s in gates]


@widget(
    "id_sector_counts",
    "Exposure by Sector / Symbol",
    "chart",
    16,
    10,
    params=ADV,
    sub="Intraday Paper",
    desc="Open position counts per sector vs the G4 cap.",
)
def id_sector_counts(_: Params) -> dict[str, Any]:
    seg = ["Semis", "Banks", "Energy", "Software", "Pharma"]
    return figure(
        [
            {"type": "bar", "x": seg, "y": [1, 1, 1, 0, 0], "name": "Open positions"},
            {
                "type": "scatter",
                "x": seg,
                "y": [2] * 5,
                "name": "G4 cap",
                "mode": "lines",
                "line": {"dash": "dash"},
            },
        ],
        "Positions per sector (G4)",
    )


@widget(
    "id_journal",
    "Session Journal",
    "table",
    24,
    10,
    params=ADV,
    sub="Intraday Paper",
    desc="Time-stamped decisions, fills and gate events for replay.",
    columns=[col("time", "Time"), col("event", "Event"), col("detail", "Detail")],
)
def id_journal(_: Params) -> list[dict[str, Any]]:
    return [
        {"time": "09:31", "event": "SIGNAL", "detail": "NVDA LONG 5/6 votes"},
        {"time": "09:32", "event": "GATES", "detail": "G1-G8 pass"},
        {
            "time": "09:32",
            "event": "PAPER FILL",
            "detail": "NVDA +40 @ 178.60, OCO set",
        },
        {
            "time": "10:05",
            "event": "BLOCKED",
            "detail": "AMD: G4 would exceed Semis cap? no; " "G5 ok; skipped by score",
        },
        {"time": "10:14", "event": "ALERT", "detail": "NVDA crossed 180.00"},
    ]


@widget(
    "id_replay",
    "Session Replay",
    "chart",
    16,
    10,
    params=ADV,
    sub="Intraday Paper",
    desc="Paper equity through the session with event markers.",
)
def id_replay(_: Params) -> dict[str, Any]:
    t = ["09:30", "10:00", "10:30", "11:00", "11:30", "12:00", "12:30"]
    return figure(
        [
            {
                "type": "scatter",
                "x": t,
                "y": [100000, 100120, 100310, 100280, 100590, 100760, 100842],
                "name": "Paper equity",
                "mode": "lines+markers",
            }
        ],
        "Paper equity (USD)",
    )


@widget(
    "id_eod",
    "EOD Report",
    "markdown",
    20,
    10,
    params=ADV,
    sub="Intraday Paper",
    desc="End-of-day paper session summary.",
)
def id_eod(p: Params) -> str:
    return (
        f"#### EOD report · {p['as_of']} (paper)\n"
        "- Trades: 3 · Win rate: 67% · Net: **+$842** (+0.84%)\n"
        "- Max drawdown intraday: -0.12%\n- Gate blocks: 1 (G7 cutoff)\n"
        "- Slippage vs plan: 0.03%\n\n_Synthetic. Paper only._"
    )


@widget(
    "id_validate",
    "Validate: PBO / Deflated Sharpe",
    "metric",
    20,
    10,
    params=ADV,
    sub="Intraday Paper",
    desc="Overfitting check for the strategy driving the session.",
)
def id_validate(_: Params) -> list[dict[str, Any]]:
    return [
        metric("Verdict", "PASS"),
        metric("PBO", "0.18", "< 0.5"),
        metric("Deflated Sharpe", "0.97", "> 0.95"),
        metric("Trials", 48),
    ]


# === Backtesting & Validation ===============================================
@widget(
    "bt_runs",
    "Reviewed-strategy Backtests",
    "table",
    24,
    9,
    params=ADV,
    sub="Backtesting",
    desc="Backtests of reviewed strategies (buy-and-hold, target-weight rebalance).",
    columns=[
        col("run", "Run"),
        col("strategy", "Strategy"),
        col("period", "Period"),
        col("cagr", "CAGR", "pct"),
        col("vol", "Vol", "pct"),
        col("mdd", "Max DD", "pct"),
        col("sharpe", "Sharpe", "num"),
    ],
)
def bt_runs(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "run": "BT-0412",
            "strategy": "Buy & hold (current book)",
            "period": "2016-2026",
            "cagr": 0.112,
            "vol": 0.168,
            "mdd": -0.31,
            "sharpe": 0.62,
        },
        {
            "run": "BT-0413",
            "strategy": "Target-weight 60/40, quarterly",
            "period": "2016-2026",
            "cagr": 0.081,
            "vol": 0.104,
            "mdd": -0.19,
            "sharpe": 0.66,
        },
        {
            "run": "BT-0414",
            "strategy": "Target-weight 70/30, 5% bands",
            "period": "2016-2026",
            "cagr": 0.093,
            "vol": 0.121,
            "mdd": -0.23,
            "sharpe": 0.67,
        },
    ]


@widget(
    "bt_equity",
    "Equity Curves",
    "chart",
    16,
    9,
    params=ADV,
    sub="Backtesting",
    desc="Growth of $1 for each run.",
)
def bt_equity(_: Params) -> dict[str, Any]:
    yrs = list(range(2016, 2027))

    def curve(r: float) -> list[float]:
        return [round((1 + r) ** (y - 2016), 2) for y in yrs]

    return figure(
        [
            {"type": "scatter", "x": yrs, "y": curve(0.112), "name": "BT-0412"},
            {"type": "scatter", "x": yrs, "y": curve(0.081), "name": "BT-0413"},
            {"type": "scatter", "x": yrs, "y": curve(0.093), "name": "BT-0414"},
        ],
        "Growth of $1",
    )


@widget(
    "bt_walkforward",
    "Walk-forward Windows",
    "chart",
    24,
    9,
    params=ADV,
    sub="Backtesting",
    desc="In-sample vs out-of-sample Sharpe per window.",
)
def bt_walkforward(_: Params) -> dict[str, Any]:
    w = [f"W{i}" for i in range(1, 9)]
    return figure(
        [
            {
                "type": "bar",
                "x": w,
                "y": [1.1, 0.9, 1.3, 1.0, 0.8, 1.2, 1.0, 0.9],
                "name": "IS",
            },
            {
                "type": "bar",
                "x": w,
                "y": [0.7, 0.6, 0.9, 0.4, 0.5, 0.8, 0.6, 0.7],
                "name": "OOS",
            },
        ],
        "Walk-forward Sharpe (IS vs OOS)",
        barmode="group",
    )


@widget(
    "bt_cpcv",
    "CPCV Paths",
    "table",
    16,
    9,
    params=ADV,
    sub="Backtesting",
    desc="Combinatorial purged cross-validation summary.",
    columns=[col("metric", "Metric"), col("value", "Value")],
)
def bt_cpcv(_: Params) -> list[dict[str, Any]]:
    return [
        {"metric": m, "value": v}
        for m, v in (
            ("Groups / test groups", "10 / 2"),
            ("Paths", "45"),
            ("Median OOS Sharpe", "0.64"),
            ("5th pct OOS Sharpe", "0.21"),
            ("Embargo", "5 days"),
        )
    ]


@widget(
    "bt_verdicts",
    "PBO / DSR Verdicts",
    "metric",
    40,
    5,
    params=ADV,
    sub="Backtesting",
    desc="Overfitting verdicts per strategy.",
)
def bt_verdicts(_: Params) -> list[dict[str, Any]]:
    return [
        metric("BT-0412 PBO", "0.22", "PASS"),
        metric("BT-0413 PBO", "0.12", "PASS"),
        metric("BT-0414 PBO", "0.41", "CAUTION"),
        metric("Best DSR", "0.96"),
        metric("Strategies tested", 3),
    ]


@widget(
    "bt_regime",
    "Regime Indicators",
    "chart",
    24,
    9,
    params=ADV,
    sub="Backtesting",
    desc="Volatility and trend regime over time.",
)
def bt_regime(_: Params) -> dict[str, Any]:
    return figure(
        [
            {
                "type": "scatter",
                "x": data.MONTHS,
                "y": [14, 15, 19, 22, 18, 16, 15, 17, 21, 18, 16, 15],
                "name": "Realized vol %",
            },
            {
                "type": "scatter",
                "x": data.MONTHS,
                "y": [1, 1, 0, -1, 0, 1, 1, 1, 0, 1, 1, 1],
                "name": "Trend regime (+1/0/-1)",
                "yaxis": "y2",
                "line": {"shape": "hv"},
            },
        ],
        "Regimes",
        yaxis2={"overlaying": "y", "side": "right", "range": [-1.5, 1.5]},
    )


@widget(
    "bt_nautilus",
    "Analysis → Nautilus Inputs (placeholder)",
    "markdown",
    16,
    9,
    params=ADV,
    sub="Backtesting",
    desc="Placeholder for strategy inputs handed from analysis to Nautilus.",
)
def bt_nautilus(_: Params) -> str:
    return (
        "#### 🚧 Analysis → Nautilus strategy inputs\n"
        "| Input | Source | State |\n|---|---|---|\n"
        "| Universe | P7 ACCUMULATE list | ready (5 symbols) |\n"
        "| Entry/stop levels | P7 verdict | ready |\n"
        "| Position sizing | risk budget 0.75% | ready |\n"
        "| Regime filter | regime widget | draft |\n\n"
        "_Placeholder: the Nautilus run itself is out of scope for this demo._"
    )


# === Data & Operations ======================================================
@widget(
    "ops_cache_kpis",
    "Cache Coverage",
    "metric",
    40,
    5,
    params=ADV,
    sub="Data & Ops",
    desc="Market-data cache coverage and freshness (synthetic numbers).",
)
def ops_cache_kpis(_: Params) -> list[dict[str, Any]]:
    return [
        metric("Symbols cached", "6,412"),
        metric("Endpoints covered", "187 / 214"),
        metric("Fresh (< SLA)", "96.8%"),
        metric("Plan-limited", 27),
        metric("Warming queue", 14),
    ]


@widget(
    "ops_coverage",
    "Coverage by Endpoint Family",
    "table",
    24,
    10,
    params=ADV,
    sub="Data & Ops",
    desc="Rows, freshness and SLA per endpoint family.",
    columns=[
        col("family", "Family"),
        col("rows_k", "Rows (k)", "num"),
        col("fresh", "Fresh", "pct"),
        col("sla", "SLA"),
        col("state", "State"),
    ],
)
def ops_coverage(_: Params) -> list[dict[str, Any]]:
    rows = [
        ("EOD prices", 18_400, 0.998, "1 day", "🟢"),
        ("Quotes", 6.4, 0.91, "15 min", "🟠"),
        ("Fundamentals", 2_100, 0.97, "7 days", "🟢"),
        ("13F / ownership", 880, 0.94, "quarterly", "🟢"),
        ("Transcripts", 0, 0.0, "-", "⛔ plan-limited"),
    ]
    return [
        {"family": f, "rows_k": r, "fresh": fr, "sla": s, "state": st}
        for f, r, fr, s, st in rows
    ]


@widget(
    "ops_freshness",
    "Freshness Over Time",
    "chart",
    16,
    10,
    params=ADV,
    sub="Data & Ops",
    desc="Share of cached rows within SLA by day.",
)
def ops_freshness(_: Params) -> dict[str, Any]:
    d = [f"11-{i:02d}" for i in range(17, 31)]
    return figure(
        [
            {
                "type": "scatter",
                "x": d,
                "y": [95, 96, 97, 96, 93, 97, 98, 97, 96, 97, 98, 97, 96, 97],
                "name": "% fresh",
            }
        ],
        "Rows within SLA (%)",
        yaxis={"range": [85, 100], "ticksuffix": "%"},
    )


@widget(
    "ops_warming",
    "Warming Jobs",
    "table",
    20,
    9,
    params=ADV,
    sub="Data & Ops",
    desc="Cache warming jobs and their states.",
    columns=[
        col("job", "Job"),
        col("scope", "Scope"),
        col("state", "State"),
        col("next", "Next run"),
    ],
)
def ops_warming(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "job": "warm-eod",
            "scope": "held + watchlist",
            "state": "✅ completed",
            "next": "2026-12-01 18:30",
        },
        {
            "job": "warm-fundamentals",
            "scope": "S&P 500",
            "state": "⏳ running 62%",
            "next": "-",
        },
        {
            "job": "warm-ownership",
            "scope": "held",
            "state": "❌ failed (retryable)",
            "next": "retry 2026-11-30 12:00",
        },
    ]


@widget(
    "ops_jobs",
    "Jobs Worker",
    "table",
    20,
    9,
    params=ADV,
    sub="Data & Ops",
    desc="Jobs-worker queue and recent runs.",
    columns=[
        col("run", "Run"),
        col("handler", "Handler"),
        col("state", "State"),
        col("duration", "Duration"),
        col("lease", "Lease"),
    ],
)
def ops_jobs(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "run": "R-9921",
            "handler": "refresh_positions",
            "state": "succeeded",
            "duration": "41s",
            "lease": "-",
        },
        {
            "run": "R-9922",
            "handler": "warm_cache",
            "state": "running",
            "duration": "6m",
            "lease": "4m left",
        },
        {
            "run": "R-9923",
            "handler": "eod_report",
            "state": "queued",
            "duration": "-",
            "lease": "-",
        },
    ]


@widget(
    "ops_readiness",
    "Readiness Audit",
    "table",
    24,
    9,
    params=ADV,
    sub="Data & Ops",
    desc="Readiness checks that gate private use. A running process is not 'ready'.",
    columns=[
        col("check", "Check"),
        col("result", "Result"),
        col("evidence", "Evidence"),
    ],
)
def ops_readiness(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "check": "Backup restore drill",
            "result": "🟠 overdue",
            "evidence": "vault never",
        },
        {"check": "LAN auth required", "result": "✅", "evidence": "session login"},
        {
            "check": "No localhost connector URLs",
            "result": "✅",
            "evidence": "seed audit",
        },
        {"check": "Local model fails closed", "result": "✅", "evidence": "route test"},
        {
            "check": "Private widgets need scope",
            "result": "⚪ unknown",
            "evidence": "not tested",
        },
    ]


@widget(
    "ops_mcp",
    "MCP Store Health",
    "table",
    16,
    9,
    params=ADV,
    sub="Data & Ops",
    desc="MCP server tools and store health.",
    columns=[
        col("server", "Server"),
        col("tools", "Tools", "num"),
        col("latency", "p50 latency"),
        col("state", "State"),
    ],
)
def ops_mcp(_: Params) -> list[dict[str, Any]]:
    return [
        {"server": "openbb-mcp", "tools": 212, "latency": "180 ms", "state": "🟢"},
        {"server": "fmp-cached-mcp", "tools": 64, "latency": "95 ms", "state": "🟢"},
        {
            "server": "evidence-store",
            "tools": 0,
            "latency": "-",
            "state": "⚪ not deployed",
        },
    ]


@widget(
    "ops_feedback",
    "Feedback Inbox",
    "table",
    40,
    8,
    params=(),
    sub="Data & Ops",
    desc="Open and recent SitePing feedback issues from the local Gitea "
    "(#1490): title, labels, state and created date only.",
    columns=[
        col("title", "Title"),
        col("labels", "Labels"),
        col("state", "State"),
        col("created", "Created", "date"),
        col("reason", "Reason"),
    ],
    extra={"endpoint": "ops/settings/feedback"},
)
def ops_feedback(_: Params) -> list[dict[str, Any]]:
    return settings_status.section("feedback")
