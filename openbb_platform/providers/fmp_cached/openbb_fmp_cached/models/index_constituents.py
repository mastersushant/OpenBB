"""Cached index_constituents model for FMP with MySQL persistence.

This module provides database-cached access to index constituents data (S&P 500,
Dow Jones, NASDAQ) from FMP. Data is stored in the `sp500_constituents` table.
The table is created if it doesn't exist, but the database is NOT created
(relies on existing database configured in user_settings.json).

Features:
    - Creates sp500_constituents table if needed (no database creation)
    - Reads from sp500_constituents table in MySQL
    - Configurable cache TTL (default: 7 days for constituent lists)
    - Supports sp500, dowjones, nasdaq indices; iwm / acwi via ETF holdings (#186)
    - Historical additions/removals support
    - Falls back to direct FMP API call on DB errors
    - populate_cache() for seeding from API or another database
    - get_cache_stats() for table statistics

Usage (provider):
    obb.index.constituents(symbol="sp500", provider="fmp_cached")

Usage (standalone):
    from openbb_fmp_cached.models.index_constituents import populate_cache, get_cache_stats
    populate_cache(source="api")          # seed from FMP API
    populate_cache(source="copy",         # copy from another database
                   source_database="fmp_cache")
    stats = get_cache_stats()             # get row counts / sector breakdown
"""

# Pre-existing pylint suppressions surfaced by CI (#909) — these patterns
# are used throughout fmp_cached and are out of scope for this hygiene PR.
# pylint: disable=import-outside-toplevel  # lazy imports for optional deps
# pylint: disable=logging-fstring-interpolation  # f-strings in log calls
# pylint: disable=unused-argument  # signature-required unused params
# pylint: disable=broad-exception-caught  # per-source failure isolation
# pylint: disable=too-many-lines,too-many-locals,too-many-branches  # legacy
# pylint: disable=too-many-statements,too-many-return-statements
# pylint: disable=too-many-nested-blocks,too-many-arguments,too-many-positional-arguments

import json
import logging
import os
import re
from datetime import (
    date as dateType,
    datetime,
    timedelta,
)
from typing import Any, Literal

import pymysql  # type: ignore[import-untyped]
import pymysql.cursors  # type: ignore[import-untyped]
import requests
from dateutil import parser
from openbb_core.provider.abstract.fetcher import Fetcher
from openbb_core.provider.standard_models.index_constituents import (
    IndexConstituentsData,
    IndexConstituentsQueryParams,
)
from openbb_core.provider.utils.descriptions import DATA_DESCRIPTIONS
from pydantic import Field, field_validator

from openbb_fmp_cached.utils.database import execute_many, execute_query, init_database

logger = logging.getLogger(__name__)

# Cache TTL: how many days before we re-fetch constituent data from the API
CACHE_TTL_DAYS = 7


# ---------------------------------------------------------------------------
# Query Params
# ---------------------------------------------------------------------------


class FMPCachedIndexConstituentsQueryParams(IndexConstituentsQueryParams):
    """FMP Cached Index Constituents Query Parameters.

    Source: https://site.financialmodelingprep.com/developer/docs#sp-500
    """

    symbol: Literal["dowjones", "sp500", "nasdaq", "iwm", "acwi"] = Field(
        default="sp500",
        description=(
            "Index to retrieve. 'iwm' (Russell 2000) and 'acwi' (MSCI ACWI) "
            "have no FMP constituents endpoint and are sourced from the "
            "holdings of the IWM / ACWI ETFs (#186)."
        ),
    )
    historical: bool = Field(
        default=False,
        description="Flag to retrieve historical removals and additions.",
    )


# ---------------------------------------------------------------------------
# Data Model
# ---------------------------------------------------------------------------


class FMPCachedIndexConstituentsData(IndexConstituentsData):
    """FMP Cached Index Constituents Data."""

    __alias_dict__ = {
        "headquarter": "headQuarter",
        "date_added": "dateFirstAdded",
        "industry": "subSector",
        "name": "addedSecurity",
        "removed_symbol": "removedTicker",
        "removed_name": "removedSecurity",
    }

    sector: str | None = Field(
        default=None,
        description="Sector classification for the constituent company in the index.",
    )
    industry: str | None = Field(
        default=None,
        description="Industry classification for the constituent company in the index.",
    )
    headquarter: str | None = Field(
        default=None,
        description="Location of the company's headquarters.",
    )
    date_added: dateType | str | None = Field(
        default=None,
        description="Date the constituent company was added to the index.",
    )
    cik: str | None = Field(
        description=DATA_DESCRIPTIONS.get("cik", ""),
        default=None,
        coerce_numbers_to_str=True,
    )
    founded: dateType | str | None = Field(
        default=None,
        description="When the company was founded.",
    )
    weight: float | None = Field(
        default=None,
        description=(
            "Portfolio weight in percent (0-100); only set for ETF-sourced "
            "indices (iwm, acwi)."
        ),
    )
    removed_symbol: str | None = Field(
        default=None,
        description="Symbol of the company removed from the index.",
    )
    removed_name: str | None = Field(
        default=None,
        description="Name of the company removed from the index.",
    )
    reason: str | None = Field(
        default=None,
        description="Reason for the removal from the index.",
    )
    date: dateType | None = Field(
        default=None,
        description="Date of the historical constituent data.",
    )

    @field_validator("date_added", "founded", "date", mode="before", check_fields=False)
    @classmethod
    def _parse_date(cls, v):
        """Parse date fields flexibly."""
        if not v:
            return None
        try:
            return datetime.fromisoformat(str(v)).date()
        except (ValueError, TypeError):
            try:
                return parser.parse(str(v)).date()
            except Exception:
                return str(v)

    @field_validator(
        "removed_symbol", "removed_name", "reason", mode="before", check_fields=False
    )
    @classmethod
    def _clean_empty_strings(cls, v):
        """Clean empty string values."""
        if not v or v in ("''", "", "None"):
            return None
        return v


# ---------------------------------------------------------------------------
# Table DDL & DML
# ---------------------------------------------------------------------------

TABLE_NAME = "sp500_constituents"

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sp500_constituents (
    id INT AUTO_INCREMENT PRIMARY KEY,
    symbol VARCHAR(10) NOT NULL,
    security VARCHAR(200) NOT NULL,
    gics_sector VARCHAR(100) DEFAULT NULL,
    gics_sub_industry VARCHAR(150) DEFAULT NULL,
    headquarters_location VARCHAR(200) DEFAULT NULL,
    date_added DATE DEFAULT NULL,
    cik VARCHAR(10) DEFAULT NULL,
    founded VARCHAR(50) DEFAULT NULL,
    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    is_active TINYINT(1) DEFAULT 1,
    UNIQUE KEY uq_symbol (symbol),
    KEY idx_sector (gics_sector),
    KEY idx_active (is_active),
    KEY idx_fetched (fetched_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

INSERT_SQL = """
INSERT INTO sp500_constituents
    (symbol, security, gics_sector, gics_sub_industry,
     headquarters_location, date_added, cik, founded, fetched_at, is_active)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
    security = VALUES(security),
    gics_sector = VALUES(gics_sector),
    gics_sub_industry = VALUES(gics_sub_industry),
    headquarters_location = VALUES(headquarters_location),
    date_added = VALUES(date_added),
    cik = VALUES(cik),
    founded = VALUES(founded),
    updated_at = CURRENT_TIMESTAMP,
    is_active = VALUES(is_active)
"""


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def _ensure_table():
    """Create the sp500_constituents table if it doesn't exist."""
    try:
        execute_query(CREATE_TABLE_SQL)
    except Exception as e:
        logger.warning(f"Could not ensure sp500_constituents table: {e}")


def _cache_is_fresh(index_name: str) -> bool:
    """Check whether cached data for the given index is still within TTL."""
    query = """
    SELECT MAX(fetched_at) AS last_fetch
    FROM sp500_constituents
    WHERE is_active = 1
    """
    try:
        rows = execute_query(query)
        if rows and rows[0].get("last_fetch"):
            last_fetch = rows[0]["last_fetch"]
            age = datetime.now() - last_fetch
            if age < timedelta(days=CACHE_TTL_DAYS):
                logger.info(
                    f"Cache HIT for {index_name} constituents "
                    f"(age={age.days}d, TTL={CACHE_TTL_DAYS}d)"
                )
                return True
            logger.info(
                f"Cache STALE for {index_name} constituents "
                f"(age={age.days}d, TTL={CACHE_TTL_DAYS}d)"
            )
        else:
            logger.info(f"Cache MISS for {index_name} constituents (no data)")
    except Exception as e:
        logger.warning(f"Cache freshness check failed: {e}")
    return False


def _read_from_cache(index_name: str) -> list[dict[str, Any]]:
    """Read constituents from the existing sp500_constituents table."""
    query = """
    SELECT symbol, security, gics_sector, gics_sub_industry,
           headquarters_location, date_added, cik, founded
    FROM sp500_constituents
    WHERE is_active = 1
    ORDER BY symbol
    """
    rows = execute_query(query)
    results = []
    for row in rows:
        results.append(
            {
                "symbol": row["symbol"],
                "name": row["security"],
                "sector": row.get("gics_sector"),
                "subSector": row.get("gics_sub_industry"),
                "headQuarter": row.get("headquarters_location"),
                "dateFirstAdded": (
                    row["date_added"].strftime("%Y-%m-%d")
                    if row.get("date_added")
                    else None
                ),
                "cik": row.get("cik"),
                "founded": row.get("founded"),
            }
        )
    return results


def _store_in_cache(index_name: str, api_data: list[dict[str, Any]]) -> None:
    """Store API response in the existing sp500_constituents table."""
    if not api_data:
        return

    batch = []
    now = datetime.now()
    for d in api_data:
        date_added = _safe_parse_date(d.get("dateFirstAdded") or d.get("date_added"))
        batch.append(
            (
                d.get("symbol", ""),
                d.get("name") or d.get("companyName") or d.get("addedSecurity", ""),
                d.get("sector"),
                d.get("subSector") or d.get("industry"),
                d.get("headQuarter") or d.get("headquarter"),
                date_added,
                str(d["cik"]) if d.get("cik") else None,
                d.get("founded"),
                now,
                1,  # is_active
            )
        )

    try:
        rows_affected = execute_many(INSERT_SQL, batch)
        logger.info(f"Stored {rows_affected} constituents for {index_name} in cache")
    except Exception as e:
        logger.warning(f"Failed to store {index_name} constituents in cache: {e}")


def _safe_parse_date(val) -> dateType | None:
    """Parse a date value safely, returning None on failure."""
    if not val:
        return None
    try:
        if isinstance(val, dateType):
            return val
        return parser.parse(str(val)).date()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Public API: populate_cache / get_cache_stats
# ---------------------------------------------------------------------------


def _get_db_config() -> dict[str, Any]:
    """Read MySQL connection config from OpenBB user_settings.json or env vars.

    User and password have no hardcoded defaults; they must be supplied via
    ``user_settings.json`` (``mysql_user``/``mysql_password``) or the
    ``DB_USER``/``DB_PASSWORD`` environment variables. Raises ``ValueError``
    when missing rather than falling back to a committed credential pair.
    """
    settings_path = os.path.expanduser("~/.openbb_platform/user_settings.json")
    host, port = "localhost", 3306
    user = os.getenv("DB_USER")
    password = os.getenv("DB_PASSWORD")

    # bd-gv1e: narrow the try scope to I/O + JSON parse ONLY. Shape errors
    # (wrong-type credentials block) and value errors (non-int port) MUST
    # surface as their real exceptions so operators can debug the misconfig
    # — pre-fix ``except Exception: pass`` masked them behind a generic
    # "Missing MySQL credential(s)" downstream error.
    settings: dict[str, Any] | None = None
    if os.path.exists(settings_path):
        try:
            with open(settings_path, encoding="utf-8-sig") as f:
                settings = json.load(f)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            # File/parse errors legitimately warrant env-var fallback with
            # a WARNING log for operator visibility (security angle:
            # PermissionError from tampering must NOT be silent).
            logger.warning(
                "Failed to read %s: %s. Falling back to env vars.",
                settings_path,
                exc,
            )
            settings = None

    if isinstance(settings, dict):
        creds = settings.get("credentials", {})
        if not isinstance(creds, dict):
            # Shape drift — surface it loudly, do NOT silently fall back.
            raise TypeError(
                f"{settings_path}: 'credentials' must be a JSON object, "
                f"got {type(creds).__name__}"
            )
        host = creds.get("mysql_host", host)
        raw_port = creds.get("mysql_port", port)
        try:
            port = int(raw_port) if raw_port is not None else port
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{settings_path}: 'mysql_port' must be an integer, "
                f"got {raw_port!r}: {exc}"
            ) from exc
        user = creds.get("mysql_user", user)
        password = creds.get("mysql_password", password)

    missing = [n for n, v in (("user", user), ("password", password)) if not v]
    if missing:
        raise ValueError(
            "Missing MySQL credential(s): "
            f"{', '.join(missing)}. Configure 'mysql_user'/'mysql_password' in "
            "~/.openbb_platform/user_settings.json or set DB_USER/DB_PASSWORD. "
            "No default credentials are provided."
        )
    return {"host": host, "port": port, "user": user, "password": password}


def _get_api_key() -> str:
    """Resolve FMP API key from .env or user_settings.json."""
    # Try environment first (covers .env via dotenv)
    api_key = os.getenv("FMP_API_KEY") or os.getenv("FMP_CACHED_API_KEY")
    if api_key:
        return api_key

    settings_path = os.path.expanduser("~/.openbb_platform/user_settings.json")

    # bd-gv1e: narrow try scope to I/O + JSON parse only (see _get_db_config).
    settings: dict[str, Any] | None = None
    if os.path.exists(settings_path):
        try:
            with open(settings_path, encoding="utf-8-sig") as f:
                settings = json.load(f)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning(
                "Failed to read %s: %s. Falling back to empty API key.",
                settings_path,
                exc,
            )
            settings = None

    if isinstance(settings, dict):
        creds = settings.get("credentials", {})
        if not isinstance(creds, dict):
            raise TypeError(
                f"{settings_path}: 'credentials' must be a JSON object, "
                f"got {type(creds).__name__}"
            )
        return creds.get("fmp_api_key") or creds.get("fmp_cached_api_key", "")
    return ""


def _get_raw_connection(database: str) -> "pymysql.Connection":
    """Get a raw pymysql connection to a specific database."""
    cfg = _get_db_config()
    return pymysql.connect(
        host=cfg["host"],
        port=cfg["port"],
        user=cfg["user"],
        password=cfg["password"],
        database=database,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def _fetch_from_api_sync() -> list[dict[str, Any]]:
    """Fetch S&P 500 constituents from FMP API (synchronous)."""
    api_key = _get_api_key()
    if not api_key:
        raise ValueError("No FMP API key found in environment or user_settings.json")

    url = "https://financialmodelingprep.com/stable/sp500-constituent/"
    logger.info("Fetching S&P 500 constituents from FMP API")
    # apikey via params= keeps it out of URL strings that could land in
    # HTTPError.url, tracebacks, or proxy access logs (bd-6641 / bd-ygtq).
    response = requests.get(url, params={"apikey": api_key}, timeout=30)
    # ``requests`` merges ``params=`` into PreparedRequest.url pre-send, so
    # ``response.url`` contains the plaintext key. Use the shared redaction
    # wrapper to rewrite it before ``raise_for_status()`` fires — otherwise
    # any 4xx/5xx propagates a requests.HTTPError with the apikey in its
    # message all the way up to the CLI caller / logs.
    from openbb_fmp_cached.utils.security import raise_for_status_redacted

    raise_for_status_redacted(response)
    data = response.json()

    if isinstance(data, dict) and data.get("Error Message"):
        raise RuntimeError(f"FMP API error: {data['Error Message']}")

    if not isinstance(data, list):
        raise RuntimeError(f"Unexpected API response type: {type(data)}")

    logger.info(f"Received {len(data)} constituents from FMP API")
    return data


def _copy_from_source_db(source_database: str) -> list[dict[str, Any]]:
    """Read sp500_constituents rows from another MySQL database."""
    logger.info(f"Copying from {source_database}.sp500_constituents")
    conn = _get_raw_connection(source_database)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM sp500_constituents WHERE is_active = 1 ORDER BY symbol"
            )
            rows: list[dict[str, Any]] = list(cur.fetchall())  # type: ignore[arg-type]
        logger.info(f"Read {len(rows)} rows from {source_database}")
        return rows
    finally:
        conn.close()


def populate_cache(
    source: str = "api",
    source_database: str = "fmp_cache",
    target_database: str | None = None,
) -> dict[str, Any]:
    """Populate the sp500_constituents table from API or another database.

    This is the authoritative entry point for seeding / refreshing the
    sp500_constituents cache.  It ensures the table exists, fetches data
    from the chosen source, upserts, and returns a stats dict.

    Args:
        source: "api" to fetch from FMP, "copy" to copy from source_database.
        source_database: Database to copy from when source="copy" (default: "fmp_cache").
        target_database: Override the target database name.  If None, uses the
                         database configured in DatabaseConfig (respects
                         FMP_CACHE_TEST_MODE).

    Returns:
        dict with keys: total_rows, sectors, top_sectors, source, database
    """
    # Ensure table in target DB via the provider's own database layer
    init_database(auto_create=False)
    _ensure_table()

    # Resolve target database name
    if target_database is None:
        from openbb_fmp_cached.utils.database import DatabaseConfig

        target_database = DatabaseConfig().config["database"]

    if target_database is None:  # guaranteed by DatabaseConfig fallback
        raise RuntimeError("fmp_cached database name is not configured")
    conn = _get_raw_connection(target_database)
    cur = conn.cursor()

    try:
        # Fetch data from chosen source
        if source == "copy":
            rows = _copy_from_source_db(source_database)
            batch = [
                (
                    row["symbol"],
                    row["security"],
                    row.get("gics_sector"),
                    row.get("gics_sub_industry"),
                    row.get("headquarters_location"),
                    row.get("date_added"),
                    row.get("cik"),
                    row.get("founded"),
                    row.get("fetched_at", datetime.now()),
                    row.get("is_active", 1),
                )
                for row in rows
            ]
        elif source == "api":
            api_data = _fetch_from_api_sync()
            batch = [
                (
                    d.get("symbol", ""),
                    d.get("name") or d.get("companyName", ""),
                    d.get("sector"),
                    d.get("subSector") or d.get("industry"),
                    d.get("headQuarter") or d.get("headquarter"),
                    _safe_parse_date(d.get("dateFirstAdded") or d.get("date_added")),
                    str(d["cik"]) if d.get("cik") else None,
                    d.get("founded"),
                    datetime.now(),
                    1,
                )
                for d in api_data
                if d.get("symbol")
            ]
        else:
            raise ValueError(f"Unknown source: {source!r}  (use 'api' or 'copy')")

        # Upsert
        logger.info(f"Upserting {len(batch)} rows into {target_database}.{TABLE_NAME}")
        cur.executemany(INSERT_SQL, batch)
        conn.commit()

        # Return stats
        return get_cache_stats(target_database)

    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def get_cache_stats(database: str | None = None) -> dict[str, Any]:
    """Return statistics about the sp500_constituents table.

    Args:
        database: Database name to query.  Defaults to configured database.

    Returns:
        dict with keys: total_rows, sectors, top_sectors, database
    """
    if database is None:
        from openbb_fmp_cached.utils.database import DatabaseConfig

        database = DatabaseConfig().config["database"]

    if database is None:  # guaranteed by DatabaseConfig fallback
        raise RuntimeError("fmp_cached database name is not configured")
    conn = _get_raw_connection(database)
    cur = conn.cursor()
    try:
        cur.execute("SELECT COUNT(*) AS cnt FROM sp500_constituents")
        row = cur.fetchone()
        total_rows = row["cnt"] if row else 0  # type: ignore[index]

        cur.execute("SELECT COUNT(DISTINCT gics_sector) AS cnt FROM sp500_constituents")
        row = cur.fetchone()
        sectors = row["cnt"] if row else 0  # type: ignore[index]

        cur.execute(
            "SELECT gics_sector, COUNT(*) AS cnt FROM sp500_constituents "
            "WHERE is_active = 1 GROUP BY gics_sector ORDER BY cnt DESC LIMIT 5"
        )
        top_sectors = cur.fetchall()

        return {
            "database": database,
            "total_rows": total_rows,
            "sectors": sectors,
            "top_sectors": top_sectors,
        }
    finally:
        cur.close()
        conn.close()


# ---------------------------------------------------------------------------
# FMP API direct fetch (no dependency on openbb_fmp provider)
# ---------------------------------------------------------------------------


async def _fetch_from_fmp_api(
    query: FMPCachedIndexConstituentsQueryParams,
    credentials: dict[str, str] | None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Fetch index constituents directly from FMP API."""
    from openbb_core.provider.utils.helpers import amake_request

    api_key = credentials.get("fmp_api_key") if credentials else ""
    if not api_key:
        raise ValueError("No FMP API key provided")

    base_url = "https://financialmodelingprep.com/stable"
    historical = "historical-" if query.historical else ""
    url = f"{base_url}/{historical}{query.symbol}-constituent/"

    logger.info(f"Fetching {query.symbol} constituents from FMP API")

    async def _callback(response, _):
        if response.status != 200:
            msg = await response.text()
            raise RuntimeError(f"FMP API error {response.status}: {msg}")
        return await response.json()

    # apikey via params= keeps it out of URL strings that could land in
    # tracebacks or proxy access logs (bd-6641 / bd-ygtq).
    data = await amake_request(
        url, response_callback=_callback, params={"apikey": api_key}, **kwargs
    )

    if isinstance(data, dict) and data.get("Error Message"):
        raise RuntimeError(f"FMP API error: {data['Error Message']}")

    if not isinstance(data, list):
        # bd-wwvk: raise on any non-list, non-error-message response.
        # Pre-fix returned [] silently, which downstream looked identical
        # to "index has no members" — indistinguishable from a real API
        # malfunction (rate-limit dict, HTML error page, None). Matches
        # the sibling sync helper's behavior at
        # ``_fetch_from_fmp_api_sync`` (line ~420). Naming ``type(data)``
        # in the message so operators debugging "why is my index empty?"
        # can trace what shape came back from FMP.
        raise RuntimeError(f"Unexpected API response type: {type(data)}")

    return data


# ---------------------------------------------------------------------------
# Fetcher
# ---------------------------------------------------------------------------


# Indices FMP has no constituents endpoint for; map to the proxy ETF whose
# holdings (durable ``etf_holdings`` store, per-ETF key) define the index.
ETF_PROXY_INDICES = {"iwm": "IWM", "acwi": "ACWI"}


# N-PORT ``assetCat`` codes that are equities (common, preferred).
_EQUITY_ASSET_CATEGORIES = {"EC", "EP"}
_US_TICKER_RE = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_CUSIP_RE = re.compile(r"^(?=.*[0-9])[A-Z0-9]{8}[0-9]$")
_CURRENCY_CODES = {
    "USD", "EUR", "GBP", "JPY", "CAD", "AUD", "CHF", "HKD", "CNY", "SEK",
    "NOK", "DKK", "NZD", "SGD", "KRW", "INR", "BRL", "MXN", "ZAR", "TWD",
}  # fmt: skip
_NON_EQUITY_NAME_RE = re.compile(
    r"\b(CASH|FUTURES?|CURRENCY|FORWARD|SWAP)\b", re.IGNORECASE
)


def _classify_holding(h: dict[str, Any]) -> str:
    """Return ``equity``, ``non_equity``, ``unmapped`` or ``skip`` for a holding.

    The holdings tiers fill a missing ticker with the CUSIP or ISIN, so a
    present ``symbol`` is not proof of a listed equity. ``asset_category``
    (N-PORT) decides when the tier supplies it; otherwise the symbol shape does.
    ISIN/CUSIP/bare local codes have no FMP mapping helper here and are
    reported as ``unmapped`` rather than emitted as constituents.
    """
    sym = str(h.get("symbol") or "").strip().upper()
    if not sym:
        return "skip"
    cat = str(h.get("asset_category") or "").strip().upper()
    if cat and cat not in _EQUITY_ASSET_CATEGORIES:
        return "non_equity"
    if not cat and (
        sym in _CURRENCY_CODES or _NON_EQUITY_NAME_RE.search(str(h.get("name") or ""))
    ):
        return "non_equity"
    keys = {str(h.get(k) or "").strip().upper() for k in ("cusip", "isin")}
    if sym in keys or _ISIN_RE.match(sym) or _CUSIP_RE.match(sym):
        return "unmapped"
    if not _US_TICKER_RE.match(sym):
        return "unmapped" if cat else "non_equity"
    return "equity"


async def _fetch_from_etf_holdings(
    query: FMPCachedIndexConstituentsQueryParams,
    credentials: dict[str, str] | None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Source iwm/acwi constituents from the proxy ETF's holdings (#186)."""
    from openbb_fmp.models.etf_holdings import (
        FMPEtfHoldingsQueryParams,
    )

    from openbb_fmp_cached.models.etf_holdings import FMPCachedEtfHoldingsFetcher

    etf = ETF_PROXY_INDICES[query.symbol]
    holdings = await FMPCachedEtfHoldingsFetcher.aextract_data(
        FMPEtfHoldingsQueryParams(symbol=etf), credentials, **kwargs
    )
    holdings = list(holdings or [])
    out: list[dict[str, Any]] = []
    non_equity = unmapped = 0
    for h in holdings:
        kind = _classify_holding(h)
        if kind == "equity":
            out.append(
                {
                    "symbol": str(h["symbol"]).strip().upper(),
                    "name": h.get("name"),
                    "weight": h.get("weight"),
                }
            )
        elif kind == "non_equity":
            non_equity += 1
        elif kind == "unmapped":
            unmapped += 1
    if not holdings:
        logger.warning(
            "index_constituents %s: %s holdings came back empty from every tier",
            query.symbol,
            etf,
        )
    elif not out:
        logger.warning(
            "index_constituents %s: dropped all %d %s holdings (no symbol)",
            query.symbol,
            len(holdings),
            etf,
        )
    if non_equity or unmapped:
        logger.warning(
            "index_constituents %s: %d non-US/unmapped holdings excluded "
            "(ISIN/CUSIP/local-code keyed, no FMP symbol mapping) and %d "
            "non-equity lines excluded (cash, futures, FX) from %s",
            query.symbol,
            unmapped,
            non_equity,
            etf,
        )
    return out


class FMPCachedIndexConstituentsFetcher(
    Fetcher[
        FMPCachedIndexConstituentsQueryParams,
        list[FMPCachedIndexConstituentsData],
    ]
):
    """FMP Cached Index Constituents Fetcher with MySQL persistence."""

    @staticmethod
    def transform_query(
        params: dict[str, Any],
    ) -> FMPCachedIndexConstituentsQueryParams:
        """Transform the query params."""
        return FMPCachedIndexConstituentsQueryParams(**params)

    @staticmethod
    async def aextract_data(
        query: FMPCachedIndexConstituentsQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Extract index constituents with database caching."""

        # Fix credential mapping: fmp_cached_api_key -> fmp_api_key
        if credentials and "fmp_cached_api_key" in credentials:
            fmp_credentials = {"fmp_api_key": credentials["fmp_cached_api_key"]}
        else:
            fmp_credentials = credentials  # type: ignore[assignment]

        if query.symbol in ETF_PROXY_INDICES:
            if query.historical:
                raise ValueError(
                    "history not available for ETF-derived indexes "
                    f"(#186 follow-up); '{query.symbol}' is sourced from ETF holdings"
                )
            return await _fetch_from_etf_holdings(query, credentials, **kwargs)

        # Historical queries always go to API (not cached)
        if query.historical:
            logger.info("Historical query - bypassing cache")
            return await _fetch_from_fmp_api(query, fmp_credentials, **kwargs)

        # Initialize database connection (do NOT create database, only tables)
        try:
            init_database(auto_create=False)
            _ensure_table()
        except Exception as e:
            logger.warning(f"Database init failed, falling back to API: {e}")
            return await _fetch_from_fmp_api(query, fmp_credentials, **kwargs)

        index_name = query.symbol  # "sp500", "dowjones", "nasdaq"

        # Check cache freshness
        if _cache_is_fresh(index_name):
            cached = _read_from_cache(index_name)
            if cached:
                logger.info(
                    f"Returning {len(cached)} cached constituents for {index_name}"
                )
                return cached

        # Cache miss or stale - fetch from API
        try:
            api_data = await _fetch_from_fmp_api(query, fmp_credentials, **kwargs)
            if api_data:
                _store_in_cache(index_name, api_data)
                logger.info(
                    f"Fetched and cached {len(api_data)} constituents for {index_name}"
                )
            return api_data
        except Exception as e:
            logger.warning(f"API fetch failed for {index_name}: {e}")
            # Try serving stale cache as fallback
            cached = _read_from_cache(index_name)
            if cached:
                logger.info(
                    f"Serving stale cache ({len(cached)} rows) for {index_name}"
                )
                return cached
            raise

    @staticmethod
    def transform_data(
        query: FMPCachedIndexConstituentsQueryParams,
        data: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[FMPCachedIndexConstituentsData]:
        """Transform raw data into FMPCachedIndexConstituentsData objects."""
        return [FMPCachedIndexConstituentsData.model_validate(d) for d in data]
