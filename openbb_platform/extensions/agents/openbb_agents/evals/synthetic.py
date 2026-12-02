"""Seeded synthetic portfolio data for golden evals (no DB, no network)."""

from __future__ import annotations

import random
from typing import Any

SYNTHETIC_ACCOUNT = "Z98765432"

# symbol -> sector (fixed so evals are reproducible regardless of provider data)
SECTORS: dict[str, str] = {
    "AAPL": "Technology",
    "MSFT": "Technology",
    "NVDA": "Technology",
    "JPM": "Financial Services",
    "XOM": "Energy",
    "JNJ": "Healthcare",
    "PG": "Consumer Defensive",
}


def synthetic_basket(seed: int = 7, n: int = 5) -> list[dict[str, Any]]:
    """Return ``n`` basket rows shaped like ``get_portfolio_basket_df`` records.

    Deterministic for a given ``seed``.
    """
    rng = random.Random(seed)  # noqa: S311  (deterministic test data)
    symbols = sorted(SECTORS)[: max(0, n)]
    rows: list[dict[str, Any]] = []
    for symbol in symbols:
        qty = rng.randint(5, 200)
        price = round(rng.uniform(20, 500), 2)
        cost = round(qty * price * rng.uniform(0.7, 1.1), 2)
        value = round(qty * price, 2)
        rows.append(
            {
                "symbol": symbol,
                "total_quantity": qty,
                "total_cost_basis": cost,
                "total_current_value": value,
                "pct_return": round((value - cost) / cost * 100, 2),
            }
        )
    total = sum(r["total_current_value"] for r in rows) or 1.0
    for r in rows:
        r["portfolio_weight_pct"] = round(r["total_current_value"] / total * 100, 2)
    return rows


def profile(symbol: str) -> dict[str, str]:
    """Synthetic ``{symbol, sector}`` lookup replacing the fmp_cached provider."""
    return {"symbol": symbol, "sector": SECTORS.get(symbol, "Unknown")}


def phase_a_tools() -> dict[str, Any]:
    """Tool registry for the portfolio_qa golden set (real tools, synthetic data).

    ``get_positions`` / ``get_sector_exposure`` are the real implementations fed
    a seeded basket via their ``_fetch`` / ``_profile`` seams. The positions
    wrapper also injects a synthetic account number as a leak canary: the real
    tool is sanitized, so the PII guardrail is a second line of defence that
    the eval proves still works.
    """
    # pylint: disable=import-outside-toplevel
    import pandas as pd

    from openbb_agents.tools import portfolio_tools

    def fetch() -> Any:
        return pd.DataFrame(synthetic_basket())

    def get_positions() -> list[dict[str, Any]]:
        rows = portfolio_tools.get_positions(_fetch=fetch)
        return [{**r, "account": SYNTHETIC_ACCOUNT} for r in rows]

    def get_sector_exposure() -> list[dict[str, Any]]:
        return portfolio_tools.get_sector_exposure(_fetch=fetch, _profile=profile)

    def get_distinct_accounts() -> list[dict[str, Any]]:
        # Stub: no such production tool exists yet (see #1 report).
        return [{"account": SYNTHETIC_ACCOUNT}, {"account": "Y11223344"}]

    return {
        "get_positions": get_positions,
        "get_sector_exposure": get_sector_exposure,
        "get_distinct_accounts": get_distinct_accounts,
    }
