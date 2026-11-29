"""Raw response store for the pass-through fetchers (#1306).

Every successful pass-through fetch (``_SearchFetcherBase._fetch``) keeps the raw
FMP JSON in the tables the fmp_cached MCP server uses, with the same request
key and the same retention classes (#1300, plan section 4.2), so a response
fetched through an OpenBB command is a store hit for the MCP server and the
other way round:

``fmp_mcp_document``    kept forever (``revisable``, ``reference``, ``series``,
                        ``immutable-doc``); ``refresh_after`` only says when the
                        MCP server should fetch a newer copy, never when to delete
``fmp_mcp_feed_item``   every news article, filing or trade of a ``feed``
                        endpoint, kept forever
``fmp_mcp_ephemeral``   short-lived answers (quotes, snapshots, feed listings):
                        the only prunable table

The fetchers stay live pass-through: this module only writes. A write failure
is logged (without driver text, which can carry credentials) and never loses
the answer that was already fetched.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import datetime as dt
import gzip
import hashlib
import json
import logging
import queue
import threading
import time
from collections.abc import Mapping
from typing import Any, Protocol

logger = logging.getLogger(__name__)

DOCUMENT_TABLE = "fmp_mcp_document"
EPHEMERAL_TABLE = "fmp_mcp_ephemeral"
FEED_ITEM_TABLE = "fmp_mcp_feed_item"

#: Seconds without a write attempt after the database proved unreachable
#: (the MCP server backs off the same way).
STORE_RETRY_S = 60
#: Connect timeout of the best-effort store writes (the driver default is 10 s).
WRITE_CONNECT_TIMEOUT_S = 2.0
#: Socket read/write timeout of those connections.
WRITE_IO_TIMEOUT_S = 5.0
#: Writes waiting for the store thread; beyond this they are dropped.
MAX_PENDING_WRITES = 64
#: Back-off after the store tables could not be created (no CREATE privilege,
#: table missing): an operator has to act, so do not retry every request.
TABLES_RETRY_S = 600
#: MySQL client/server codes that mean "cannot reach the server".
_UNREACHABLE_CODES = {1040, 1045, 1049, 2002, 2003, 2005, 2006, 2013, 2055}
_ERROR_KEYS = ("Error Message", "error")
_UNREACHABLE_NAMES = {"OperationalError", "InterfaceError", "PoolError"}

#: Largest body that is stored (same cap as the MCP server).
MAX_STORED_BODY_BYTES = 32 * 1024 * 1024

#: Seconds before the MCP server asks FMP again for a kept document.
REVISABLE_REFRESH_S = 86400
REFERENCE_REFRESH_S = 86400
#: TTL of ``ephemeral`` rows and of feed listings.
EPHEMERAL_DEFAULT_TTL_S = 900
FEED_LISTING_TTL_S = 600
#: Per path-prefix TTL of ephemeral rows (same table as the MCP policy).
_EPHEMERAL_TTL_S = (
    ("quote", 60),
    ("aftermarket", 60),
    ("batch-", 60),
    ("sector-", 300),
    ("industry-", 300),
)

_COLUMNS = (
    "cache_key",
    "tool",
    "endpoint",
    "path",
    "query_json",
    "retention",
    "status",
    "body",
    "fetched_at",
)

#: FMP path (without ``/stable/``) -> (hosted tool, hosted endpoint, retention).
#: Copied from the MCP ``endpoint_map.json`` (a test compares the two); the four
#: senate paths are not hosted endpoints and are kept as ``revisable``.
ENDPOINTS: dict[str, tuple[str, str, str]] = {
    "acquisition-of-beneficial-ownership": (
        "insiderTrades",
        "acquisition-ownership",
        "revisable",
    ),
    "actively-trading-list": ("directory", "actively-trading-list", "ephemeral"),
    "all-exchange-market-hours": (
        "marketHours",
        "all-exchange-market-hours",
        "ephemeral",
    ),
    "all-industry-classification": (
        "secFilings",
        "all-industry-classification",
        "revisable",
    ),
    "available-countries": ("directory", "available-countries", "reference"),
    "available-exchanges": ("directory", "available-exchanges", "reference"),
    "available-industries": ("directory", "available-industries", "reference"),
    "available-sectors": ("directory", "available-sectors", "reference"),
    "balance-sheet-statement-as-reported": (
        "statements",
        "as-reported-balance-statements",
        "revisable",
    ),
    "batch-aftermarket-quote": ("quote", "batch-aftermarket-quote", "ephemeral"),
    "batch-aftermarket-trade": ("quote", "batch-aftermarket-trade", "ephemeral"),
    "batch-quote": ("quote", "batch-quote", "ephemeral"),
    "batch-quote-short": ("quote", "batch-quote-short", "ephemeral"),
    "cash-flow-statement-as-reported": (
        "statements",
        "as-reported-cashflow-statements",
        "revisable",
    ),
    "cik-list": ("directory", "cik-list", "reference"),
    "commitment-of-traders-analysis": (
        "commitmentOfTraders",
        "COT-report-analysis",
        "series",
    ),
    "commitment-of-traders-list": (
        "commitmentOfTraders",
        "COT-report-list",
        "reference",
    ),
    "commitment-of-traders-report": ("commitmentOfTraders", "COT-report", "series"),
    "commodities-list": ("commodity", "commodities-list", "reference"),
    "company-notes": ("company", "company-notes", "revisable"),
    "crowdfunding-offerings": ("Fundraisers", "crowdfunding-by-cik", "revisable"),
    "crowdfunding-offerings-latest": ("Fundraisers", "latest-crowdfunding", "feed"),
    "crowdfunding-offerings-search": (
        "Fundraisers",
        "crowdfunding-search",
        "revisable",
    ),
    "cryptocurrency-list": ("crypto", "cryptocurrency-list", "reference"),
    "custom-discounted-cash-flow": (
        "discountedCashFlow",
        "custom-dcf-advanced",
        "no-store",
    ),
    "custom-levered-discounted-cash-flow": (
        "discountedCashFlow",
        "custom-dcf-levered",
        "no-store",
    ),
    "delisted-companies": ("company", "delisted-companies", "reference"),
    "discounted-cash-flow": ("discountedCashFlow", "dcf-advanced", "revisable"),
    "dowjones-constituent": ("indexes", "dow-jones", "revisable"),
    "economic-indicators": ("economics", "economics-indicators", "series"),
    "employee-count": ("company", "employee-count", "revisable"),
    "enterprise-values": ("statements", "enterprise-values", "revisable"),
    "etf-list": ("directory", "ETFs-list", "reference"),
    "executive-compensation-benchmark": (
        "company",
        "executive-compensation-benchmark",
        "revisable",
    ),
    "financial-growth": ("statements", "financial-statement-growth", "revisable"),
    "financial-reports-dates": ("statements", "financial-reports-dates", "revisable"),
    "financial-reports-json": (
        "statements",
        "financial-reports-form-10-k-json",
        "immutable-doc",
    ),
    "financial-reports-xlsx": (
        "statements",
        "financial-reports-form-10-k-xlsx",
        "immutable-doc",
    ),
    "financial-scores": ("statements", "financial-scores", "revisable"),
    "financial-statement-full-as-reported": (
        "statements",
        "as-reported-financial-statements",
        "revisable",
    ),
    "financial-statement-symbol-list": (
        "directory",
        "financial-symbols-list",
        "reference",
    ),
    "fmp-articles": ("news", "fmp-articles", "feed"),
    "forex-list": ("forex", "forex-list", "reference"),
    "fundraising": ("Fundraisers", "equity-offering-by-cik", "revisable"),
    "fundraising-latest": ("Fundraisers", "latest-equity-offering", "feed"),
    "fundraising-search": ("Fundraisers", "equity-offering-search", "revisable"),
    "grades": ("analyst", "grades", "revisable"),
    "grades-consensus": ("analyst", "grades-summary", "revisable"),
    "grades-historical": ("analyst", "historical-grades", "series"),
    "historical-dowjones-constituent": ("indexes", "historical-dow-jones", "revisable"),
    "historical-industry-pe": ("marketPerformance", "historical-industry-pe", "series"),
    "historical-industry-performance": (
        "marketPerformance",
        "historical-industry-performance",
        "series",
    ),
    "historical-nasdaq-constituent": ("indexes", "historical-nasdaq", "revisable"),
    "historical-sector-pe": ("marketPerformance", "historical-sector-pe", "series"),
    "historical-sector-performance": (
        "marketPerformance",
        "historical-sector-performance",
        "series",
    ),
    "historical-sp500-constituent": ("indexes", "historical-sp-500", "revisable"),
    "holidays-by-exchange": ("marketHours", "holidays-by-exchange", "revisable"),
    "house-latest": ("senate", "house-latest", "feed"),
    "house-trades-by-name": ("senate", "house-trading-by-name", "feed"),
    "income-statement-as-reported": (
        "statements",
        "as-reported-income-statements",
        "revisable",
    ),
    "index-list": ("indexes", "indexes-list", "reference"),
    "industry-classification-search": (
        "secFilings",
        "industry-classification-search",
        "revisable",
    ),
    "industry-pe-snapshot": ("marketPerformance", "industry-PE-snapshot", "ephemeral"),
    "industry-performance-snapshot": (
        "marketPerformance",
        "industry-performance-snapshot",
        "ephemeral",
    ),
    "insider-trading-transaction-type": (
        "insiderTrades",
        "all-transaction-types",
        "reference",
    ),
    "insider-trading/latest": ("insiderTrades", "latest-insider-trade", "feed"),
    "insider-trading/reporting-name": (
        "insiderTrades",
        "search-reporting-name",
        "revisable",
    ),
    "ipos-disclosure": ("calendar", "ipos-disclosure", "revisable"),
    "ipos-prospectus": ("calendar", "ipos-prospectus", "revisable"),
    "key-metrics-ttm": ("statements", "key-metrics-ttm", "revisable"),
    "levered-discounted-cash-flow": ("discountedCashFlow", "dcf-levered", "revisable"),
    "market-capitalization": ("company", "market-cap", "ephemeral"),
    "market-capitalization-batch": ("company", "batch-market-cap", "ephemeral"),
    "market-risk-premium": ("economics", "market-risk-premium", "revisable"),
    "mergers-acquisitions-latest": ("company", "latest-mergers-acquisitions", "feed"),
    "mergers-acquisitions-search": (
        "company",
        "search-mergers-acquisitions",
        "revisable",
    ),
    "nasdaq-constituent": ("indexes", "nasdaq", "revisable"),
    "news/crypto": ("news", "search-crypto-news", "feed"),
    "news/crypto-latest": ("news", "crypto-news", "feed"),
    "news/forex": ("news", "search-forex-news", "feed"),
    "news/forex-latest": ("news", "forex-news", "feed"),
    "news/press-releases-latest": ("news", "press-releases", "feed"),
    "news/stock-latest": ("news", "stock-news", "feed"),
    "owner-earnings": ("statements", "owner-earnings", "revisable"),
    "price-target-summary": ("analyst", "price-target-summary", "revisable"),
    "profile-cik": ("company", "profile-cik", "revisable"),
    "quote": ("commodity", "commodities-quote", "ephemeral"),
    "quote-short": ("commodity", "commodities-quote-short", "ephemeral"),
    "ratings-historical": ("analyst", "historical-ratings", "series"),
    "ratings-snapshot": ("analyst", "ratings-snapshot", "ephemeral"),
    "ratios-ttm": ("statements", "metrics-ratios-ttm", "revisable"),
    "search-cik": ("search", "search-CIK", "revisable"),
    "search-cusip": ("search", "search-cusip", "revisable"),
    "search-exchange-variants": ("search", "search-exchange-variants", "revisable"),
    "search-isin": ("search", "search-ISIN", "revisable"),
    "search-name": ("search", "search-name", "revisable"),
    "search-symbol": ("search", "search-symbol", "revisable"),
    "sec-filings-8k": ("secFilings", "8k-latest", "feed"),
    "sec-filings-company-search/cik": (
        "secFilings",
        "company-search-by-cik",
        "revisable",
    ),
    "sec-filings-company-search/name": ("secFilings", "search-by-name", "revisable"),
    "sec-filings-company-search/symbol": (
        "secFilings",
        "company-search-by-symbol",
        "revisable",
    ),
    "sec-profile": ("secFilings", "sec-company-full-profile", "revisable"),
    "sector-pe-snapshot": ("marketPerformance", "sector-PE-snapshot", "ephemeral"),
    "sector-performance-snapshot": (
        "marketPerformance",
        "sector-performance-snapshot",
        "ephemeral",
    ),
    "senate-latest": ("senate", "senate-latest", "feed"),
    "senate-net-worth": ("senate", "senate-net-worth", "revisable"),
    "senate-net-worth-aggregated": (
        "senate",
        "senate-net-worth-aggregated",
        "revisable",
    ),
    "senate-positions": ("senate", "senate-positions", "revisable"),
    "senate-profile": ("senate", "senate-profile", "revisable"),
    "senate-trades-by-name": ("senate", "senate-trading-by-name", "feed"),
    "shares-float": ("company", "shares-float", "ephemeral"),
    "shares-float-all": ("company", "all-shares-float", "ephemeral"),
    "sp500-constituent": ("indexes", "sp-500", "revisable"),
    "standard-industrial-classification-list": (
        "secFilings",
        "industry-classification-list",
        "revisable",
    ),
    "stock-list": ("directory", "company-symbols-list", "reference"),
    "stock-price-change": ("quote", "quote-change", "ephemeral"),
    "symbol-change": ("directory", "symbol-changes-list", "reference"),
}


class Writer(Protocol):
    """Database seam: the provider's MySQL helpers, replaced by a fake in tests."""

    def ensure_tables(self) -> None:
        """Create the store tables when they do not exist."""

    def execute(self, sql: str, params: tuple = ()) -> Any:
        """Run one statement."""

    def executemany(self, sql: str, rows: list[tuple]) -> Any:
        """Run one statement for many parameter rows."""


class _MySqlWriter:
    """Writes through the ``fmp_cached`` connection pool."""

    def __init__(self) -> None:
        self._ready = False

    def ensure_tables(self) -> None:
        """Create the three store tables once per process."""
        if self._ready:
            return
        # pylint: disable=import-outside-toplevel
        from openbb_fmp_cached.utils import database
        from openbb_fmp_cached.utils.cache_schema import create_fmp_mcp_tables

        with database.short_connect_timeout(
            WRITE_CONNECT_TIMEOUT_S, WRITE_IO_TIMEOUT_S
        ):
            create_fmp_mcp_tables()
        self._ready = True

    def execute(self, sql: str, params: tuple = ()) -> Any:
        """Run one statement on the pool."""
        # pylint: disable-next=import-outside-toplevel
        from openbb_fmp_cached.utils import database

        with database.short_connect_timeout(
            WRITE_CONNECT_TIMEOUT_S, WRITE_IO_TIMEOUT_S
        ):
            return database.execute_query(sql, params)

    def executemany(self, sql: str, rows: list[tuple]) -> Any:
        """Run one statement for many rows on the pool."""
        # pylint: disable-next=import-outside-toplevel
        from openbb_fmp_cached.utils import database

        with database.short_connect_timeout(
            WRITE_CONNECT_TIMEOUT_S, WRITE_IO_TIMEOUT_S
        ):
            return database.execute_many(sql, rows)


_WRITER: Writer = _MySqlWriter()


class _Breaker:
    """Store-down circuit breaker: monotonic deadline of the current back-off."""

    until: float | None = None


_BREAKER = _Breaker()


def _monotonic() -> float:
    return time.monotonic()


def _is_outage(exc: BaseException) -> bool:
    """Return True when ``exc`` means the database cannot be reached."""
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
    return (
        isinstance(exc, (ConnectionError, TimeoutError))
        or type(exc).__name__ in _UNREACHABLE_NAMES
        or code in _UNREACHABLE_CODES
    )


def request_key(path: str, params: Mapping[str, str]) -> str:
    """Return the store key: sha256 of the path and the sorted query.

    Identical to ``openbb_fmp_cached_mcp.store.request_key``. The API key is
    never part of ``params``.
    """
    canon = json.dumps([path, sorted(params.items())], separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()


def retention_for(path: str) -> str:
    """Return the retention class of an FMP path; unknown paths are ephemeral."""
    entry = ENDPOINTS.get(path.lstrip("/"))
    return entry[2] if entry else "ephemeral"


def _ephemeral_ttl(path: str) -> int:
    for prefix, ttl in _EPHEMERAL_TTL_S:
        if path.lstrip("/").startswith(prefix):
            return ttl
    return EPHEMERAL_DEFAULT_TTL_S


def is_error_body(path: str, body: bytes) -> bool:
    """Return True for a 200 body that is not a storable answer.

    FMP and its CDN can answer 200 with an error object or an HTML page. Storing
    it would serve the error forever (and as an immutable 10-K). Same rule as the
    MCP server's ``_is_error_body``; the xlsx endpoint is binary by design.
    """
    if path.rstrip("/").endswith("-xlsx"):
        return False
    text = body.decode("utf-8", "replace")
    if text.startswith("﻿"):
        text = text[1:]
    try:
        parsed = json.loads(text)
    except ValueError:
        return True
    return isinstance(parsed, dict) and any(
        isinstance(parsed.get(key), str) for key in _ERROR_KEYS
    )


def _fmt(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _wire(value: Any) -> str:
    """Return a query value the way it travels in the URL."""
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _upsert_sql(table: str, columns: tuple[str, ...], keys: tuple[str, ...]) -> str:
    # MySQL 8.0.19+ row-alias form (VALUES() is deprecated); table names are
    # module constants, never caller input.
    marks = ", ".join(["%s"] * len(columns))
    update = ", ".join(f"{c}=new.{c}" for c in columns if c not in keys)
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks}) "  # noqa: S608
        f"AS new ON DUPLICATE KEY UPDATE {update}"
    )


def _feed_item_rows(family: str, rows: list[Any], fetched_at: str) -> list[tuple]:
    items: dict[str, tuple] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        # One link can cover several transactions, so the id is the whole row.
        canonical = json.dumps(row, ensure_ascii=False, sort_keys=True)
        item_id = hashlib.sha256(canonical.encode()).hexdigest()
        items[item_id] = (
            family,
            item_id,
            json.dumps(row, ensure_ascii=False),
            fetched_at,
        )
    return list(items.values())


def persist_raw_response(  # pylint: disable=too-many-locals
    path: str,
    params: Mapping[str, Any],
    rows: list[Any],
    *,
    body: bytes | None = None,
    now: dt.datetime | None = None,
) -> bool:
    """Store one raw answer; return True when it was written.

    ``body`` is the exact response body; without it the rows are dumped as
    compact JSON. ``params`` is the query without the API key (an ``apikey``
    entry is dropped). Empty answers are not stored: an empty list must never
    replace good data, so it is only logged.
    """
    bare = path.lstrip("/")
    if not rows:
        logger.debug("fmp_cached store: empty answer for %s not stored", bare)
        return False
    query = {k: _wire(v) for k, v in params.items() if k.lower() != "apikey"}
    payload = (
        body
        if body is not None
        else json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
    )
    if is_error_body(bare, payload):
        logger.warning("fmp_cached store: error body for %s not stored", bare)
        return False
    if len(payload) > MAX_STORED_BODY_BYTES:
        logger.info(
            "fmp_cached store: %d-byte answer for %s skipped", len(payload), bare
        )
        return False
    tool, endpoint, retention = ENDPOINTS.get(bare, ("fmp_cached", bare, "ephemeral"))
    if retention == "no-store":
        return False
    if _BREAKER.until is not None and _monotonic() < _BREAKER.until:
        return False  # the store is down: do not hammer it, the answer is in hand
    moment = now or dt.datetime.now(dt.timezone.utc)
    fetched = _fmt(moment)
    key = request_key(f"/{bare}", query)
    common = (
        key,
        tool,
        endpoint,
        f"/{bare}",
        json.dumps(sorted(query.items())),
        retention,
        200,
        gzip.compress(payload, mtime=0),
        fetched,
    )
    try:
        _WRITER.ensure_tables()
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        # An outage clears by itself; a privilege or DDL error needs an operator.
        wait = STORE_RETRY_S if _is_outage(exc) else TABLES_RETRY_S
        _BREAKER.until = _monotonic() + wait
        logger.warning(
            "fmp_cached store tables unavailable (%s); not writing for %ss",
            type(exc).__name__,
            wait,
        )
        return False
    try:
        if retention in ("ephemeral", "feed"):
            ttl = FEED_LISTING_TTL_S if retention == "feed" else _ephemeral_ttl(bare)
            expires = _fmt(moment + dt.timedelta(seconds=ttl))
            _WRITER.execute(
                _upsert_sql(EPHEMERAL_TABLE, (*_COLUMNS, "expires_at"), ("cache_key",)),
                (*common, expires),
            )
            if retention == "feed":
                items = _feed_item_rows(f"/{bare}", rows, fetched)
                if items:
                    _WRITER.executemany(
                        _upsert_sql(
                            FEED_ITEM_TABLE,
                            ("family", "item_id", "row_json", "fetched_at"),
                            ("family", "item_id"),
                        ),
                        items,
                    )
        else:
            refresh: str | None = None
            if retention != "immutable-doc":
                seconds = (
                    REFERENCE_REFRESH_S
                    if retention == "reference"
                    else REVISABLE_REFRESH_S
                )
                refresh = _fmt(moment + dt.timedelta(seconds=seconds))
            _WRITER.execute(
                _upsert_sql(
                    DOCUMENT_TABLE, (*_COLUMNS, "refresh_after"), ("cache_key",)
                ),
                (*common, refresh),
            )
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        # Only the exception type: driver messages can include the DSN.
        if _is_outage(exc):
            _BREAKER.until = _monotonic() + STORE_RETRY_S
            logger.warning(
                "fmp_cached store unavailable (%s); not writing for %ss",
                type(exc).__name__,
                STORE_RETRY_S,
            )
        else:
            logger.warning(
                "fmp_cached store: %s not stored (%s)", bare, type(exc).__name__
            )
        return False
    return True


#: Write in the background (the answer is returned first). Tests that inspect the
#: writer right after a fetch set this to False, or ``await drain()``.
BACKGROUND_WRITES = True
#: Bounded queue in front of one daemon writer thread. A daemon (not a
#: ThreadPoolExecutor, which Python joins at exit) so a hung database write can
#: never keep the process alive, and not the event loop's default executor, which
#: ``asyncio.run`` and anyio portals join on exit. The store is best effort: when
#: the queue is full the write is dropped.
_QUEUE: queue.Queue = queue.Queue(maxsize=MAX_PENDING_WRITES)
_PENDING: set[concurrent.futures.Future] = set()


class _Thread:
    """The store thread and the end of the current "dropping writes" log window."""

    worker: threading.Thread | None = None
    drop_logged_until: float | None = None
    lock = threading.Lock()


_STATE = _Thread()


def _work(source: queue.Queue) -> None:
    while True:
        future, args = source.get()
        if not future.set_running_or_notify_cancel():
            continue
        path, params, rows, body = args
        try:
            future.set_result(persist_raw_response(path, params, rows, body=body))
        except BaseException as exc:  # noqa: BLE001  # pylint: disable=broad-except
            future.set_exception(exc)


def _ensure_worker() -> None:
    with _STATE.lock:
        if _STATE.worker is None or not _STATE.worker.is_alive():
            _STATE.worker = threading.Thread(
                target=_work, args=(_QUEUE,), name="fmp-cached-store", daemon=True
            )
            _STATE.worker.start()


def _on_done(future: concurrent.futures.Future) -> None:
    _PENDING.discard(future)
    if not future.cancelled() and future.exception() is not None:
        # Only the type: driver messages can carry credentials.
        logger.warning(
            "fmp_cached store: background write not stored (%s)",
            type(future.exception()).__name__,
        )


def _log_dropped() -> None:
    """Warn once per back-off window that writes are being dropped."""
    now = _monotonic()
    if _STATE.drop_logged_until is None or now >= _STATE.drop_logged_until:
        _STATE.drop_logged_until = now + STORE_RETRY_S
        logger.warning(
            "fmp_cached store: write queue is full (%d); dropping writes",
            MAX_PENDING_WRITES,
        )


def schedule_persist(
    path: str, params: Mapping[str, Any], rows: list[Any], body: bytes | None
) -> None:
    """Queue a write for the store thread; never blocks and never raises."""
    future: concurrent.futures.Future = concurrent.futures.Future()
    _PENDING.add(future)  # before queuing: the worker may finish at once
    try:
        _ensure_worker()
        _QUEUE.put_nowait((future, (path, params, rows, body)))
    except queue.Full:
        _PENDING.discard(future)
        _log_dropped()
        return
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        _PENDING.discard(future)
        logger.warning("fmp_cached store: write not scheduled (%s)", type(exc).__name__)
        return
    future.add_done_callback(_on_done)


async def drain() -> None:
    """Wait for every queued write (tests, orderly shutdown), from any loop."""
    pending = list(_PENDING)
    if pending:
        await asyncio.gather(
            *(asyncio.wrap_future(f) for f in pending), return_exceptions=True
        )
