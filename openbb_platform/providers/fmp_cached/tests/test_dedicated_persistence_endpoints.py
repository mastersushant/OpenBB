"""Tests for dedicated persistence fetchers in fmp_cached provider."""

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from openbb_fmp.models.balance_sheet import FMPBalanceSheetQueryParams
from openbb_fmp.models.cash_flow import FMPCashFlowStatementQueryParams
from openbb_fmp.models.equity_peers import FMPEquityPeersQueryParams
from openbb_fmp.models.equity_profile import FMPEquityProfileQueryParams
from openbb_fmp.models.equity_quote import FMPEquityQuoteQueryParams
from openbb_fmp.models.financial_ratios import FMPFinancialRatiosQueryParams
from openbb_fmp.models.income_statement import FMPIncomeStatementQueryParams
from openbb_fmp.models.key_metrics import FMPKeyMetricsQueryParams
from openbb_fmp_cached.models.balance_sheet import FMPCachedBalanceSheetFetcher
from openbb_fmp_cached.models.cash_flow import FMPCachedCashFlowStatementFetcher
from openbb_fmp_cached.models.equity_peers import FMPCachedEquityPeersFetcher
from openbb_fmp_cached.models.equity_profile import FMPCachedEquityProfileFetcher
from openbb_fmp_cached.models.equity_quote import FMPCachedEquityQuoteFetcher
from openbb_fmp_cached.models.financial_ratios import FMPCachedFinancialRatiosFetcher
from openbb_fmp_cached.models.income_statement import FMPCachedIncomeStatementFetcher
from openbb_fmp_cached.models.key_metrics import FMPCachedKeyMetricsFetcher
from openbb_fmp_cached.utils import database, durable_cache


def test_equity_profile_cache_hit_uses_database():
    """Profile fetcher should return cached payload without FMP call."""
    query = FMPEquityProfileQueryParams(symbol="AAPL")
    cached_payload = {
        "symbol": "AAPL",
        "companyName": "Apple Inc.",
        "exchange": "NASDAQ",
    }

    with (
        patch("openbb_fmp_cached.models.equity_profile.init_database"),
        patch("openbb_fmp_cached.models.equity_profile.create_equity_profile_table"),
        patch(
            "openbb_fmp_cached.models.equity_profile.execute_query",
            return_value=[{"data_json": json.dumps(cached_payload)}],
        ),
        patch(
            "openbb_fmp_cached.models.equity_profile.FMPEquityProfileFetcher.aextract_data",
            new_callable=AsyncMock,
        ) as mock_fmp,
    ):
        result = asyncio.run(
            FMPCachedEquityProfileFetcher.aextract_data(query, {"fmp_api_key": "key"})
        )

    assert result == [cached_payload]
    mock_fmp.assert_not_awaited()


def test_equity_quote_cache_miss_fetches_and_stores():
    """Quote fetcher should call FMP and persist when cache misses."""
    query = FMPEquityQuoteQueryParams(symbol="AAPL")
    fresh_payload = [
        {"symbol": "AAPL", "price": 100.0, "dayHigh": 101.0, "dayLow": 99.0}
    ]

    with (
        patch("openbb_fmp_cached.models.equity_quote.init_database"),
        patch("openbb_fmp_cached.models.equity_quote.create_equity_quote_table"),
        patch(
            "openbb_fmp_cached.models.equity_quote.execute_query", side_effect=[[], 1]
        ),
        patch(
            "openbb_fmp_cached.models.equity_quote.replace_rows"
        ) as mock_many,  # #784
        patch(
            "openbb_fmp_cached.models.equity_quote.FMPEquityQuoteFetcher.aextract_data",
            new_callable=AsyncMock,
            return_value=fresh_payload,
        ) as mock_fmp,
    ):
        result = asyncio.run(
            FMPCachedEquityQuoteFetcher.aextract_data(query, {"fmp_api_key": "key"})
        )

    assert result == fresh_payload
    mock_fmp.assert_awaited_once()
    mock_many.assert_called_once()


def test_equity_peers_cache_miss_fetches_and_stores():
    """Peers fetcher should call FMP and persist when cache misses."""
    query = FMPEquityPeersQueryParams(symbol="CLS")
    fresh_payload = [
        {"symbol": "JBL", "companyName": "Jabil Inc.", "mktCap": 12345, "price": 200.0}
    ]

    with (
        patch("openbb_fmp_cached.models.equity_peers.init_database"),
        patch("openbb_fmp_cached.models.equity_peers.create_equity_peers_table"),
        patch("openbb_fmp_cached.models.equity_peers.execute_query", return_value=[]),
        patch("openbb_fmp_cached.models.equity_peers.run_in_transaction") as mock_tx,
        patch(
            "openbb_fmp_cached.models.equity_peers.FMPEquityPeersFetcher.aextract_data",
            new_callable=AsyncMock,
            return_value=fresh_payload,
        ) as mock_fmp,
    ):
        result = asyncio.run(
            FMPCachedEquityPeersFetcher.aextract_data(query, {"fmp_api_key": "key"})
        )

    assert result == fresh_payload
    mock_fmp.assert_awaited_once()
    # #1406: DELETE + INSERT run in one transaction.
    mock_tx.assert_called_once()
    steps = mock_tx.call_args.args[0]
    assert [sql.split()[0] for sql, _ in steps] == ["DELETE", "INSERT"]
    assert steps[1][1][0][0] == "JBL"


# ---------------------------------------------------------------------------
# Statement fetchers (#1303): rows keyed by (symbol, period, date), filtered by
# the stored period column, upserted on refresh. Exercised against the shared
# SQLite seam so the real SQL runs (no MySQL).
# ---------------------------------------------------------------------------

_STATEMENT_DDL = """
CREATE TABLE IF NOT EXISTS {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, date TEXT, period TEXT,
    currency TEXT, total_assets REAL, total_liabilities REAL, total_equity REAL,
    operating_cash_flow REAL, capital_expenditure REAL, free_cash_flow REAL,
    revenue REAL, net_income REAL, market_cap REAL, pe_ratio REAL,
    pb_ratio REAL, debt_to_equity REAL, current_ratio REAL, roe REAL, roa REAL,
    data_json TEXT, cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    is_valid BOOLEAN DEFAULT 1
)
"""


@pytest.fixture
def statement_db(mysqlish_seam, monkeypatch):
    for module in (durable_cache, database):
        monkeypatch.setattr(module, "execute_query", mysqlish_seam)
    monkeypatch.setattr(durable_cache, "execute_many", mysqlish_seam.many)
    durable_cache._reset_statement_key_flags_for_tests()
    yield mysqlish_seam
    durable_cache._reset_statement_key_flags_for_tests()


def _seed(db, table, rows):
    db.conn.executescript(_STATEMENT_DDL.format(name=table))
    recent = (datetime.now() - timedelta(hours=1)).isoformat(sep=" ")
    db.conn.executemany(
        f"INSERT INTO {table} (symbol, date, period, data_json, cached_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(r["symbol"], r["date"], p, json.dumps(r), recent) for p, r in rows],
    )
    db.conn.commit()
    # A cache hit needs a recent fetch that covered the request (#1406).
    counts: dict[tuple[str, str], int] = {}
    for p, r in rows:
        counts[(r["symbol"], p)] = counts.get((r["symbol"], p), 0) + 1
    for (symbol, p), n in counts.items():
        db.mark_fetched(table, symbol, (p,), n, n)


def _patched(module, table):
    return (
        patch(f"openbb_fmp_cached.models.{module}.init_database"),
        patch(f"openbb_fmp_cached.models.{module}.create_{table}_table"),
    )


def test_key_metrics_cache_hit_filters_ttm_only(statement_db):
    """ttm='only' is answered by the newest TTM row, not by periodic rows."""
    query = FMPKeyMetricsQueryParams(
        symbol="AAPL", ttm="only", period="annual", limit=5
    )
    ttm = {"symbol": "AAPL", "fiscal_period": "TTM", "date": "2026-01-01"}
    _seed(
        statement_db,
        "key_metrics",
        [
            ("TTM", ttm),
            ("Q4", {"symbol": "AAPL", "period": "Q4", "date": "2025-12-31"}),
        ],
    )
    init, create = _patched("key_metrics", "key_metrics")
    with (
        init,
        create,
        patch(
            "openbb_fmp_cached.models.key_metrics.FMPKeyMetricsFetcher.aextract_data",
            new_callable=AsyncMock,
        ) as mock_fmp,
    ):
        result = asyncio.run(
            FMPCachedKeyMetricsFetcher.aextract_data(query, {"fmp_api_key": "key"})
        )

    assert result == [ttm]
    mock_fmp.assert_not_awaited()


def test_income_statement_cache_hit_uses_database(statement_db):
    """Two stored FY rows answer an annual limit=2 query without FMP."""
    query = FMPIncomeStatementQueryParams(symbol="AAPL", period="annual", limit=2)
    _seed(
        statement_db,
        "income_statement",
        [
            (
                "FY",
                {
                    "symbol": "AAPL",
                    "period": "FY",
                    "date": "2025-12-31",
                    "revenue": 1000,
                },
            ),
            (
                "FY",
                {
                    "symbol": "AAPL",
                    "period": "FY",
                    "date": "2024-12-31",
                    "revenue": 900,
                },
            ),
        ],
    )
    init, create = _patched("income_statement", "income_statement")
    with (
        init,
        create,
        patch(
            "openbb_fmp_cached.models.income_statement.FMPIncomeStatementFetcher.aextract_data",
            new_callable=AsyncMock,
        ) as mock_fmp,
    ):
        result = asyncio.run(
            FMPCachedIncomeStatementFetcher.aextract_data(query, {"fmp_api_key": "key"})
        )

    assert [r["revenue"] for r in result] == [1000, 900]
    mock_fmp.assert_not_awaited()


@pytest.mark.parametrize(
    "module, table, fetcher, query_cls, upstream, extra",
    [
        (
            "balance_sheet",
            "balance_sheet",
            FMPCachedBalanceSheetFetcher,
            FMPBalanceSheetQueryParams,
            "FMPBalanceSheetFetcher",
            {"totalAssets": 12345},
        ),
        (
            "cash_flow",
            "cash_flow",
            FMPCachedCashFlowStatementFetcher,
            FMPCashFlowStatementQueryParams,
            "FMPCashFlowStatementFetcher",
            {"freeCashFlow": 4567},
        ),
    ],
)
def test_statement_cache_miss_fetches_and_upserts(
    statement_db, module, table, fetcher, query_cls, upstream, extra
):
    """A cache miss calls FMP once and upserts the rows (no DELETE)."""
    query = query_cls(symbol="AAPL", period="annual", limit=1)
    fresh_payload = [{"symbol": "AAPL", "period": "FY", "date": "2025-12-31", **extra}]
    _seed(statement_db, table, [])
    init, create = _patched(module, table)
    with (
        init,
        create,
        patch(
            f"openbb_fmp_cached.models.{module}.{upstream}.aextract_data",
            new_callable=AsyncMock,
            return_value=fresh_payload,
        ) as mock_fmp,
    ):
        result = asyncio.run(fetcher.aextract_data(query, {"fmp_api_key": "key"}))

    assert result == fresh_payload
    mock_fmp.assert_awaited_once()
    assert statement_db.rows(f"SELECT symbol, period, date FROM {table}") == [
        {"symbol": "AAPL", "period": "FY", "date": "2025-12-31"}
    ]
    assert not any(
        q.lstrip().upper().startswith("DELETE") for q in statement_db.statements
    )


def test_financial_ratios_cache_hit_filters_ttm_only(statement_db):
    """ttm='only' on ratios is answered by the stored TTM row alone."""
    query = FMPFinancialRatiosQueryParams(
        symbol="AAPL", ttm="only", period="annual", limit=5
    )
    ttm = {"symbol": "AAPL", "fiscal_period": "TTM", "date": "2026-01-01"}
    _seed(
        statement_db,
        "financial_ratios",
        [
            ("TTM", ttm),
            ("FY", {"symbol": "AAPL", "period": "FY", "date": "2025-12-31"}),
        ],
    )
    init, create = _patched("financial_ratios", "financial_ratios")
    with (
        init,
        create,
        patch(
            "openbb_fmp_cached.models.financial_ratios.ensure_financial_ratios_unique_index"
        ),
        patch(
            "openbb_fmp_cached.models.financial_ratios.FMPFinancialRatiosFetcher.aextract_data",
            new_callable=AsyncMock,
        ) as mock_fmp,
    ):
        result = asyncio.run(
            FMPCachedFinancialRatiosFetcher.aextract_data(query, {"fmp_api_key": "key"})
        )

    assert result == [ttm]
    mock_fmp.assert_not_awaited()
