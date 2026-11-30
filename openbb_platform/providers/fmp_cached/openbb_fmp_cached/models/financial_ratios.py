"""Cached financial_ratios model for FMP with dedicated database persistence.

Restatement handling (bd-ygoh)
------------------------------
The cache reads are gated purely on ``cached_at`` (via
``FINANCIAL_RATIOS_TTL_DAYS``). Once a symbol's rows are cached, the
1-day TTL keeps them fresh from a wall-clock perspective — but the
FMP source can restate historical ratios (methodology fix, amended
filing) at any time. Pre-fix a restatement would silently disagree
with the cache until the row aged out.

Post-fix (option B from bd-ygoh): callers who suspect a restatement
pass ``refresh=True`` to ``aextract_data`` to BYPASS the cache-read
step and refetch every requested symbol. The write path
(``_store_financial_ratios``) upserts on (symbol, date, period, currency), so the
refetch overwrites each restated period and keeps every other period
(#1303). Stored rows are never deleted (#1302); if FMP fails, the last
stored rows are served with a WARNING, except under ``refresh=True``.

The proper fix (option A: persist ``acceptedDate``/``filing_date`` and
version rows per-(symbol, date, filing_date)) is deferred to a Tier-3
refactor with its own schema migration — tracked separately. Until
then, ``refresh=True`` is the tactical escape hatch.
"""

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

from openbb_fmp.models.financial_ratios import (
    FMPFinancialRatiosData,
    FMPFinancialRatiosFetcher,
    FMPFinancialRatiosQueryParams,
)

from openbb_fmp_cached.utils.cache_schema import (
    create_financial_ratios_table,
    ensure_financial_ratios_unique_index,
)
from openbb_fmp_cached.utils.database import init_database
from openbb_fmp_cached.utils.durable_cache import (
    DEFAULT_STATEMENT_LIMIT,
    Segment,
    ensure_statement_history_key,
    expire_fetch_state,
    metric_segments,
    read_statement_cache,
    record_currency,
    record_fetch_counts,
    serve_stored_or_raise,
    serve_stored_rows,
    stored_period,
    symbols_missing_from,
    upsert_statement_rows,
)

logger = logging.getLogger(__name__)

# See module docstring above for the restatement-handling design note
# (bd-ygoh). This 1-day TTL is wall-clock-only; it does NOT detect
# source-side restatements. Callers who need restatement-aware reads
# should pass ``refresh=True`` to ``aextract_data``.
# Refresh-after interval (#1302): older rows are refetched, never deleted.
FINANCIAL_RATIOS_TTL_DAYS = 1
_TABLE = "financial_ratios"


class FMPCachedFinancialRatiosFetcher(FMPFinancialRatiosFetcher):
    """FMP Cached Financial Ratios Fetcher with dedicated database persistence."""

    @staticmethod
    def transform_query(params: dict[str, Any]) -> FMPFinancialRatiosQueryParams:
        """Transform query params."""
        return FMPFinancialRatiosQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: FMPFinancialRatiosQueryParams,
        credentials: dict[str, str] | None,
        *,
        refresh: bool = False,
        **kwargs: Any,
    ) -> list[dict]:
        """Extract financial ratios data with database persistence.

        Cache-bypass keyword (bd-ygoh)
        ------------------------------
        Pass ``refresh=True`` to skip the cache-read step and refetch every
        requested symbol from FMP; the fetched periods overwrite the
        stored ones. Stored rows are never evicted (#1302), but they are
        not served either: an FMP error is raised and an empty response is
        returned as is. Use this when you suspect a
        restatement (methodology fix, amended filing). Default is
        ``refresh=False`` — cache-first behavior is unchanged.

        ``refresh`` is a **direct-fetcher-only escape hatch** (PR #355
        code-reviewer P1): the OBB router surface at
        ``obb.equity.fundamental.ratios(...)`` currently does NOT
        propagate arbitrary kwargs — the ``Query`` builder at
        ``openbb_core/provider/query.py`` composes ``params = {**
        standard_dict, **extra_dict}`` which drops unrecognized keys.
        Callers who need restatement-aware reads via the public router
        surface must either (a) bypass the cached provider by using
        ``provider='fmp'`` instead of ``'fmp_cached'`` for the affected
        call, or (b) wait for the Tier-3 per-row filing_date
        versioning refactor that will make cache reads restatement-
        aware without a manual flag. This escape hatch is documented
        here for scripts and notebooks that import the fetcher class
        directly.

        Keyword-only slot (PR #355 code-reviewer P2)
        --------------------------------------------
        ``refresh`` is declared as a keyword-only argument (after ``*``)
        rather than popped from ``**kwargs``. Self-documenting; future
        cache-layer kwargs can't accidentally leak to upstream.
        Upstream ``FMPFinancialRatiosFetcher.aextract_data`` doesn't
        accept ``refresh`` and would raise TypeError if it received it.
        """
        resolved_credentials = _resolve_credentials(credentials)

        try:
            init_database()
            create_financial_ratios_table()
            # bd-hyzu: migrate existing installs to UNIQUE(symbol,date,period).
            # Idempotent — no-op on fresh installs (constraint already inline)
            # or repeat runs (ALTER TABLE ADD UNIQUE already fails on duplicate).
            ensure_financial_ratios_unique_index()
        except Exception as exc:
            logger.warning(
                "Financial ratios cache init failed, using direct FMP call: %s", exc
            )
            return await FMPFinancialRatiosFetcher.aextract_data(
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

        if refresh:
            # Bypass the cache read; every requested symbol goes to
            # upstream. Rows are not evicted (#1302), but their fetch state
            # is, so a failed or empty refresh is not followed by stale
            # cache hits (#1406).
            logger.info(
                "financial_ratios refresh=True: bypassing cache for %d symbol(s)",
                len(symbols),
            )
            expire_fetch_state(_TABLE, symbols)
            symbols_to_fetch = list(symbols)
        else:
            for symbol in symbols:
                cached = _get_cached_financial_ratios(symbol, query)
                if cached is not None:
                    results.extend(cached)
                else:
                    symbols_to_fetch.append(symbol)

        if symbols_to_fetch:
            fetch_query = query.model_copy(
                update={"symbol": ",".join(symbols_to_fetch)}
            )

            def read_stored(sym: str) -> list[dict[str, Any]]:
                return _get_cached_financial_ratios(sym, query, allow_stale=True) or []

            try:
                fresh_data = await FMPFinancialRatiosFetcher.aextract_data(
                    fetch_query,
                    resolved_credentials,
                    **kwargs,
                )
            except Exception as exc:
                if refresh:
                    # The caller bypassed the cache: no stored rows (#1406).
                    raise
                # #1302: the last good copy wins when FMP fails, but only
                # when every symbol has one; otherwise the error stands.
                results.extend(
                    serve_stored_or_raise(_TABLE, symbols_to_fetch, read_stored, exc)
                )
                fresh_data, symbols_to_fetch = [], []
            if fresh_data and history_ready:
                # bd-e3v8: cache write failure MUST NOT discard fresh data.
                try:
                    _store_financial_ratios(fresh_data)
                except Exception as exc:
                    logger.warning(
                        "Financial ratios cache write failed (data returned "
                        "anyway): %s",
                        exc,
                    )
                else:
                    record_fetch_counts(
                        _TABLE, symbols_to_fetch, _segments(query), fresh_data
                    )
            elif fresh_data:
                logger.warning(
                    "Financial ratios cache write skipped: history key missing "
                    "(#1303)"
                )
            results.extend(fresh_data)
            if not refresh:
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
        query: FMPFinancialRatiosQueryParams,
        data: list[dict],
        **kwargs: Any,
    ) -> list[FMPFinancialRatiosData]:
        """Transform raw data to standardized model."""
        return FMPFinancialRatiosFetcher.transform_data(query, data, **kwargs)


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


def _segments(query_params: FMPFinancialRatiosQueryParams) -> list[Segment]:
    """Period sets and row counts this query needs (FMP documents limit 5)."""
    return metric_segments(
        str(query_params.period),
        query_params.ttm,
        query_params.limit,
        default_limit=DEFAULT_STATEMENT_LIMIT,
    )


def _get_cached_financial_ratios(
    symbol: str,
    query_params: FMPFinancialRatiosQueryParams,
    *,
    allow_stale: bool = False,
) -> list[dict[str, Any]] | None:
    """Read stored ratios: the newest TTM row and/or ``limit`` periods.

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
        timedelta(days=FINANCIAL_RATIOS_TTL_DAYS),
        allow_stale=allow_stale,
    )


def _store_financial_ratios(ratios: list[dict[str, Any]]) -> None:
    """Upsert ratios per symbol, keyed by (symbol, date, period, currency)."""
    if not ratios:
        return

    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for item in ratios:
        sym = (item.get("symbol") or "").strip()
        if not sym:
            continue
        by_symbol.setdefault(sym, []).append(
            {
                "symbol": sym,
                "date": item.get("date"),
                "period": stored_period(item),
                # #1406: '' when FMP sends no currency, so the row is kept.
                "currency": record_currency(item),
                "pe_ratio": (
                    item.get("priceToEarningsRatio")
                    or item.get("priceToEarningsRatioTTM")
                ),
                "pb_ratio": (
                    item.get("priceToBookRatio") or item.get("priceToBookRatioTTM")
                ),
                "debt_to_equity": (
                    item.get("debtToEquityRatio") or item.get("debtToEquityRatioTTM")
                ),
                "current_ratio": (
                    item.get("currentRatio") or item.get("currentRatioTTM")
                ),
                "roe": item.get("returnOnEquity") or item.get("returnOnEquityTTM"),
                "roa": item.get("returnOnAssets") or item.get("returnOnAssetsTTM"),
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
                "pe_ratio",
                "pb_ratio",
                "debt_to_equity",
                "current_ratio",
                "roe",
                "roa",
                "data_json",
            ],
        )
