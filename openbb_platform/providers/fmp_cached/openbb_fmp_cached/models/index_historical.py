"""Cached index_historical model for FMP, with the EOD ``light`` variant (#1305)."""

from openbb_fmp.models.index_historical import (
    FMPIndexHistoricalData,
    FMPIndexHistoricalFetcher,
    FMPIndexHistoricalQueryParams,
)

from openbb_fmp_cached.models.light_variant import create_light_capable_fetcher

FMPCachedIndexHistoricalFetcher = create_light_capable_fetcher(
    FMPIndexHistoricalFetcher,
    FMPIndexHistoricalQueryParams,
    FMPIndexHistoricalData,
    "IndexHistorical",
)
