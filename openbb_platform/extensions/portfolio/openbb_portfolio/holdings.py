"""Pure DataFrame views of lot-level holdings (token-gated routes, #1486).

Ported from the original ``portfolio_app/src/service.py``. Every function
takes the positions frame from :func:`openbb_portfolio.data.get_positions_df`
and returns a new frame; no database access, no logging of values.
"""

from __future__ import annotations

import pandas as pd

from openbb_portfolio.data import filter_df

_COST_BASIS_COLUMNS = [
    "symbol",
    "account_name",
    "acquired",
    "term",
    "quantity",
    "avg_cost_basis",
    "cost_basis_total",
    "current_value",
    "total_gain_loss",
    "pct_gain_loss",
    "share_source",
    "grant_date",
    "transfer_avail_date",
]


def _pct_return(gain: pd.Series, cost: pd.Series) -> pd.Series:
    """Percent return, 0 where the cost basis is zero."""
    return ((gain / cost.replace(0, float("nan"))) * 100).round(2).fillna(0)


def positions_detail(
    df: pd.DataFrame, account: str | None = None, owner: str | None = None
) -> pd.DataFrame:
    """Filter lots and sort by current value, largest first."""
    df = filter_df(df, account=account, owner=owner)
    if df.empty:
        return df
    return df.sort_values("current_value", ascending=False).reset_index(drop=True)


def allocation_by_account(df: pd.DataFrame, owner: str | None = None) -> pd.DataFrame:
    """Per-account symbol count, totals and return."""
    df = filter_df(df, owner=owner)
    if df.empty:
        return pd.DataFrame()
    result = df.groupby(["account_name", "owner"], as_index=False, dropna=False).agg(
        num_symbols=("symbol", "nunique"),
        total_value=("current_value", "sum"),
        total_cost_basis=("cost_basis_total", "sum"),
        total_gain_loss=("total_gain_loss", "sum"),
    )
    result["pct_return"] = _pct_return(
        result["total_gain_loss"], result["total_cost_basis"]
    )
    return result.sort_values("total_value", ascending=False).reset_index(drop=True)


def cost_basis_lots(
    df: pd.DataFrame, symbol: str | None = None, account: str | None = None
) -> pd.DataFrame:
    """Per-lot cost basis, sorted by symbol then acquisition date."""
    df = filter_df(df, symbol=symbol, account=account)
    df = df[[c for c in _COST_BASIS_COLUMNS if c in df.columns]]
    if df.empty:
        return df
    return df.sort_values(["symbol", "acquired"]).reset_index(drop=True)


def tax_summary(df: pd.DataFrame, owner: str | None = None) -> pd.DataFrame:
    """Short- vs long-term gains grouped by account and term."""
    df = filter_df(df, owner=owner)
    if df.empty or "term" not in df.columns:
        return pd.DataFrame()
    df = df[df["term"].fillna("").astype(str).str.strip() != ""]
    if df.empty:
        return pd.DataFrame()
    result = df.groupby(
        ["account_name", "owner", "term"], as_index=False, dropna=False
    ).agg(
        num_lots=("quantity", "count"),
        total_quantity=("quantity", "sum"),
        total_cost_basis=("cost_basis_total", "sum"),
        total_current_value=("current_value", "sum"),
        total_gain_loss=("total_gain_loss", "sum"),
    )
    result["pct_return"] = _pct_return(
        result["total_gain_loss"], result["total_cost_basis"]
    )
    return result.sort_values(["account_name", "term"]).reset_index(drop=True)
