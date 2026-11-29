"""Cached crypto_historical model for FMP, with the EOD ``light`` variant (#1305)."""

from openbb_fmp.models.crypto_historical import (
    FMPCryptoHistoricalData,
    FMPCryptoHistoricalFetcher,
    FMPCryptoHistoricalQueryParams,
)

from openbb_fmp_cached.models.light_variant import create_light_capable_fetcher

FMPCachedCryptoHistoricalFetcher = create_light_capable_fetcher(
    FMPCryptoHistoricalFetcher,
    FMPCryptoHistoricalQueryParams,
    FMPCryptoHistoricalData,
    "CryptoHistorical",
)
