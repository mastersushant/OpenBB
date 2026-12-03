"""Widgets for the curated Personal Financial Advisor app (synthetic)."""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

import json
from typing import Any

from . import data
from .registry import (
    CTX,
    CTX_SYM,
    Params,
    amt,
    col,
    figure,
    hidden,
    household_name,
    metric,
    money,
    scale,
    sparse,
    widget,
)

FRESH = {"fresh": "🟢 fresh", "stale": "🟠 stale", "unknown": "⚪ unknown"}


def _accounts(p: Params) -> list[tuple]:
    scope = p.get("account_scope", "all")
    rows = [a for a in data.ACCOUNTS if scope == "all" or a[4] == scope]
    return rows[:3] if sparse(p) else rows


def _holdings(p: Params) -> list[dict[str, Any]]:
    rows = []
    total = sum(h[3] * h[5] for h in data.HOLDINGS)
    for sym, name, sector, qty, cost, price, acct in data.HOLDINGS:
        value = qty * price
        rows.append(
            {
                "symbol": sym,
                "name": name,
                "sector": sector,
                "account": acct,
                "qty": qty,
                "price": price,
                "value": value,
                "cost": qty * cost,
                "pnl": value - qty * cost,
                "pnl_pct": (price / cost - 1),
                "weight": value / total,
            }
        )
    return sorted(rows, key=lambda r: -r["value"])


# --- global chrome -------------------------------------------------------
@widget(
    "adv_context_bar",
    "Context & Trust Bar",
    "markdown",
    40,
    3,
    sub="Chrome",
    desc="Always-visible household, account scope, as-of date, scenario, coverage, "
    "freshness and reviewed-state badges. Change them with the linked "
    "parameters; every widget on the tab follows.",
)
def context_bar(p: Params) -> str:
    scen = data.SCENARIOS.get(p["scenario"], p["scenario"])
    hypo = "" if p["scenario"] == "baseline" else " · ⚠️ **HYPOTHETICAL**"
    cov = "3 of 9 accounts" if sparse(p) else "8 of 9 accounts (HSA: no statement)"
    mask = " · 🙈 amounts hidden" if hidden(p) else ""
    return (
        f"**{household_name(p)}** · Accounts: {data.ACCOUNT_SCOPES.get(p['account_scope'])}"
        f" · **As of {p['as_of']}** · Scenario: {scen}{hypo}{mask}  \n"
        f"Coverage: {cov} · Freshness: 🟢 6 fresh 🟠 1 stale ⚪ 1 unknown · "
        "Reviewed: ✅ 7 reviewed, 🔶 2 unreviewed · Route: 🔒 local/private · "
        "`SYNTHETIC DEMO DATA`"
    )


@widget(
    "adv_ai_context",
    "Context Sent to Assistant",
    "markdown",
    12,
    9,
    sub="Chrome",
    params=(*CTX, "view"),
    desc="Shows exactly what the right-side assistant receives for this view: "
    "explicit IDs and approved parameters only, never raw values.",
)
def ai_context(p: Params) -> str:
    payload = {
        "view": p.get("view"),
        "household_id": p["household_id"],
        "account_scope": p["account_scope"],
        "as_of": p["as_of"],
        "scenario": p["scenario"],
        "widgets_in_view": "[widget IDs + their params]",
    }
    return (
        "#### 🔒 Context sent to assistant\n"
        f"```json\n{json.dumps(payload, indent=1)}\n```\n"
        "**Never sent:** balances, holdings values, document text, account numbers, "
        "tax figures. The assistant asks for a cited widget instead.\n\n"
        "Open the assistant on the right (✨) and ask about this view."
    )


# --- Overview ------------------------------------------------------------
@widget(
    "adv_ov_kpis",
    "Household KPIs",
    "metric",
    28,
    5,
    sub="Overview",
    desc="Reconciled net worth, liquid cash, invested assets, liabilities and "
    "savings rate for the selected scope and as-of date.",
)
def ov_kpis(p: Params) -> list[dict[str, Any]]:
    k = scale(p)
    if sparse(p):
        return [
            metric("Net worth", "unknown", "coverage 3/9"),
            metric("Liquid cash", money(60_420, p)),
            metric("Invested", "unknown"),
            metric("Liabilities", money(0, p)),
            metric("Savings rate (12m)", "unknown"),
        ]
    return [
        metric("Net worth (reconciled)", money(1_117_151 * k, p), "+0.8% MoM"),
        metric("Liquid cash", money(58_105 * k, p), "-1.2%"),
        metric("Invested", money(1_377_746 * k, p), "+1.1%"),
        metric("Liabilities", money(-321_016 * k, p), "-0.4%"),
        metric("Savings rate (12m)", "27.4%", "+1.9 pp"),
    ]


@widget(
    "adv_ov_coverage",
    "Coverage & As-of",
    "markdown",
    12,
    5,
    sub="Overview",
    desc="Which accounts feed the totals, how fresh they are and what is excluded.",
)
def ov_coverage(p: Params) -> str:
    return (
        f"**As of {p['as_of']}** (valuation date)  \n"
        "✅ Included: 8 accounts · ⛔ Excluded: HSA (no statement)  \n"
        "🟠 Stale: Rewards Card (4 days)  \n"
        "Unpriced holdings: 0 · Unmapped: 0  \n"
        "_Unknown ≠ zero: excluded accounts are not counted as $0._"
    )


@widget(
    "adv_ov_networth",
    "Net Worth Trend",
    "chart",
    20,
    10,
    sub="Overview",
    desc="Reconciled month-end net worth for the last 12 months.",
)
def ov_networth(p: Params) -> dict[str, Any]:
    k = scale(p)
    y = [None if hidden(p) else v * k for v in data.NET_WORTH]
    return figure(
        [
            {
                "type": "scatter",
                "mode": "lines+markers",
                "x": data.MONTHS,
                "y": y,
                "name": "Net worth",
            }
        ],
        "Net worth (month-end, USD)",
        yaxis={"tickprefix": "$"},
    )


@widget(
    "adv_ov_cashflow",
    "Cash Flow (12 months)",
    "chart",
    20,
    10,
    sub="Overview",
    desc="Monthly inflow vs outflow; transfers and card repayments are excluded.",
)
def ov_cashflow(p: Params) -> dict[str, Any]:
    h = hidden(p)
    return figure(
        [
            {
                "type": "bar",
                "x": data.MONTHS,
                "y": None if h else data.INFLOW,
                "name": "Inflow",
            },
            {
                "type": "bar",
                "x": data.MONTHS,
                "y": None if h else data.OUTFLOW,
                "name": "Outflow",
            },
        ],
        "Cash flow (USD, transfers excluded)",
        barmode="relative",
    )


@widget(
    "adv_ov_allocation",
    "Allocation Snapshot",
    "chart",
    14,
    10,
    sub="Overview",
    desc="Asset-class mix of invested assets.",
)
def ov_allocation(p: Params) -> dict[str, Any]:
    return figure(
        [
            {
                "type": "pie",
                "hole": 0.55,
                "labels": [
                    "US equity",
                    "Intl equity",
                    "Bonds",
                    "Employer stock",
                    "Cash",
                ],
                "values": [52, 17, 14, 8.7, 8.3],
            }
        ],
        "Allocation (% of invested)",
    )


@widget(
    "adv_ov_obligations",
    "Upcoming Obligations",
    "table",
    26,
    8,
    sub="Overview",
    desc="Bills, tax payments and contributions due in the next 60 days. Unknown "
    "amounts stay 'unknown', never 0.",
    columns=[
        col("due", "Due", "date"),
        col("item", "Item"),
        col("account", "Account"),
        col("amount", "Amount", "money"),
        col("state", "State"),
        col("note", "Note"),
    ],
)
def ov_obligations(p: Params) -> list[dict[str, Any]]:
    if sparse(p):
        return []
    return [
        {"due": d, "item": i, "account": a, "amount": amt(v, p), "state": s, "note": n}
        for d, i, a, v, s, n in data.OBLIGATIONS
    ]


@widget(
    "adv_ov_attention",
    "Needs Attention",
    "newsfeed",
    14,
    8,
    sub="Overview",
    desc="Next actions: review items, stale sources and alerts, newest first.",
)
def ov_attention(p: Params) -> list[dict[str, Any]]:
    items = [
        (
            "2026-11-30",
            "Review 2 extracted fields (DOC-0104)",
            "Documents & Review",
            "ESPP purchase confirmation needs owner review before basis is accepted.",
        ),
        (
            "2026-11-29",
            "Possible duplicate statement (DOC-0105)",
            "Documents & Review",
            "Same bytes as DOC-0103. Keep both originals; mark one as duplicate.",
        ),
        (
            "2026-11-29",
            "Technology 41% > 35% guardrail",
            "Portfolio",
            "Concentration rose after the November move. See Portfolio > Concentration.",
        ),
        (
            "2026-11-26",
            "Rewards Card refresh is 4 days old",
            "Accounts",
            "Last statement pull failed. Reconnect or upload the statement.",
        ),
    ]
    return [
        {"title": t, "date": d, "author": src, "excerpt": body, "body": body}
        for d, t, src, body in items
    ]


# --- Accounts ------------------------------------------------------------
@widget(
    "adv_acct_kpis",
    "Account Health",
    "metric",
    28,
    5,
    sub="Accounts",
    desc="Approved accounts, freshness and reconciliation counts.",
)
def acct_kpis(p: Params) -> list[dict[str, Any]]:
    rows = _accounts(p)
    return [
        metric("Approved accounts", len(rows)),
        metric("Fresh", sum(r[6] == "fresh" for r in rows)),
        metric("Stale", sum(r[6] == "stale" for r in rows)),
        metric("Unknown", sum(r[6] == "unknown" for r in rows)),
        metric("Reconciliation issues", sum(r[8] != "reconciled" for r in rows)),
    ]


@widget(
    "adv_acct_table",
    "Approved Accounts",
    "table",
    40,
    10,
    sub="Accounts",
    desc="Balances with refresh state, reconciliation status and source link. Pick "
    "the account scope once in the context bar, not per widget.",
    columns=[
        col("id", "Account ID", pinned="left"),
        col("name", "Name"),
        col("institution", "Institution"),
        col("kind", "Type"),
        col("balance", "Balance", "money"),
        col("refresh", "Refresh"),
        col("last_refresh", "Last refresh"),
        col("recon", "Reconciliation"),
        col("reviewed", "Reviewed"),
        col("source", "Source"),
    ],
)
def acct_table(p: Params) -> list[dict[str, Any]]:
    return [
        {
            "id": a[0],
            "name": a[1],
            "institution": a[2],
            "kind": a[3],
            "balance": amt(a[5], p),
            "refresh": FRESH[a[6]],
            "last_refresh": a[7],
            "recon": a[8],
            "reviewed": "✅" if a[9] else "🔶 unreviewed",
            "source": f"src://{a[0].lower()}/statements",
        }
        for a in _accounts(p)
    ]


@widget(
    "adv_acct_recon",
    "Reconciliation Issues",
    "table",
    22,
    8,
    sub="Accounts",
    desc="Open reconciliation breaks with the evidence needed to close them.",
    columns=[
        col("account", "Account"),
        col("issue", "Issue"),
        col("delta", "Difference", "money"),
        col("evidence", "Evidence"),
        col("next", "Next action"),
    ],
)
def acct_recon(p: Params) -> list[dict[str, Any]]:
    return [
        {
            "account": "DEMO-CC-01",
            "issue": "Unmatched charge 2026-11-24",
            "delta": amt(-84.12, p),
            "evidence": "DOC-0103 p.2",
            "next": "Classify or dispute",
        },
        {
            "account": "DEMO-ESPP-01",
            "issue": "Cost basis missing (2 lots)",
            "delta": None,
            "evidence": "missing RSU confirmation",
            "next": "Upload document",
        },
        {
            "account": "DEMO-HSA-01",
            "issue": "No statement on file",
            "delta": None,
            "evidence": "-",
            "next": "Register source",
        },
    ]


@widget(
    "adv_acct_refresh_log",
    "Refresh Log",
    "table",
    18,
    8,
    sub="Accounts",
    desc="Recent source refresh attempts with queued/running/failed states.",
    columns=[
        col("time", "Time"),
        col("account", "Account"),
        col("state", "State"),
        col("detail", "Detail"),
    ],
)
def acct_refresh(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "time": "2026-11-30 06:10",
            "account": "DEMO-CHK-01",
            "state": "✅ completed",
            "detail": "42 transactions, 0 duplicates",
        },
        {
            "time": "2026-11-30 06:10",
            "account": "DEMO-SAV-01",
            "state": "✅ completed",
            "detail": "1 transaction",
        },
        {
            "time": "2026-11-29 22:15",
            "account": "DEMO-BRK-01",
            "state": "✅ completed",
            "detail": "positions + 6 activity rows",
        },
        {
            "time": "2026-11-27 21:02",
            "account": "DEMO-CC-01",
            "state": "❌ failed",
            "detail": "statement not yet available; retry is safe",
        },
        {
            "time": "2026-11-30 06:12",
            "account": "DEMO-401K-01",
            "state": "⏳ queued",
            "detail": "waiting for monthly window",
        },
    ]


@widget(
    "adv_acct_history",
    "Balance History by Account",
    "chart",
    40,
    9,
    sub="Accounts",
    desc="Month-end balances of the larger accounts.",
)
def acct_history(p: Params) -> dict[str, Any]:
    h = hidden(p)
    series = {
        "DEMO-401K-01": 560_000,
        "DEMO-BRK-01": 440_000,
        "DEMO-IRA-01": 145_000,
        "DEMO-ESPP-01": 70_000,
    }
    traces = []
    for name, start in series.items():
        ys = [
            None if h else round(start * (1 + 0.008 * i + 0.01 * ((i * 7) % 3 - 1)))
            for i in range(12)
        ]
        traces.append(
            {
                "type": "scatter",
                "mode": "lines",
                "x": data.MONTHS,
                "y": ys,
                "name": name,
                "stackgroup": "one",
            }
        )
    return figure(traces, "Month-end balance (USD, stacked)")


# --- Documents & Review --------------------------------------------------
@widget(
    "adv_doc_kpis",
    "Intake Status",
    "metric",
    28,
    5,
    sub="Documents & Review",
    desc="Document intake pipeline counts.",
)
def doc_kpis(_: Params) -> list[dict[str, Any]]:
    return [
        metric("Inbox", 3),
        metric("Needs review", 2),
        metric("Possible duplicates", 1),
        metric("Quarantined", 1),
        metric("Accepted (2026)", 41, "+6 this month"),
    ]


@widget(
    "adv_doc_queue",
    "Intake Queue",
    "table",
    40,
    9,
    sub="Documents & Review",
    desc="Every registered document with status. Originals are immutable; "
    "duplicates are flagged, never deleted automatically.",
    columns=[
        col("doc", "Doc ID", pinned="left"),
        col("title", "Title"),
        col("account", "Account"),
        col("period", "Period"),
        col("status", "Status"),
        col("received", "Received", "date"),
        col("note", "Note"),
    ],
)
def doc_queue(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "doc": d[0],
            "title": d[1],
            "account": d[2],
            "period": d[3],
            "status": d[4],
            "received": d[5],
            "note": d[6],
        }
        for d in data.DOCUMENTS
    ]


@widget(
    "adv_doc_missing",
    "Missing-Document Checklist",
    "table",
    20,
    8,
    sub="Documents & Review",
    desc="Resumable checklist of documents that block facts elsewhere in the app.",
    columns=[
        col("doc", "Document"),
        col("account", "Account"),
        col("blocks", "Blocks"),
        col("impact", "Impact"),
        col("priority", "Priority"),
    ],
)
def doc_missing(_: Params) -> list[dict[str, Any]]:
    return [
        {"doc": a, "account": b, "blocks": c, "impact": d, "priority": e}
        for a, b, c, d, e in data.MISSING_DOCS
    ]


@widget(
    "adv_doc_duplicates",
    "Duplicates & Corrections",
    "table",
    20,
    8,
    sub="Documents & Review",
    desc="Duplicate candidates and corrected forms with lineage. Nothing is merged "
    "or replaced without an explicit decision.",
    columns=[
        col("doc", "Doc"),
        col("relation", "Relation"),
        col("other", "Other doc"),
        col("evidence", "Evidence"),
        col("decision", "Decision"),
    ],
)
def doc_dups(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "doc": "DOC-0105",
            "relation": "exact duplicate",
            "other": "DOC-0103",
            "evidence": "same SHA-256",
            "decision": "pending: keep both, mark duplicate",
        },
        {
            "doc": "DOC-0106",
            "relation": "correction",
            "other": "DOC-0099",
            "evidence": "'CORRECTED' box checked",
            "decision": "accepted 2026-03-12",
        },
    ]


@widget(
    "adv_doc_review",
    "Field Review (side-by-side)",
    "table",
    24,
    10,
    sub="Documents & Review",
    desc="Extracted vs currently accepted value per field, with page anchor and "
    "confidence. Low-confidence fields are never accepted silently.",
    columns=[
        col("doc", "Doc"),
        col("field", "Field"),
        col("extracted", "Extracted"),
        col("accepted", "Accepted now"),
        col("anchor", "Evidence anchor"),
        col("confidence", "Confidence", "pct"),
        col("state", "State"),
    ],
)
def doc_review(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "doc": a,
            "field": b,
            "extracted": c,
            "accepted": d,
            "anchor": e,
            "confidence": f,
            "state": g,
        }
        for a, b, c, d, e, f, g in data.REVIEW_FIELDS
    ]


@widget(
    "adv_doc_evidence",
    "Evidence Viewer (placeholder)",
    "markdown",
    16,
    10,
    sub="Documents & Review",
    desc="Placeholder for the source page beside the proposed fact. The real "
    "viewer opens the authorized original at the cited page.",
)
def doc_evidence(_: Params) -> str:
    return (
        "#### 📄 DOC-0104 · ESPP purchase confirmation · page 1\n"
        "> _Synthetic rendering of the source page_\n\n"
        "| Line | Source text | Proposed field |\n|---|---|---|\n"
        "| L12 | Purchase date: 05/31/2023 | Purchase date ✅ |\n"
        "| L14 | Shares purchased: 160.0000 | Shares ✅ |\n"
        "| L15 | Purchase price: $52.36 | Purchase price 🆕 |\n"
        "| L17 | FMV at grant: $61.6? (smudged) | FMV at grant ⚠️ 62% |\n\n"
        "**Actions (preview only):** Accept selected · Edit value · Reject · "
        "Open original ↗  \nAcceptance writes an immutable receipt; retry is safe."
    )


@widget(
    "adv_doc_lineage",
    "Correction Lineage",
    "table",
    20,
    6,
    sub="Documents & Review",
    desc="Old/new values and who accepted them, for audit.",
    columns=[
        col("fact", "Fact"),
        col("old", "Old"),
        col("new", "New"),
        col("source", "Source"),
        col("when", "When"),
        col("receipt", "Receipt"),
    ],
)
def doc_lineage(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "fact": "2025 qualified dividends",
            "old": "1,912.40",
            "new": "1,874.05",
            "source": "DOC-0106",
            "when": "2026-03-12",
            "receipt": "RCPT-2026-0031",
        },
        {
            "fact": "2025 W-2 box 12 (D)",
            "old": "(none)",
            "new": "23,000.00",
            "source": "DOC-0102",
            "when": "2026-02-02",
            "receipt": "RCPT-2026-0007",
        },
    ]


# --- Portfolio -----------------------------------------------------------
@widget(
    "adv_pf_kpis",
    "Portfolio KPIs",
    "metric",
    28,
    5,
    sub="Portfolio",
    desc="Market value, day and unrealized P&L, HHI and largest position.",
)
def pf_kpis(p: Params) -> list[dict[str, Any]]:
    rows = _holdings(p)
    total = sum(r["value"] for r in rows)
    hhi = sum(r["weight"] ** 2 for r in rows)
    return [
        metric("Market value", money(total * scale(p), p), "+1.1% MTD"),
        metric("Day P&L", money(4_212, p), "+0.31%"),
        metric("Unrealized P&L", money(sum(r["pnl"] for r in rows), p)),
        metric("HHI (0-1)", round(hhi, 3), "moderate"),
        metric("Largest name", f"{rows[0]['symbol']} {rows[0]['weight']:.1%}"),
    ]


@widget(
    "adv_pf_holdings",
    "Holdings & P&L",
    "table",
    40,
    11,
    sub="Portfolio",
    desc="Reconciled holdings with P&L and weight. Pick a symbol in the Symbol "
    "parameter to drill into its tax lots.",
    columns=[
        col("symbol", "Symbol", pinned="left"),
        col("name", "Name"),
        col("sector", "Sector"),
        col("account", "Account"),
        col("qty", "Qty", "num"),
        col("price", "Price", "num"),
        col("value", "Value", "money"),
        col("pnl", "Unrealized P&L", "money"),
        col("pnl_pct", "P&L %", "pct"),
        col("weight", "Weight", "pct"),
    ],
)
def pf_holdings(p: Params) -> list[dict[str, Any]]:
    out = []
    for r in _holdings(p):
        row = dict(r)
        for k in ("value", "pnl", "cost"):
            row[k] = amt(r[k], p)
        row["pnl_pct"] = round(r["pnl_pct"], 4)
        row["weight"] = round(r["weight"], 4)
        row.pop("cost")
        out.append(row)
    return out


@widget(
    "adv_pf_sector",
    "Sector Exposure",
    "chart",
    14,
    10,
    sub="Portfolio",
    desc="Sector weights after ETF look-through vs the owner's soft limits.",
)
def pf_sector(_: Params) -> dict[str, Any]:
    sectors = [
        "Technology",
        "Financials",
        "Health Care",
        "Industrials",
        "Consumer",
        "Energy",
        "Fixed income",
        "Other",
    ]
    w = [41, 11, 9, 8, 10, 4, 12, 5]
    return figure(
        [
            {
                "type": "bar",
                "orientation": "h",
                "y": sectors,
                "x": w,
                "name": "Weight %",
            },
            {
                "type": "scatter",
                "mode": "markers",
                "y": sectors,
                "x": [35] * len(sectors),
                "name": "Soft limit %",
                "marker": {"symbol": "line-ns-open", "size": 14},
            },
        ],
        "Sector exposure (% of book, look-through)",
        yaxis={"autorange": "reversed"},
    )


@widget(
    "adv_pf_concentration",
    "Concentration (HHI)",
    "chart",
    13,
    10,
    sub="Portfolio",
    desc="Top-10 position weights and the Herfindahl-Hirschman index.",
)
def pf_concentration(p: Params) -> dict[str, Any]:
    rows = _holdings(p)[:10]
    hhi = sum(r["weight"] ** 2 for r in _holdings(p))
    return figure(
        [
            {
                "type": "bar",
                "x": [r["symbol"] for r in rows],
                "y": [round(100 * r["weight"], 1) for r in rows],
                "name": "Weight %",
            }
        ],
        f"Top-10 weights · HHI {hhi:.3f}",
        yaxis={"ticksuffix": "%"},
    )


@widget(
    "adv_pf_performance",
    "Performance vs Benchmark",
    "chart",
    20,
    10,
    sub="Portfolio",
    desc="Cumulative time-weighted return vs a 70/30 blended benchmark.",
)
def pf_performance(_: Params) -> dict[str, Any]:
    port = [0, 1.2, 0.6, 2.4, 3.9, 4.6, 5.8, 7.1, 6.2, 8.0, 7.5, 8.6]
    bench = [0, 0.9, 0.8, 2.0, 3.1, 3.9, 4.7, 5.6, 5.2, 6.4, 6.3, 7.0]
    return figure(
        [
            {
                "type": "scatter",
                "mode": "lines",
                "x": data.MONTHS,
                "y": port,
                "name": "Portfolio",
            },
            {
                "type": "scatter",
                "mode": "lines",
                "x": data.MONTHS,
                "y": bench,
                "name": "Benchmark 70/30",
                "line": {"dash": "dot"},
            },
        ],
        "Cumulative return (%)",
        yaxis={"ticksuffix": "%"},
    )


@widget(
    "adv_pf_brinson",
    "Brinson Attribution",
    "chart",
    20,
    10,
    sub="Portfolio",
    desc="Brinson-Fachler allocation, selection and interaction effects by sector "
    "(percentage points, 12 months).",
)
def pf_brinson(_: Params) -> dict[str, Any]:
    sectors = ["Technology", "Financials", "Health Care", "Energy", "Fixed income"]
    return figure(
        [
            {
                "type": "bar",
                "x": sectors,
                "y": [0.62, 0.08, -0.05, -0.12, 0.10],
                "name": "Allocation",
            },
            {
                "type": "bar",
                "x": sectors,
                "y": [0.48, 0.14, 0.03, -0.09, 0.02],
                "name": "Selection",
            },
            {
                "type": "bar",
                "x": sectors,
                "y": [0.11, 0.01, 0.00, -0.02, 0.00],
                "name": "Interaction",
            },
        ],
        "Active return attribution (pp) · total +1.60 pp",
        barmode="relative",
    )


@widget(
    "adv_pf_whatif",
    "What-if / Rebalance Scenario",
    "table",
    20,
    9,
    sub="Portfolio",
    desc="Trades needed to reach the target mix under the selected scenario, with "
    "estimated tax impact. Preview only; nothing is executed.",
    columns=[
        col("symbol", "Symbol"),
        col("action", "Action"),
        col("shares", "Shares", "num"),
        col("amount", "Amount", "money"),
        col("tax", "Est. tax impact", "money"),
        col("note", "Note"),
    ],
)
def pf_whatif(p: Params) -> list[dict[str, Any]]:
    if p["scenario"] == "baseline":
        return [
            {
                "symbol": "-",
                "action": "none",
                "shares": 0,
                "amount": amt(0, p),
                "tax": amt(0, p),
                "note": "Baseline: pick a what-if scenario to preview",
            }
        ]
    return [
        {
            "symbol": "EXMP",
            "action": "SELL",
            "shares": 320,
            "amount": amt(48_440, p),
            "tax": None,
            "note": "tax unknown: 2 lots missing basis",
        },
        {
            "symbol": "NVDA",
            "action": "SELL",
            "shares": 60,
            "amount": amt(10_926, p),
            "tax": amt(1_998, p),
            "note": "long-term lots first",
        },
        {
            "symbol": "BND",
            "action": "BUY",
            "shares": 520,
            "amount": amt(38_012, p),
            "tax": amt(0, p),
            "note": "to 30% fixed income",
        },
        {
            "symbol": "VXUS",
            "action": "BUY",
            "shares": 320,
            "amount": amt(21_184, p),
            "tax": amt(0, p),
            "note": "",
        },
    ]


@widget(
    "adv_pf_taxlots",
    "Tax Lots (drill-through)",
    "table",
    20,
    9,
    sub="Portfolio",
    params=CTX_SYM,
    desc="Lot-level basis for the selected symbol. Missing basis blocks exact tax "
    "conclusions and links to the missing document.",
    columns=[
        col("lot", "Lot"),
        col("acquired", "Acquired", "date"),
        col("qty", "Qty", "num"),
        col("basis", "Basis/share", "money"),
        col("source", "Source"),
        col("state", "Basis state"),
        col("term", "Term"),
    ],
)
def pf_taxlots(p: Params) -> list[dict[str, Any]]:
    lots = data.TAX_LOTS.get(p.get("symbol", ""), [])
    return [
        {
            "lot": lot[0],
            "acquired": lot[1],
            "qty": lot[2],
            "basis": amt(lot[3], p),
            "source": lot[4],
            "state": lot[5],
            "term": "long" if lot[1] < "2025-11-30" else "short",
        }
        for lot in lots
    ]


# --- Tax & Retirement ----------------------------------------------------
@widget(
    "adv_tax_kpis",
    "Tax Year Status",
    "metric",
    28,
    5,
    sub="Tax & Retirement",
    desc="Supported year/jurisdiction, estimate completeness and reserve.",
)
def tax_kpis(p: Params) -> list[dict[str, Any]]:
    return [
        metric("Supported", "2025 filed · 2026 est. · US federal"),
        metric("2026 est. tax (range)", f"{money(61_800, p)}–{money(68_400, p)}"),
        metric("Paid YTD", money(57_300, p)),
        metric("Suggested reserve", money(7_900, p), "incomplete"),
        metric("Missing inputs", 3),
    ]


@widget(
    "adv_tax_compare",
    "Filed vs Estimate vs Scenario",
    "table",
    40,
    10,
    sub="Tax & Retirement",
    desc="Three clearly separated columns: filed facts (2025 return), current-year "
    "estimate (2026, reviewed inputs) and the hypothetical scenario.",
    columns=[
        col("line", "Line", pinned="left"),
        col("filed", "2025 filed (fact)", "money"),
        col("estimate", "2026 estimate", "money"),
        col("scenario", "Scenario (hypothetical)", "money"),
        col("basis", "Basis / evidence"),
    ],
)
def tax_compare(p: Params) -> list[dict[str, Any]]:
    hypo = p["scenario"] != "baseline"
    rows = [
        ("Wages", 286_400, 298_000, 298_000, "W-2 DOC-0102 / paystub YTD"),
        ("Qualified dividends", 1_874, 2_050, 2_050, "1099-DIV DOC-0106"),
        (
            "Net capital gains",
            12_310,
            4_800,
            41_900 if hypo else 4_800,
            "1099-B DOC-0101 / scenario lots",
        ),
        ("ESPP ordinary income", 3_120, None, None, "missing: vest confirmation"),
        ("401(k) deferral", 23_000, 23_500, 23_500, "W-2 box 12"),
        ("Total federal tax", 63_950, 65_100, 72_400 if hypo else 65_100, "computed"),
    ]
    return [
        {
            "line": a,
            "filed": amt(b, p),
            "estimate": amt(c, p),
            "scenario": amt(d, p) if hypo else None,
            "basis": e,
        }
        for a, b, c, d, e in rows
    ]


@widget(
    "adv_tax_missing",
    "Missing Tax Inputs",
    "table",
    20,
    8,
    sub="Tax & Retirement",
    desc="Inputs that keep the estimate from being complete.",
    columns=[col("input", "Input"), col("effect", "Effect"), col("fix", "How to fix")],
)
def tax_missing(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "input": "HSA contributions 2026",
            "effect": "deduction unknown",
            "fix": "Upload HSA statement",
        },
        {
            "input": "EXMP lot basis (2 lots)",
            "effect": "gain on sale unknown",
            "fix": "Upload RSU vest confirmation",
        },
        {
            "input": "Q4 estimated payment",
            "effect": "assumed $6,500",
            "fix": "Confirm amount",
        },
    ]


@widget(
    "adv_tax_brackets",
    "Marginal Bracket Position",
    "chart",
    20,
    8,
    sub="Tax & Retirement",
    desc="Where 2026 estimated taxable income sits in the (illustrative) brackets.",
)
def tax_brackets(_: Params) -> dict[str, Any]:
    br = ["10%", "12%", "22%", "24%", "32%", "35%"]
    filled = [100, 100, 100, 100, 38, 0]
    return figure(
        [{"type": "bar", "x": br, "y": filled, "name": "% of bracket used"}],
        "Bracket fill (illustrative, 2026 estimate)",
        yaxis={"ticksuffix": "%"},
    )


@widget(
    "adv_tax_payments",
    "Estimated Payments",
    "table",
    20,
    7,
    sub="Tax & Retirement",
    desc="Withholding and estimated payments for the current year.",
    columns=[
        col("period", "Period"),
        col("type", "Type"),
        col("amount", "Amount", "money"),
        col("state", "State"),
    ],
)
def tax_payments(p: Params) -> list[dict[str, Any]]:
    return [
        {
            "period": "2026 YTD",
            "type": "W-2 withholding",
            "amount": amt(44_300, p),
            "state": "fact (paystub 2026-11-15)",
        },
        {
            "period": "Q1-Q3",
            "type": "Estimated",
            "amount": amt(13_000, p),
            "state": "paid",
        },
        {
            "period": "Q4",
            "type": "Estimated",
            "amount": amt(6_500, p),
            "state": "estimate (due 2027-01-15)",
        },
    ]


@widget(
    "adv_tax_contrib",
    "Retirement Contributions",
    "table",
    20,
    7,
    sub="Tax & Retirement",
    desc="Contribution room used vs limit per account type (illustrative limits).",
    columns=[
        col("account", "Account"),
        col("used", "Used", "money"),
        col("limit", "Limit", "money"),
        col("room", "Room left", "money"),
    ],
)
def tax_contrib(p: Params) -> list[dict[str, Any]]:
    rows = [
        ("401(k) deferral", 21_150, 23_500),
        ("Roth IRA", 7_000, 7_000),
        ("HSA (family)", None, 8_550),
    ]
    return [
        {
            "account": a,
            "used": amt(u, p),
            "limit": amt(lim, p),
            "room": amt(None if u is None else lim - u, p),
        }
        for a, u, lim in rows
    ]


# --- Plans & Goals -------------------------------------------------------
@widget(
    "adv_plan_goals",
    "Goals",
    "table",
    24,
    8,
    sub="Plans & Goals",
    desc="Explicit goals with funding progress and on-track status.",
    columns=[
        col("goal", "Goal"),
        col("target", "Target", "money"),
        col("date", "Target date"),
        col("funded", "Funded", "pct"),
        col("status", "Status"),
    ],
)
def plan_goals(p: Params) -> list[dict[str, Any]]:
    return [
        {
            "goal": "Emergency fund (6 months)",
            "target": amt(45_000, p),
            "date": "now",
            "funded": 0.93,
            "status": "🟢 on track",
        },
        {
            "goal": "College fund (child 1)",
            "target": amt(180_000, p),
            "date": "2034-09",
            "funded": 0.41,
            "status": "🟠 behind",
        },
        {
            "goal": "Home renovation",
            "target": amt(60_000, p),
            "date": "2027-06",
            "funded": 0.55,
            "status": "🟢 on track",
        },
        {
            "goal": "Retirement",
            "target": amt(3_200_000, p),
            "date": "2045-01",
            "funded": 0.33,
            "status": "🟢 on track (P50)",
        },
    ]


@widget(
    "adv_plan_goal_chart",
    "Goal Progress",
    "chart",
    16,
    8,
    sub="Plans & Goals",
    desc="Funded % per goal.",
)
def plan_goal_chart(_: Params) -> dict[str, Any]:
    return figure(
        [
            {
                "type": "bar",
                "orientation": "h",
                "y": ["Emergency", "College", "Renovation", "Retirement"],
                "x": [93, 41, 55, 33],
                "name": "Funded %",
            }
        ],
        "Goal funding (%)",
        xaxis={"range": [0, 100], "ticksuffix": "%"},
    )


@widget(
    "adv_plan_retirement",
    "Retirement Projection",
    "chart",
    24,
    10,
    sub="Plans & Goals",
    desc="Monte Carlo style P10/P50/P90 bands of investable assets (synthetic).",
)
def plan_retirement(p: Params) -> dict[str, Any]:
    years = list(range(2026, 2056, 2))
    retire = 2042 if p["scenario"] == "retire-at-58" else 2045
    p50 = [
        (
            1.38 * (1.055 ** (y - 2026))
            if y < retire
            else 1.38 * (1.055 ** (retire - 2026)) * (0.97 ** (y - retire))
        )
        for y in years
    ]
    return figure(
        [
            {
                "type": "scatter",
                "x": years,
                "y": [v * 0.62 for v in p50],
                "name": "P10",
                "line": {"width": 0},
            },
            {
                "type": "scatter",
                "x": years,
                "y": [v * 1.45 for v in p50],
                "name": "P90",
                "fill": "tonexty",
                "line": {"width": 0},
            },
            {"type": "scatter", "x": years, "y": p50, "name": "P50"},
        ],
        f"Investable assets ($M) · retirement {retire}",
        yaxis={"tickprefix": "$", "ticksuffix": "M"},
    )


@widget(
    "adv_plan_drift",
    "Target Allocation & Drift",
    "chart",
    16,
    10,
    sub="Plans & Goals",
    desc="Current vs target mix; drift beyond ±5 pp is flagged.",
)
def plan_drift(_: Params) -> dict[str, Any]:
    cls = ["US equity", "Intl equity", "Bonds", "Employer stock", "Cash"]
    return figure(
        [
            {"type": "bar", "x": cls, "y": [52, 17, 14, 8.7, 8.3], "name": "Current %"},
            {"type": "bar", "x": cls, "y": [45, 20, 25, 5, 5], "name": "Target %"},
        ],
        "Allocation drift (bonds -11 pp ⚠️)",
        barmode="group",
    )


@widget(
    "adv_plan_espp",
    "ESPP & Equity Comp",
    "table",
    24,
    8,
    sub="Plans & Goals",
    desc="ESPP offering periods and RSU vests for the (fictional) employer stock.",
    columns=[
        col("event", "Event"),
        col("date", "Date", "date"),
        col("shares", "Shares", "num"),
        col("price", "Price", "num"),
        col("discount", "Discount"),
        col("plan", "Plan note"),
    ],
)
def plan_espp(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "event": "ESPP purchase",
            "date": "2026-05-29",
            "shares": 150,
            "price": 104.55,
            "discount": "15%",
            "plan": "qualifying disposition after 2027-11-30",
        },
        {
            "event": "ESPP purchase (next)",
            "date": "2026-12-31",
            "shares": None,
            "price": None,
            "discount": "15%",
            "plan": "contribution 10% of pay",
        },
        {
            "event": "RSU vest",
            "date": "2027-02-15",
            "shares": 80,
            "price": None,
            "discount": "-",
            "plan": "sell-to-cover 37%",
        },
        {
            "event": "RSU vest",
            "date": "2027-08-15",
            "shares": 80,
            "price": None,
            "discount": "-",
            "plan": "consider diversification",
        },
    ]


@widget(
    "adv_plan_vesting",
    "Vesting Schedule",
    "chart",
    16,
    8,
    sub="Plans & Goals",
    desc="Upcoming employer-stock share events per quarter.",
)
def plan_vesting(_: Params) -> dict[str, Any]:
    q = ["2026Q4", "2027Q1", "2027Q2", "2027Q3", "2027Q4", "2028Q1"]
    return figure(
        [
            {"type": "bar", "x": q, "y": [0, 80, 140, 80, 0, 80], "name": "RSU shares"},
            {
                "type": "bar",
                "x": q,
                "y": [150, 0, 150, 0, 150, 0],
                "name": "ESPP shares (est.)",
            },
        ],
        "Employer stock inflow (shares)",
        barmode="stack",
    )


# --- Reports -------------------------------------------------------------
@widget(
    "adv_rep_list",
    "Reports",
    "table",
    24,
    9,
    sub="Reports",
    desc="Dated reports with their input manifests and approval state.",
    columns=[
        col("id", "Report ID", pinned="left"),
        col("title", "Title"),
        col("as_of", "As of", "date"),
        col("inputs", "Inputs"),
        col("state", "State"),
        col("created", "Created"),
    ],
)
def rep_list(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "id": "RPT-2026-11-NW",
            "title": "Monthly net worth (Nov 2026)",
            "as_of": "2026-11-30",
            "inputs": "9 accounts, 2 excluded",
            "state": "draft",
            "created": "2026-11-30 07:00",
        },
        {
            "id": "RPT-2026-10-NW",
            "title": "Monthly net worth (Oct 2026)",
            "as_of": "2026-10-31",
            "inputs": "9 accounts",
            "state": "approved",
            "created": "2026-11-01 07:00",
        },
        {
            "id": "RPT-2026-CPA",
            "title": "CPA package 2025 (corrected)",
            "as_of": "2026-03-15",
            "inputs": "14 documents",
            "state": "exported",
            "created": "2026-03-15 10:12",
        },
        {
            "id": "RPT-2026-Q3-PF",
            "title": "Quarterly portfolio review Q3",
            "as_of": "2026-09-30",
            "inputs": "holdings snapshot S-0930",
            "state": "approved",
            "created": "2026-10-02 08:30",
        },
    ]


@widget(
    "adv_rep_manifest",
    "Input Manifest",
    "table",
    16,
    9,
    sub="Reports",
    desc="Exactly which facts, snapshots and documents a report was built from.",
    columns=[
        col("input", "Input"),
        col("version", "Version"),
        col("as_of", "As of"),
        col("reviewed", "Reviewed"),
    ],
)
def rep_manifest(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "input": "Balances snapshot",
            "version": "BAL-2026-11-30-r2",
            "as_of": "2026-11-30",
            "reviewed": "✅",
        },
        {
            "input": "Holdings snapshot",
            "version": "HLD-2026-11-29-r1",
            "as_of": "2026-11-29",
            "reviewed": "✅",
        },
        {
            "input": "Card statement",
            "version": "DOC-0103",
            "as_of": "2026-11-26",
            "reviewed": "🔶 pending",
        },
        {"input": "Excluded: HSA", "version": "-", "as_of": "-", "reviewed": "n/a"},
    ]


@widget(
    "adv_rep_preview",
    "Export Preview & Approval",
    "markdown",
    24,
    10,
    sub="Reports",
    desc="Preview of exactly what an export would contain and for whom. Approval "
    "is a deliberate step; the demo never exports.",
)
def rep_preview(p: Params) -> str:
    return (
        "#### Export preview · RPT-2026-11-NW (draft)\n"
        f"**Recipient purpose:** personal records · **Format:** PDF · "
        f"**As of:** {p['as_of']}\n\n"
        "| Section | Included | Contains private values |\n|---|---|---|\n"
        "| Net worth summary | ✅ | yes |\n| Account balances | ✅ | yes |\n"
        "| Transactions | ❌ | - |\n| Source documents | ❌ | - |\n\n"
        "⚠️ 1 input unreviewed (DOC-0103). Approval is blocked until it is reviewed.\n\n"
        "`[ Approve export ]` (disabled in demo) · `[ Edit sections ]` · "
        "Receipt is written on approval; links expire with the session."
    )


@widget(
    "adv_rep_approvals",
    "Approval Queue",
    "table",
    16,
    10,
    sub="Reports",
    desc="Exports and actions waiting for an explicit owner decision.",
    columns=[
        col("item", "Item"),
        col("requested", "Requested"),
        col("blocker", "Blocker"),
        col("state", "State"),
    ],
)
def rep_approvals(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "item": "Export RPT-2026-11-NW",
            "requested": "2026-11-30",
            "blocker": "DOC-0103 unreviewed",
            "state": "⛔ blocked",
        },
        {
            "item": "Accept DOC-0104 fields",
            "requested": "2026-11-28",
            "blocker": "-",
            "state": "⏳ waiting",
        },
    ]


# --- Settings & Health ---------------------------------------------------
@widget(
    "adv_set_sources",
    "Source Configuration",
    "table",
    24,
    9,
    sub="Settings & Health",
    desc="Registered sources, their method and schedule.",
    columns=[
        col("source", "Source"),
        col("method", "Method"),
        col("accounts", "Accounts"),
        col("schedule", "Schedule"),
        col("state", "State"),
    ],
)
def set_sources(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "source": "Example Bank",
            "method": "statement upload",
            "accounts": "2",
            "schedule": "monthly",
            "state": "🟢 ok",
        },
        {
            "source": "Placeholder Securities",
            "method": "CSV export",
            "accounts": "2",
            "schedule": "weekly",
            "state": "🟢 ok",
        },
        {
            "source": "Sample Card Co",
            "method": "statement upload",
            "accounts": "1",
            "schedule": "monthly",
            "state": "🟠 late",
        },
        {
            "source": "HSA Example",
            "method": "not registered",
            "accounts": "1",
            "schedule": "-",
            "state": "⚪ unknown",
        },
    ]


@widget(
    "adv_set_access",
    "Access",
    "table",
    16,
    9,
    sub="Settings & Health",
    desc="Who and which devices can see which scope.",
    columns=[
        col("principal", "Principal"),
        col("scope", "Scope"),
        col("device", "Device"),
        col("session", "Session"),
    ],
)
def set_access(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "principal": "owner",
            "scope": "all",
            "device": "LAN laptop",
            "session": "active",
        },
        {
            "principal": "owner",
            "scope": "read-only summaries",
            "device": "LAN phone",
            "session": "expired",
        },
        {
            "principal": "partner (demo)",
            "scope": "household, no documents",
            "device": "LAN tablet",
            "session": "none",
        },
    ]


@widget(
    "adv_set_models",
    "Model Routing",
    "table",
    20,
    8,
    sub="Settings & Health",
    desc="Which model route each assistant task may use. Private tasks fail closed "
    "if the local route is down.",
    columns=[
        col("task", "Task"),
        col("route", "Route"),
        col("private", "Private data"),
        col("fallback", "Fallback"),
        col("state", "State"),
    ],
)
def set_models(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "task": "Advisor chat",
            "route": "local model",
            "private": "IDs only",
            "fallback": "none (fail closed)",
            "state": "🟢",
        },
        {
            "task": "Document extraction",
            "route": "local OCR",
            "private": "yes",
            "fallback": "none",
            "state": "🟢",
        },
        {
            "task": "Market research",
            "route": "hosted allowed",
            "private": "no",
            "fallback": "local",
            "state": "🟢",
        },
    ]


@widget(
    "adv_set_backup",
    "Recovery & Backup",
    "table",
    20,
    8,
    sub="Settings & Health",
    desc="Backup targets, last success and the last restore drill.",
    columns=[
        col("target", "Target"),
        col("last", "Last backup"),
        col("restore", "Last restore drill"),
        col("state", "State"),
    ],
)
def set_backup(_: Params) -> list[dict[str, Any]]:
    return [
        {
            "target": "Private store",
            "last": "2026-11-30 03:17",
            "restore": "2026-11-02",
            "state": "🟢 ok",
        },
        {
            "target": "Document vault",
            "last": "2026-11-30 03:20",
            "restore": "never",
            "state": "🟠 drill overdue",
        },
        {
            "target": "Workspace state",
            "last": "2026-11-30 03:17",
            "restore": "2026-11-02",
            "state": "🟢 ok",
        },
    ]


@widget(
    "adv_set_cache",
    "Data-Cache Health",
    "metric",
    40,
    5,
    sub="Settings & Health",
    desc="Market-data cache freshness and coverage for held symbols.",
)
def set_cache(_: Params) -> list[dict[str, Any]]:
    return [
        metric("Held symbols priced", "11 / 11"),
        metric("Quotes age", "6 min"),
        metric("EOD coverage", "100%"),
        metric("Fundamentals age", "2 days"),
        metric("Failed refreshes (24h)", 0),
    ]
