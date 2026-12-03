"""Synthetic fixtures for the advisor UX demo.

Every household, account, holding, document, transaction and tax year here is
made up. Numbers are static and only need to look plausible. Nothing reads a
database, a provider or a file outside this package.
"""

from __future__ import annotations

DEMO_BANNER = "SYNTHETIC DEMO DATA - fictional household, made-up numbers"

HOUSEHOLDS = {
    "demo-family": "Demo Family",
    "demo-single": "Demo Single (sparse coverage)",
}
DEFAULT_HOUSEHOLD = "demo-family"
DEFAULT_AS_OF = "2026-11-30"
SCENARIOS = {
    "baseline": "Baseline (reviewed facts only)",
    "rebalance-60-40": "What-if: rebalance to 60/40",
    "sell-exmp-lots": "What-if: sell oldest EXMP lots",
    "retire-at-58": "What-if: retire at 58",
}
ACCOUNT_SCOPES = {
    "all": "All approved accounts",
    "taxable": "Taxable only",
    "retirement": "Retirement only",
    "cash": "Cash and cards",
}

# id, name, institution, kind, scope, balance, refresh_state, last_refresh,
# reconciliation, reviewed
ACCOUNTS = [
    (
        "DEMO-CHK-01",
        "Everyday Checking",
        "Example Bank",
        "Checking",
        "cash",
        18_420.55,
        "fresh",
        "2026-11-30 06:10",
        "reconciled",
        True,
    ),
    (
        "DEMO-SAV-01",
        "Emergency Savings",
        "Example Bank",
        "Savings",
        "cash",
        42_000.00,
        "fresh",
        "2026-11-30 06:10",
        "reconciled",
        True,
    ),
    (
        "DEMO-CC-01",
        "Rewards Card",
        "Sample Card Co",
        "Credit card",
        "cash",
        -2_315.80,
        "stale",
        "2026-11-26 21:02",
        "1 unmatched charge",
        True,
    ),
    (
        "DEMO-BRK-01",
        "Joint Taxable Brokerage",
        "Placeholder Securities",
        "Brokerage",
        "taxable",
        486_210.40,
        "fresh",
        "2026-11-29 22:15",
        "reconciled",
        True,
    ),
    (
        "DEMO-ESPP-01",
        "ESPP Account",
        "Equity Plan Admin (fictional)",
        "Equity comp",
        "taxable",
        96_880.00,
        "fresh",
        "2026-11-29 22:15",
        "basis missing (2 lots)",
        False,
    ),
    (
        "DEMO-401K-01",
        "Employer 401(k)",
        "Retirement Plan Co",
        "401(k)",
        "retirement",
        612_340.12,
        "fresh",
        "2026-11-28 19:40",
        "reconciled",
        True,
    ),
    (
        "DEMO-IRA-01",
        "Roth IRA",
        "Placeholder Securities",
        "Roth IRA",
        "retirement",
        158_905.77,
        "fresh",
        "2026-11-29 22:15",
        "reconciled",
        True,
    ),
    (
        "DEMO-HSA-01",
        "Health Savings",
        "HSA Example",
        "HSA",
        "retirement",
        23_410.00,
        "unknown",
        "never",
        "no statement yet",
        False,
    ),
    (
        "DEMO-MORT-01",
        "Home Mortgage",
        "Example Mortgage",
        "Mortgage",
        "cash",
        -318_700.00,
        "fresh",
        "2026-11-15 08:00",
        "reconciled",
        True,
    ),
]

# symbol, name, sector, qty, avg_cost, price, account
HOLDINGS = [
    (
        "VTI",
        "Total US Market ETF",
        "Broad equity ETF",
        820,
        182.40,
        301.55,
        "DEMO-BRK-01",
    ),
    ("VXUS", "Total Intl ETF", "Broad equity ETF", 1_150, 54.10, 66.20, "DEMO-BRK-01"),
    ("BND", "Total Bond ETF", "Fixed income", 1_400, 79.80, 73.10, "DEMO-BRK-01"),
    (
        "EXMP",
        "Example Corp (employer, fictional)",
        "Technology",
        640,
        98.00,
        151.375,
        "DEMO-ESPP-01",
    ),
    ("NVDA", "NVIDIA Corp", "Technology", 210, 41.20, 182.10, "DEMO-BRK-01"),
    ("MSFT", "Microsoft Corp", "Technology", 95, 255.00, 478.30, "DEMO-BRK-01"),
    ("JNJ", "Johnson & Johnson", "Health Care", 120, 152.00, 171.40, "DEMO-BRK-01"),
    ("XOM", "Exxon Mobil", "Energy", 150, 88.00, 112.60, "DEMO-BRK-01"),
    ("JPM", "JPMorgan Chase", "Financials", 80, 140.00, 268.90, "DEMO-BRK-01"),
    ("SCHD", "US Dividend ETF", "Broad equity ETF", 600, 24.10, 27.95, "DEMO-IRA-01"),
    (
        "TDF2050",
        "Target Date 2050 Fund (fictional)",
        "Target date",
        4_000,
        48.00,
        62.48,
        "DEMO-401K-01",
    ),
]

TAX_LOTS = {
    "EXMP": [
        ("L-EXMP-001", "2022-05-31", 160, 61.20, "ESPP purchase", "basis reviewed"),
        ("L-EXMP-002", "2022-11-30", 160, 74.80, "ESPP purchase", "basis reviewed"),
        ("L-EXMP-003", "2023-05-31", 160, None, "ESPP purchase", "basis missing"),
        ("L-EXMP-004", "2024-11-29", 160, None, "RSU vest", "basis missing"),
    ],
    "NVDA": [
        ("L-NVDA-001", "2019-03-14", 120, 18.40, "Buy", "basis reviewed"),
        ("L-NVDA-002", "2023-01-09", 90, 71.60, "Buy", "basis reviewed"),
    ],
    "VTI": [
        ("L-VTI-001", "2018-06-01", 400, 140.10, "Buy", "basis reviewed"),
        ("L-VTI-002", "2021-02-12", 420, 222.70, "Buy", "basis reviewed"),
    ],
}

MONTHS = [
    "2025-12",
    "2026-01",
    "2026-02",
    "2026-03",
    "2026-04",
    "2026-05",
    "2026-06",
    "2026-07",
    "2026-08",
    "2026-09",
    "2026-10",
    "2026-11",
]
NET_WORTH = [
    1_031_000,
    1_046_500,
    1_039_200,
    1_058_900,
    1_072_300,
    1_081_000,
    1_090_400,
    1_104_800,
    1_097_600,
    1_113_900,
    1_108_200,
    1_117_151,
]
INFLOW = [
    21_400,
    21_400,
    22_100,
    21_400,
    27_900,
    21_400,
    21_400,
    21_900,
    21_400,
    21_400,
    21_400,
    23_800,
]
OUTFLOW = [
    -15_900,
    -14_200,
    -13_800,
    -16_400,
    -18_900,
    -14_700,
    -15_300,
    -19_800,
    -14_100,
    -15_000,
    -14_600,
    -17_200,
]

OBLIGATIONS = [
    (
        "2026-12-01",
        "Mortgage payment",
        "DEMO-MORT-01",
        2_460.00,
        "scheduled",
        "autopay",
    ),
    ("2026-12-05", "Card statement due", "DEMO-CC-01", 2_315.80, "due", "needs review"),
    (
        "2026-12-15",
        "Property tax (2nd half)",
        "DEMO-CHK-01",
        4_120.00,
        "due",
        "from bill",
    ),
    (
        "2027-01-15",
        "Q4 federal estimated tax",
        "DEMO-CHK-01",
        6_500.00,
        "estimate",
        "scenario: baseline",
    ),
    (
        "2027-01-31",
        "HSA employer top-up",
        "DEMO-HSA-01",
        None,
        "unknown",
        "amount not provided",
    ),
]

DOCUMENTS = [
    (
        "DOC-0101",
        "2025 Form 1099-B (brokerage)",
        "DEMO-BRK-01",
        "2025",
        "accepted",
        "2026-02-18",
        "OCR ok",
    ),
    (
        "DOC-0102",
        "2025 Form W-2 (employer)",
        "-",
        "2025",
        "accepted",
        "2026-01-30",
        "OCR ok",
    ),
    (
        "DOC-0103",
        "Nov 2026 card statement",
        "DEMO-CC-01",
        "2026-11",
        "needs review",
        "2026-11-27",
        "1 field low confidence",
    ),
    (
        "DOC-0104",
        "ESPP purchase confirmation (May 2023)",
        "DEMO-ESPP-01",
        "2023",
        "needs review",
        "2026-11-28",
        "basis field extracted",
    ),
    (
        "DOC-0105",
        "Nov 2026 card statement (copy)",
        "DEMO-CC-01",
        "2026-11",
        "duplicate?",
        "2026-11-28",
        "same bytes as DOC-0103",
    ),
    (
        "DOC-0106",
        "Corrected 2025 Form 1099-DIV",
        "DEMO-BRK-01",
        "2025",
        "correction",
        "2026-03-10",
        "supersedes DOC-0099",
    ),
    (
        "DOC-0107",
        "scan_0007.zip",
        "-",
        "?",
        "quarantined",
        "2026-11-29",
        "archive held: 41 files, 2 executables",
    ),
]

MISSING_DOCS = [
    (
        "2026 HSA contribution statement",
        "DEMO-HSA-01",
        "Tax & Retirement",
        "blocks HSA facts",
        "high",
    ),
    (
        "RSU vest confirmation (Nov 2024)",
        "DEMO-ESPP-01",
        "Portfolio / tax lots",
        "blocks EXMP lot basis",
        "high",
    ),
    (
        "Oct 2026 mortgage statement",
        "DEMO-MORT-01",
        "Accounts",
        "balance from Nov only",
        "medium",
    ),
    (
        "2026 property tax bill (1st half receipt)",
        "-",
        "Tax & Retirement",
        "deduction estimate uses bill",
        "low",
    ),
]

REVIEW_FIELDS = [
    ("DOC-0104", "Purchase date", "2023-05-31", "2023-05-31", "p.1 L12", 0.99, "match"),
    ("DOC-0104", "Shares purchased", "160", "160", "p.1 L14", 0.98, "match"),
    ("DOC-0104", "Purchase price", "52.36", "(none)", "p.1 L15", 0.91, "new value"),
    ("DOC-0104", "FMV at grant", "61.60", "(none)", "p.1 L17", 0.62, "low confidence"),
    ("DOC-0104", "Plan discount", "15%", "15%", "p.2 L3", 0.97, "match"),
    (
        "DOC-0106",
        "Qualified dividends",
        "1874.05",
        "1912.40",
        "p.1 L7",
        0.95,
        "correction",
    ),
]

# Advanced / research fixtures ------------------------------------------------
NEWS_ALERTS = [
    (
        "2026-11-30 07:42",
        "EXMP",
        "8-K: Example Corp announces CFO transition",
        "Material event (Item 5.02). EXMP is 8.7% of the household book.",
        "material",
    ),
    (
        "2026-11-29 16:05",
        "Book",
        "Concentration: Technology at 41% (> 35% guardrail)",
        "Sector weight crossed the owner's soft limit after the November move.",
        "risk",
    ),
    (
        "2026-11-28 12:30",
        "NVDA",
        "Insider sale filed (Form 4)",
        "Director sold 12,000 shares under a 10b5-1 plan.",
        "info",
    ),
    (
        "2026-11-27 09:15",
        "JNJ",
        "Dividend declared",
        "Quarterly dividend unchanged; ex-date 2026-12-09.",
        "info",
    ),
    (
        "2026-11-26 18:20",
        "XOM",
        "Analyst downgrade (synthetic)",
        "Demo headline: target cut on lower refining margins.",
        "info",
    ),
]

PEERS = [
    ("NVDA", 48.2, 32.1, 21.5, 62.0, 75.0),
    ("AMD", 41.0, 28.4, 9.8, 48.0, 51.0),
    ("AVGO", 36.5, 26.0, 18.2, 64.0, 55.0),
    ("INTC", None, 22.0, 2.1, 38.0, -4.0),
    ("QCOM", 17.8, 15.2, 6.4, 55.0, 26.0),
]

SIGNALS = [
    ("NVDA", "Semis", "LONG", 5, 1, "EMA 20>50, MACD up, RSI 61, OBV rising, ADX 27"),
    ("JPM", "Banks", "LONG", 4, 2, "EMA 20>50, MACD up, RSI 58, ADX 19 (weak)"),
    ("XOM", "Energy", "SHORT", 4, 2, "EMA 20<50, MACD down, RSI 41, OBV falling"),
    ("MSFT", "Software", "NEUTRAL", 3, 3, "Mixed: MACD up, EMA flat, RSI 50"),
    ("JNJ", "Pharma", "LONG", 4, 2, "EMA 20>50, RSI 56, Bollinger mid-band hold"),
]
