"""Fetchers for the FMP endpoints that had no fmp_cached counterpart (#1307).

Twelve endpoints the MCP parity server already served from its raw store
(#1300) but no OpenBB command could reach. Each is a live pass-through that
keeps the raw answer in that same store (``_SearchFetcherBase`` and
``openbb_fmp_cached.utils.raw_response_store``), with the retention class of
the hosted endpoint:

- ``insider-trading/latest`` -> InsiderTradingLatest (feed)
- ``insider-trading/reporting-name`` -> InsiderTradingReportingName (revisable)
- ``insider-trading-transaction-type`` -> InsiderTradingTransactionTypes (reference)
- ``news/press-releases-latest`` -> PressReleasesLatest (feed)
- ``news/stock-latest`` -> StockNewsLatest (feed)
- ``sec-filings-company-search/cik`` -> SecCompanySearchCik (revisable)
- ``sec-filings-company-search/symbol`` -> SecCompanySearchSymbol (revisable)
- ``sec-filings-company-search/name`` -> SecCompanySearchName (revisable)
- ``house-trades-by-name`` -> HouseTradesByName (feed)
- ``senate-trades-by-name`` -> SenateTradesByName (feed)
- ``employee-count`` -> EmployeeCount (revisable)
- ``financial-reports-xlsx`` -> FinancialReportsXlsx (immutable-doc)

None of them returned 402 for our key (recorded 2026-11-28), so there is no
``plan_limited`` entry. ``financial-reports-xlsx`` answers with an XLSX
download, not JSON: the fetcher returns one row with the workbook as base64
and keeps the exact bytes in the store.
"""

# pylint: disable=import-outside-toplevel,unused-argument

from __future__ import annotations

import base64
import hashlib
import logging
import re
from typing import Any

from openbb_core.provider.abstract.data import Data
from openbb_core.provider.abstract.fetcher import Fetcher
from openbb_core.provider.abstract.query_params import QueryParams
from pydantic import ConfigDict, Field

from openbb_fmp_cached.models.as_reported_statements import (
    _SymbolYearPeriodQueryParams,
)
from openbb_fmp_cached.models.search_endpoints import (
    _DateRangeQueryParams,
    _PageLimitQueryParams,
    _SearchFetcherBase,
)
from openbb_fmp_cached.models.single_param_endpoints import (
    _SymbolLimitQueryParams,
    _SymbolQueryParams,
)
from openbb_fmp_cached.models.statement_extras import _CikQueryParams
from openbb_fmp_cached.models.stock_quotes import _NoParams
from openbb_fmp_cached.models.w5_w6_w8_extras import (
    FMPCachedGenericRowData,
    _NameQueryParams,
)

logger = logging.getLogger(__name__)

_XLSX_MAGIC = b"PK\x03\x04"


# ---------------------------------------------------------------------------
# Query params
# ---------------------------------------------------------------------------


class _InsiderLatestQueryParams(_PageLimitQueryParams):
    """Latest insider filings: paging and an optional filing date."""

    date: str | None = Field(
        default=None, description="Only filings of this day (YYYY-MM-DD)."
    )


class _NewsLatestQueryParams(_PageLimitQueryParams, _DateRangeQueryParams):
    """Latest news feed: paging and an optional date window."""


class _CompanyQueryParams(QueryParams):
    """SEC company search by name (the FMP parameter is ``company``)."""

    company: str = Field(description="Company name or part of it.")


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


class FMPCachedInsiderTradeLatestData(Data):
    """Row from ``/stable/insider-trading/latest``."""

    model_config = ConfigDict(extra="allow")

    symbol: str | None = Field(default=None, description="Ticker symbol.")
    filing_date: str | None = Field(default=None, description="SEC filing date.")
    transaction_date: str | None = Field(default=None, description="Trade date.")
    reporting_cik: str | None = Field(default=None, description="Insider CIK.")
    company_cik: str | None = Field(default=None, description="Issuer CIK.")
    transaction_type: str | None = Field(default=None, description="Transaction code.")
    securities_owned: float | None = Field(
        default=None, description="Securities owned after the trade."
    )
    reporting_name: str | None = Field(default=None, description="Insider name.")
    type_of_owner: str | None = Field(default=None, description="Insider role.")
    acquisition_or_disposition: str | None = Field(
        default=None, description="'A' acquired or 'D' disposed."
    )
    direct_or_indirect: str | None = Field(
        default=None, description="'D' direct or 'I' indirect ownership."
    )
    form_type: str | None = Field(default=None, description="SEC form (e.g. '4').")
    securities_transacted: float | None = Field(
        default=None, description="Securities in the trade."
    )
    price: float | None = Field(default=None, description="Price per security.")
    security_name: str | None = Field(default=None, description="Security name.")
    url: str | None = Field(default=None, description="SEC filing URL.")


class FMPCachedInsiderReportingNameData(Data):
    """Row from ``/stable/insider-trading/reporting-name``."""

    model_config = ConfigDict(extra="allow")

    reporting_cik: str | None = Field(default=None, description="Insider CIK.")
    reporting_name: str | None = Field(default=None, description="Insider name.")


class FMPCachedInsiderTransactionTypeData(Data):
    """Row from ``/stable/insider-trading-transaction-type``."""

    model_config = ConfigDict(extra="allow")

    transaction_type: str | None = Field(
        default=None, description="Transaction code (e.g. 'A-Award')."
    )


class FMPCachedNewsArticleData(Data):
    """Row from the press-release and stock-news latest feeds."""

    model_config = ConfigDict(extra="allow")

    symbol: str | None = Field(default=None, description="Ticker symbol.")
    published_date: str | None = Field(default=None, description="Publish time.")
    publisher: str | None = Field(default=None, description="Publisher.")
    title: str | None = Field(default=None, description="Headline.")
    image: str | None = Field(default=None, description="Image URL.")
    site: str | None = Field(default=None, description="Publisher site.")
    text: str | None = Field(default=None, description="Article text.")
    url: str | None = Field(default=None, description="Article URL.")


class FMPCachedSecCompanyData(Data):
    """Row from ``/stable/sec-filings-company-search/*``."""

    model_config = ConfigDict(extra="allow")

    symbol: str | None = Field(default=None, description="Ticker symbol.")
    name: str | None = Field(default=None, description="Registrant name.")
    cik: str | None = Field(default=None, description="SEC CIK (zero-padded).")
    sic_code: str | None = Field(default=None, description="SIC code.")
    industry_title: str | None = Field(default=None, description="SIC title.")
    business_address: str | None = Field(default=None, description="Address.")
    phone_number: str | None = Field(default=None, description="Phone number.")


class FMPCachedEmployeeCountData(Data):
    """Row from ``/stable/employee-count`` (the latest filings' counts)."""

    model_config = ConfigDict(extra="allow")

    symbol: str | None = Field(default=None, description="Ticker symbol.")
    cik: str | None = Field(default=None, description="SEC CIK (zero-padded).")
    acceptance_time: str | None = Field(default=None, description="SEC acceptance.")
    period_of_report: str | None = Field(default=None, description="Period end.")
    company_name: str | None = Field(default=None, description="Company name.")
    form_type: str | None = Field(default=None, description="SEC form.")
    filing_date: str | None = Field(default=None, description="Filing date.")
    employee_count: int | None = Field(default=None, description="Employees.")
    source: str | None = Field(default=None, description="Filing index URL.")


class FMPCachedFinancialReportsXlsxData(Data):
    """One 10-K workbook from ``/stable/financial-reports-xlsx``."""

    symbol: str = Field(description="Ticker symbol.")
    year: int = Field(description="Fiscal year.")
    period: str = Field(description="Fiscal period ('FY' or 'Q1'..'Q4').")
    file_name: str | None = Field(default=None, description="Download file name.")
    size_bytes: int = Field(description="Workbook size in bytes.")
    sha256: str = Field(description="SHA-256 of the workbook.")
    content_base64: str = Field(description="The .xlsx file, base64-encoded.")


# ---------------------------------------------------------------------------
# Fetchers - one class per endpoint: Fetcher[..., list[DataCls]] must be concrete.
# FMP's camelCase keys fill the snake_case fields through ``Data``'s own alias
# generator, so no per-endpoint alias map is needed.
# ---------------------------------------------------------------------------


class FMPCachedInsiderTradingLatestFetcher(
    Fetcher[_InsiderLatestQueryParams, list[FMPCachedInsiderTradeLatestData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/insider-trading/latest`` (#1307).

    Latest insider filings (feed).
    """

    _path = "insider-trading/latest"
    _data_cls = FMPCachedInsiderTradeLatestData
    _query_field = "unused"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _InsiderLatestQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _InsiderLatestQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _InsiderLatestQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedInsiderTradingLatestFetcher._fetch_query(
            query, credentials
        )

    @staticmethod
    def transform_data(
        query: _InsiderLatestQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedInsiderTradeLatestData]:
        """Map raw rows to typed data."""
        return FMPCachedInsiderTradingLatestFetcher._transform(data)


class FMPCachedInsiderTradingReportingNameFetcher(
    Fetcher[_NameQueryParams, list[FMPCachedInsiderReportingNameData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/insider-trading/reporting-name`` (#1307).

    Insider search by reporting name.
    """

    _path = "insider-trading/reporting-name"
    _data_cls = FMPCachedInsiderReportingNameData
    _query_field = "name"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _NameQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _NameQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _NameQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedInsiderTradingReportingNameFetcher._fetch_query(
            query, credentials
        )

    @staticmethod
    def transform_data(
        query: _NameQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedInsiderReportingNameData]:
        """Map raw rows to typed data."""
        return FMPCachedInsiderTradingReportingNameFetcher._transform(data)


class FMPCachedInsiderTradingTransactionTypesFetcher(
    Fetcher[_NoParams, list[FMPCachedInsiderTransactionTypeData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/insider-trading-transaction-type`` (#1307).

    Insider transaction-type codes.
    """

    _path = "insider-trading-transaction-type"
    _data_cls = FMPCachedInsiderTransactionTypeData
    _query_field = "unused"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _NoParams:
        """Coerce raw params dict into the typed query object."""
        return _NoParams(**params)

    @staticmethod
    async def aextract_data(
        query: _NoParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedInsiderTradingTransactionTypesFetcher._fetch_query(
            query, credentials
        )

    @staticmethod
    def transform_data(
        query: _NoParams, data: list, **kwargs: Any
    ) -> list[FMPCachedInsiderTransactionTypeData]:
        """Map raw rows to typed data."""
        return FMPCachedInsiderTradingTransactionTypesFetcher._transform(data)


class FMPCachedPressReleasesLatestFetcher(
    Fetcher[_NewsLatestQueryParams, list[FMPCachedNewsArticleData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/news/press-releases-latest`` (#1307).

    Latest press releases (feed).
    """

    _path = "news/press-releases-latest"
    _data_cls = FMPCachedNewsArticleData
    _query_field = "unused"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _NewsLatestQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _NewsLatestQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _NewsLatestQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedPressReleasesLatestFetcher._fetch_query(
            query, credentials
        )

    @staticmethod
    def transform_data(
        query: _NewsLatestQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedNewsArticleData]:
        """Map raw rows to typed data."""
        return FMPCachedPressReleasesLatestFetcher._transform(data)


class FMPCachedStockNewsLatestFetcher(
    Fetcher[_NewsLatestQueryParams, list[FMPCachedNewsArticleData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/news/stock-latest`` (#1307).

    Latest stock news (feed).
    """

    _path = "news/stock-latest"
    _data_cls = FMPCachedNewsArticleData
    _query_field = "unused"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _NewsLatestQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _NewsLatestQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _NewsLatestQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedStockNewsLatestFetcher._fetch_query(query, credentials)

    @staticmethod
    def transform_data(
        query: _NewsLatestQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedNewsArticleData]:
        """Map raw rows to typed data."""
        return FMPCachedStockNewsLatestFetcher._transform(data)


class FMPCachedSecCompanySearchCikFetcher(
    Fetcher[_CikQueryParams, list[FMPCachedSecCompanyData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/sec-filings-company-search/cik`` (#1307).

    SEC company search by CIK.
    """

    _path = "sec-filings-company-search/cik"
    _data_cls = FMPCachedSecCompanyData
    _query_field = "cik"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _CikQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _CikQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _CikQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedSecCompanySearchCikFetcher._fetch_query(
            query, credentials
        )

    @staticmethod
    def transform_data(
        query: _CikQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedSecCompanyData]:
        """Map raw rows to typed data."""
        return FMPCachedSecCompanySearchCikFetcher._transform(data)


class FMPCachedSecCompanySearchSymbolFetcher(
    Fetcher[_SymbolQueryParams, list[FMPCachedSecCompanyData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/sec-filings-company-search/symbol`` (#1307).

    SEC company search by symbol.
    """

    _path = "sec-filings-company-search/symbol"
    _data_cls = FMPCachedSecCompanyData
    _query_field = "symbol"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _SymbolQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _SymbolQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _SymbolQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedSecCompanySearchSymbolFetcher._fetch_query(
            query, credentials
        )

    @staticmethod
    def transform_data(
        query: _SymbolQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedSecCompanyData]:
        """Map raw rows to typed data."""
        return FMPCachedSecCompanySearchSymbolFetcher._transform(data)


class FMPCachedSecCompanySearchNameFetcher(
    Fetcher[_CompanyQueryParams, list[FMPCachedSecCompanyData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/sec-filings-company-search/name`` (#1307).

    SEC company search by name.
    """

    _path = "sec-filings-company-search/name"
    _data_cls = FMPCachedSecCompanyData
    _query_field = "company"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _CompanyQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _CompanyQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _CompanyQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedSecCompanySearchNameFetcher._fetch_query(
            query, credentials
        )

    @staticmethod
    def transform_data(
        query: _CompanyQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedSecCompanyData]:
        """Map raw rows to typed data."""
        return FMPCachedSecCompanySearchNameFetcher._transform(data)


class FMPCachedHouseTradesByNameFetcher(
    Fetcher[_NameQueryParams, list[FMPCachedGenericRowData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/house-trades-by-name`` (#1307).

    House trades by member name.
    """

    _path = "house-trades-by-name"
    _data_cls = FMPCachedGenericRowData
    _query_field = "name"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _NameQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _NameQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _NameQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedHouseTradesByNameFetcher._fetch_query(query, credentials)

    @staticmethod
    def transform_data(
        query: _NameQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedGenericRowData]:
        """Map raw rows to typed data."""
        return FMPCachedHouseTradesByNameFetcher._transform(data)


class FMPCachedSenateTradesByNameFetcher(
    Fetcher[_NameQueryParams, list[FMPCachedGenericRowData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/senate-trades-by-name`` (#1307).

    Senate trades by member name.
    """

    _path = "senate-trades-by-name"
    _data_cls = FMPCachedGenericRowData
    _query_field = "name"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _NameQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _NameQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _NameQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedSenateTradesByNameFetcher._fetch_query(query, credentials)

    @staticmethod
    def transform_data(
        query: _NameQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedGenericRowData]:
        """Map raw rows to typed data."""
        return FMPCachedSenateTradesByNameFetcher._transform(data)


class FMPCachedEmployeeCountFetcher(
    Fetcher[_SymbolLimitQueryParams, list[FMPCachedEmployeeCountData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/employee-count`` (#1307).

    Employee count from the latest filings.
    """

    _path = "employee-count"
    _data_cls = FMPCachedEmployeeCountData
    _query_field = "symbol"

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _SymbolLimitQueryParams:
        """Coerce raw params dict into the typed query object."""
        return _SymbolLimitQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _SymbolLimitQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Live pass-through fetch; the raw answer is stored."""
        return await FMPCachedEmployeeCountFetcher._fetch_query(query, credentials)

    @staticmethod
    def transform_data(
        query: _SymbolLimitQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedEmployeeCountData]:
        """Map raw rows to typed data."""
        return FMPCachedEmployeeCountFetcher._transform(data)


class FMPCachedFinancialReportsXlsxFetcher(
    Fetcher[_SymbolYearPeriodQueryParams, list[FMPCachedFinancialReportsXlsxData]],
    _SearchFetcherBase,
):
    """Cached fetcher for ``/stable/financial-reports-xlsx`` (#1307).

    FMP answers with an XLSX download (``Content-Disposition`` attachment), not
    JSON. The fetcher returns one row with the workbook as base64 and keeps the
    exact bytes in the raw store as an immutable document: a filed 10-K does
    not change.
    """

    _path = "financial-reports-xlsx"
    _data_cls = FMPCachedFinancialReportsXlsxData

    @staticmethod
    def transform_query(params: dict[str, Any]) -> _SymbolYearPeriodQueryParams:
        """Coerce raw params dict into the typed symbol/year/period query."""
        return _SymbolYearPeriodQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: _SymbolYearPeriodQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict]:
        """Download the workbook; raise when FMP answers anything else."""
        import httpx

        from openbb_fmp_cached.models.available_directories import _resolve_api_key
        from openbb_fmp_cached.models.search_endpoints import _FMP_STABLE_BASE
        from openbb_fmp_cached.utils.security import raise_for_status_redacted

        sent: dict[str, Any] = {
            "symbol": query.symbol,
            "year": query.year,
            "period": query.period,
        }
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.get(
                f"{_FMP_STABLE_BASE}/{FMPCachedFinancialReportsXlsxFetcher._path}",
                params={**sent, "apikey": _resolve_api_key(credentials)},
            )
        raise_for_status_redacted(resp)
        workbook = resp.content
        if not workbook.startswith(_XLSX_MAGIC):
            raise RuntimeError(
                f"{FMPCachedFinancialReportsXlsxFetcher._path}: FMP answer is not an XLSX workbook "
                f"({len(workbook)} bytes, starts {workbook[:60]!r})"
            )
        match = re.search(
            r'filename\s*=\s*"?([^";]+)', resp.headers.get("content-disposition", "")
        )
        row = {
            "symbol": query.symbol,
            "year": query.year,
            "period": query.period,
            "file_name": match.group(1).strip() if match else None,
            "size_bytes": len(workbook),
            "sha256": hashlib.sha256(workbook).hexdigest(),
            "content_base64": base64.b64encode(workbook).decode("ascii"),
        }
        await FMPCachedFinancialReportsXlsxFetcher._store_answer(sent, [row], workbook)
        return [row]

    @staticmethod
    def transform_data(
        query: _SymbolYearPeriodQueryParams, data: list, **kwargs: Any
    ) -> list[FMPCachedFinancialReportsXlsxData]:
        """Map the workbook row to typed data."""
        return [FMPCachedFinancialReportsXlsxData.model_validate(row) for row in data]
