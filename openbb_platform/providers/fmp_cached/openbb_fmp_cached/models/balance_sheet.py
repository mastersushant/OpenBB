"""Cached balance_sheet model for FMP with dedicated database persistence.

Rows are keyed by (symbol, period, date) and kept for good (#1302, #1303):
a refresh adds new periods and overwrites restated ones, and
``BALANCE_SHEET_TTL_DAYS`` is a refresh-after interval, not an expiry.
"""

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

from openbb_fmp.models.balance_sheet import (
    FMPBalanceSheetData,
    FMPBalanceSheetFetcher,
    FMPBalanceSheetQueryParams,
)

from openbb_fmp_cached.utils.cache_schema import create_balance_sheet_table
from openbb_fmp_cached.utils.database import init_database
from openbb_fmp_cached.utils.durable_cache import (
    DEFAULT_STATEMENT_LIMIT,
    TTM_PERIOD,
    Segment,
    ensure_statement_history_key,
    read_statement_cache,
    record_fetch_counts,
    serve_stored_or_raise,
    serve_stored_rows,
    statement_periods,
    stored_period,
    symbols_missing_from,
    upsert_statement_rows,
)

logger = logging.getLogger(__name__)

# Refresh-after interval (#1302): older rows are refetched, never deleted.
BALANCE_SHEET_TTL_DAYS = 1
_TABLE = "balance_sheet"


class FMPCachedBalanceSheetFetcher(FMPBalanceSheetFetcher):
    """FMP Cached Balance Sheet Fetcher with dedicated database persistence."""

    @staticmethod
    def transform_query(params: dict[str, Any]) -> FMPBalanceSheetQueryParams:
        """Transform query params."""
        return FMPBalanceSheetQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: FMPBalanceSheetQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Extract balance sheet data with database persistence."""
        resolved_credentials = _resolve_credentials(credentials)

        try:
            init_database()
            create_balance_sheet_table()
        except Exception as exc:
            logger.warning(
                "Balance sheet cache init failed, using direct FMP call: %s", exc
            )
            return await FMPBalanceSheetFetcher.aextract_data(
                query,
                resolved_credentials,
                **kwargs,
            )
        # DDL and a self-join may run here: keep them off the event loop.
        history_ready = await asyncio.to_thread(ensure_statement_history_key, _TABLE)

        symbols = [
            symbol.strip() for symbol in query.symbol.split(",") if symbol.strip()
        ]
        results: list[dict] = []
        symbols_to_fetch: list[str] = []

        for symbol in symbols:
            cached = _get_cached_balance_sheet(symbol, query)
            if cached is not None:
                results.extend(cached)
            else:
                symbols_to_fetch.append(symbol)

        if symbols_to_fetch:
            fetch_query = query.model_copy(
                update={"symbol": ",".join(symbols_to_fetch)}
            )

            def read_stored(sym: str) -> list[dict[str, Any]]:
                return _get_cached_balance_sheet(sym, query, allow_stale=True) or []

            try:
                fresh_data = await FMPBalanceSheetFetcher.aextract_data(
                    fetch_query,
                    resolved_credentials,
                    **kwargs,
                )
            except Exception as exc:
                # #1302: the last good copy wins when FMP fails, but only
                # when every symbol has one; otherwise the error stands.
                results.extend(
                    serve_stored_or_raise(_TABLE, symbols_to_fetch, read_stored, exc)
                )
                fresh_data, symbols_to_fetch = [], []
            if fresh_data and history_ready:
                # A cache write failure must not discard the fresh data:
                # the FMP call has been paid for.
                try:
                    _store_balance_sheets(fresh_data, period=_ttm_label(query))
                except Exception as exc:
                    logger.warning(
                        "Balance sheet cache write failed (data returned anyway): %s",
                        exc,
                    )
                else:
                    record_fetch_counts(
                        _TABLE,
                        symbols_to_fetch,
                        _segments(query),
                        fresh_data,
                        _ttm_label(query),
                    )
            elif fresh_data:
                logger.warning(
                    "Balance sheet cache write skipped: history key missing (#1303)"
                )
            results.extend(fresh_data)
            results.extend(
                serve_stored_rows(
                    _TABLE,
                    symbols_missing_from(symbols_to_fetch, fresh_data),
                    read_stored,
                    "no rows returned",
                )
            )

        return sorted(
            results,
            key=lambda item: (
                (
                    symbols.index(item.get("symbol", ""))
                    if item.get("symbol") in symbols
                    else len(symbols)
                ),
                item.get("date", ""),
            ),
            reverse=True,
        )

    @staticmethod
    def transform_data(
        query: FMPBalanceSheetQueryParams,
        data: list[dict],
        **kwargs: Any,
    ) -> list[FMPBalanceSheetData]:
        """Transform raw data to standardized model."""
        return FMPBalanceSheetFetcher.transform_data(query, data, **kwargs)


def _resolve_credentials(credentials: dict[str, str] | None) -> dict[str, str] | None:
    """Resolve credentials and translate fmp_cached key if needed."""
    if credentials and credentials.get("fmp_api_key"):
        return credentials

    if credentials and credentials.get("fmp_cached_api_key"):
        return {"fmp_api_key": credentials["fmp_cached_api_key"]}

    try:
        # pylint: disable-next=import-outside-toplevel
        from openbb_core.app.service.user_service import UserService

        user_settings = UserService().default_user_settings
        api_key = getattr(user_settings.credentials, "fmp_api_key", None)
        if api_key:
            api_key_value = (
                api_key.get_secret_value()
                if hasattr(api_key, "get_secret_value")
                else str(api_key)
            )
            return {"fmp_api_key": api_key_value}
    except Exception as exc:
        logger.warning("Unable to resolve FMP credentials from user settings: %s", exc)

    return credentials


def _ttm_label(query_params: FMPBalanceSheetQueryParams) -> str | None:
    """Return ``TTM`` when the query asks for trailing-twelve-month rows."""
    return TTM_PERIOD if str(query_params.period).lower() == "ttm" else None


def _segments(query_params: FMPBalanceSheetQueryParams) -> list[Segment]:
    """Period set and row count this query needs (FMP's default limit is 5)."""
    limit = query_params.limit or DEFAULT_STATEMENT_LIMIT
    return [(statement_periods(str(query_params.period)), limit)]


def _get_cached_balance_sheet(
    symbol: str,
    query_params: FMPBalanceSheetQueryParams,
    *,
    allow_stale: bool = False,
) -> list[dict[str, Any]] | None:
    """Read stored balance sheet rows for the requested period (#1303).

    Returns the newest ``limit`` rows for the period when the last fetch of
    that period set (``fmp_statement_fetch_state``) ran within the refresh
    interval, on the database clock, and covered the request; else ``None``
    (a miss) and the caller asks FMP; ``[]`` is a recorded empty answer.
    ``allow_stale`` returns whatever is stored
    (FMP-failure path).
    """
    return read_statement_cache(
        _TABLE,
        symbol,
        _segments(query_params),
        timedelta(days=BALANCE_SHEET_TTL_DAYS),
        allow_stale=allow_stale,
    )


def _store_balance_sheets(
    statements: list[dict[str, Any]], period: str | None = None
) -> None:
    """Upsert balance sheet records per symbol, keyed by (symbol, period, date).

    New periods are added, a restated period is overwritten and older
    periods are kept (#1303). ``period`` overrides the stored period label
    (``TTM`` for trailing-twelve-month queries).
    """
    if not statements:
        return

    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for item in statements:
        sym = (item.get("symbol") or "").strip()
        if not sym:
            continue
        by_symbol.setdefault(sym, []).append(
            {
                "symbol": sym,
                "date": item.get("date"),
                "period": stored_period(item, period),
                "currency": item.get("reportedCurrency"),
                "total_assets": item.get("totalAssets"),
                "total_liabilities": item.get("totalLiabilities"),
                "total_equity": (
                    item.get("totalStockholdersEquity") or item.get("totalEquity")
                ),
                "data_json": json.dumps(item),
            }
        )

    for rows in by_symbol.values():
        upsert_statement_rows(
            _TABLE,
            rows,
            columns=[
                "symbol",
                "date",
                "period",
                "currency",
                "total_assets",
                "total_liabilities",
                "total_equity",
                "data_json",
            ],
        )
