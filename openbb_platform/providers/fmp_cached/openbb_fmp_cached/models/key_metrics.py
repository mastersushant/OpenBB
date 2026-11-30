"""Cached key_metrics model for FMP with dedicated database persistence.

Rows are keyed by (symbol, period, date) and kept for good (#1302, #1303).
The TTM row is stored under period ``TTM``; ``KEY_METRICS_TTL_DAYS`` is a
refresh-after interval, not an expiry.
"""

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

from openbb_fmp.models.key_metrics import (
    FMPKeyMetricsData,
    FMPKeyMetricsFetcher,
    FMPKeyMetricsQueryParams,
)

from openbb_fmp_cached.utils.cache_schema import create_key_metrics_table
from openbb_fmp_cached.utils.database import init_database
from openbb_fmp_cached.utils.durable_cache import (
    Segment,
    ensure_statement_history_key,
    metric_segments,
    read_statement_cache,
    record_fetch_counts,
    serve_stored_or_raise,
    serve_stored_rows,
    stored_period,
    symbols_missing_from,
    upsert_statement_rows,
)

logger = logging.getLogger(__name__)

# Refresh-after interval (#1302): older rows are refetched, never deleted.
KEY_METRICS_TTL_DAYS = 1
_TABLE = "key_metrics"


class FMPCachedKeyMetricsFetcher(FMPKeyMetricsFetcher):
    """FMP Cached Key Metrics Fetcher with dedicated database persistence."""

    @staticmethod
    def transform_query(params: dict[str, Any]) -> FMPKeyMetricsQueryParams:
        """Transform query params."""
        return FMPKeyMetricsQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: FMPKeyMetricsQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Extract key metrics data with database persistence."""
        resolved_credentials = _resolve_credentials(credentials)

        try:
            init_database()
            create_key_metrics_table()
        except Exception as exc:
            logger.warning(
                "Key metrics cache init failed, using direct FMP call: %s", exc
            )
            return await FMPKeyMetricsFetcher.aextract_data(
                query, resolved_credentials, **kwargs
            )
        # DDL and a self-join may run here: keep them off the event loop.
        history_ready = await asyncio.to_thread(ensure_statement_history_key, _TABLE)

        symbols = [
            symbol.strip() for symbol in query.symbol.split(",") if symbol.strip()
        ]
        results: list[dict] = []
        symbols_to_fetch: list[str] = []

        for symbol in symbols:
            cached = _get_cached_key_metrics(symbol, query)
            if cached is not None:
                results.extend(cached)
            else:
                symbols_to_fetch.append(symbol)

        if symbols_to_fetch:
            fetch_query = query.model_copy(
                update={"symbol": ",".join(symbols_to_fetch)}
            )

            def read_stored(sym: str) -> list[dict[str, Any]]:
                return _get_cached_key_metrics(sym, query, allow_stale=True) or []

            try:
                fresh_data = await FMPKeyMetricsFetcher.aextract_data(
                    fetch_query, resolved_credentials, **kwargs
                )
            except Exception as exc:
                # #1302: the last good copy wins when FMP fails, but only
                # when every symbol has one; otherwise the error stands.
                results.extend(
                    serve_stored_or_raise(_TABLE, symbols_to_fetch, read_stored, exc)
                )
                fresh_data, symbols_to_fetch = [], []
            if fresh_data and history_ready:
                # bd-e3v8: cache write failure MUST NOT discard fresh data.
                try:
                    _store_key_metrics(fresh_data)
                except Exception as exc:
                    logger.warning(
                        "Key metrics cache write failed (data returned anyway): %s",
                        exc,
                    )
                else:
                    record_fetch_counts(
                        _TABLE, symbols_to_fetch, _segments(query), fresh_data
                    )
            elif fresh_data:
                logger.warning(
                    "Key metrics cache write skipped: history key missing (#1303)"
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
        query: FMPKeyMetricsQueryParams,
        data: list[dict],
        **kwargs: Any,
    ) -> list[FMPKeyMetricsData]:
        """Transform raw data to standardized model."""
        return FMPKeyMetricsFetcher.transform_data(query, data, **kwargs)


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


def _segments(query_params: FMPKeyMetricsQueryParams) -> list[Segment]:
    """Period sets and row counts (upstream requests limit=1 when none is given)."""
    return metric_segments(
        str(query_params.period),
        query_params.ttm,
        query_params.limit,
        default_limit=1,
    )


def _get_cached_key_metrics(
    symbol: str,
    query_params: FMPKeyMetricsQueryParams,
    *,
    allow_stale: bool = False,
) -> list[dict[str, Any]] | None:
    """Read stored key metrics: the newest TTM row and/or ``limit`` periods.

    Answers only when, for every requested part (TTM and/or periods), the
    last fetch recorded in ``fmp_statement_fetch_state`` ran within the
    refresh interval, on the database clock, and covered the request; a part
    whose last fetch returned no rows is answered empty. Else ``None`` (a miss) and the
    caller asks FMP (#1303). ``allow_stale`` returns whatever is stored
    (FMP-failure path).
    """
    return read_statement_cache(
        _TABLE,
        symbol,
        _segments(query_params),
        timedelta(days=KEY_METRICS_TTL_DAYS),
        allow_stale=allow_stale,
    )


def _store_key_metrics(metrics: list[dict[str, Any]]) -> None:
    """Upsert key metrics per symbol, keyed by (symbol, period, date) (#1303)."""
    if not metrics:
        return

    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for item in metrics:
        sym = (item.get("symbol") or "").strip()
        if not sym:
            continue
        by_symbol.setdefault(sym, []).append(
            {
                "symbol": sym,
                "date": item.get("date"),
                "period": stored_period(item),
                "currency": item.get("reportedCurrency"),
                "market_cap": item.get("marketCap"),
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
                "market_cap",
                "data_json",
            ],
        )
