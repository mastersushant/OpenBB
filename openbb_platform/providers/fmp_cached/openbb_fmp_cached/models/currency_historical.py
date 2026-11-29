"""Cached currency_historical model for FMP, with the EOD ``light`` variant (#1305)."""

from openbb_fmp.models.currency_historical import (
    FMPCurrencyHistoricalData,
    FMPCurrencyHistoricalFetcher,
    FMPCurrencyHistoricalQueryParams,
)

from openbb_fmp_cached.models.light_variant import create_light_capable_fetcher

FMPCachedCurrencyHistoricalFetcher = create_light_capable_fetcher(
    FMPCurrencyHistoricalFetcher,
    FMPCurrencyHistoricalQueryParams,
    FMPCurrencyHistoricalData,
    "CurrencyHistorical",
)
