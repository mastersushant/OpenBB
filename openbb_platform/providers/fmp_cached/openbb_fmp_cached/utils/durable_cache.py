"""Durable fmp_cached tables: refresh-after reads, stale fallback, history (#1302, #1303).

The nine durable tables (the five statement tables, ``etf_holdings``,
``equity_profile``, ``equity_peers`` and ``institutional_ownership``) are never
pruned. Their reader TTL is a *refresh-after* interval: once it has passed the
reader asks FMP again, and if FMP fails the reader serves the stored rows with
a WARNING (last good copy wins).

The five statement tables also keep history. Rows are keyed by
``(symbol, period, date)`` (``financial_ratios`` keeps its existing
``(symbol, date, period, currency)`` key): a refresh adds new periods,
overwrites a restated period and keeps every older period. The TTM row is a
rolling snapshot, so only the newest one per symbol is kept.
:func:`ensure_statement_history_key` is the one-time migration that adds the
key to existing tables.

``fmp_statement_fetch_state`` remembers, per (table, symbol, period set), how
many rows FMP returned for how many requested. A company with fewer periods
than the caller's ``limit`` is then answered from the cache instead of
refetched on every call.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import warnings
from collections.abc import Callable, Iterable, Sequence
from datetime import date, timedelta
from typing import Any

from openbb_core.app.model.abstract.warning import OpenBBWarning
from openbb_core.provider.utils.errors import UnauthorizedError

from .database import (
    execute_many,
    execute_query,
    get_connection_pool,
    migration_ran,
    record_migration,
    safe_identifier,
)

logger = logging.getLogger(__name__)

# table -> (unique key name, key columns). financial_ratios keeps the key its
# schema already declares (PR #427): currency is part of it.
STATEMENT_HISTORY_KEYS: dict[str, tuple[str, tuple[str, ...]]] = {
    "balance_sheet": ("uk_symbol_period_date", ("symbol", "period", "date")),
    "cash_flow": ("uk_symbol_period_date", ("symbol", "period", "date")),
    "income_statement": ("uk_symbol_period_date", ("symbol", "period", "date")),
    "key_metrics": ("uk_symbol_period_date", ("symbol", "period", "date")),
    "financial_ratios": (
        "uk_symbol_date_period_currency",
        ("symbol", "date", "period", "currency"),
    ),
}
STATEMENT_HISTORY_TABLES: frozenset[str] = frozenset(STATEMENT_HISTORY_KEYS)
FETCH_STATE_TABLE = "fmp_statement_fetch_state"
DEFAULT_STATEMENT_LIMIT = 5
TTM_PERIOD = "TTM"
# Tables whose TTM row is one rolling snapshot dated today (the fetcher
# stamps it). The statement tables store a dated TTM history instead.
ROLLING_TTM_TABLES: frozenset[str] = frozenset({"key_metrics", "financial_ratios"})
# Key columns that must be non-empty; any other key column (currency)
# only has to be non-NULL.
_REQUIRED_KEY_COLUMNS: tuple[str, ...] = ("symbol", "period", "date")
MIGRATION_RETRY_SECONDS = 600
# Age bound for reading stored rows of any age (the stale fallback).
STALE_OK_SECONDS = 100 * 366 * 86400
_QUARTERS: tuple[str, ...] = ("Q1", "Q2", "Q3", "Q4")
_DEDUPE_DELETE_BATCH = 500
# FMP raises UnauthorizedError for every non-200 status; only these codes
# (and FMP's plan/upgrade messages, which carry no code) mean the key or
# plan is wrong, so stored rows must not hide them.
_AUTH_STATUS_CODES = frozenset({401, 402, 403})
_STATUS_IN_MESSAGE = re.compile(r"->\s*(\d{3})\s*->")
_MYSQL_DUPLICATE_KEY_NAME = 1061

# Keyed by (database, table): a database_override must not reuse another
# database's result.
_KEY_READY: set[tuple[str, str]] = set()
_KEY_FAILED_AT: dict[tuple[str, str], float] = {}
_KEY_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_KEY_LOCKS_GUARD = threading.Lock()

# A segment is (stored period values, number of rows the caller needs).
Segment = tuple[tuple[str, ...], int]

_FETCH_STATE_DDL = f"""
CREATE TABLE IF NOT EXISTS {FETCH_STATE_TABLE} (
    table_name VARCHAR(64) NOT NULL,
    symbol VARCHAR(50) NOT NULL,
    segment VARCHAR(64) NOT NULL,
    requested INT NOT NULL,
    returned INT NOT NULL,
    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (table_name, symbol, segment)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def _key(table: str) -> tuple[str, tuple[str, ...]]:
    if table not in STATEMENT_HISTORY_KEYS:
        raise ValueError(f"{table!r} is not a statement history table")
    return STATEMENT_HISTORY_KEYS[table]


def statement_migration_version(table: str) -> str:
    """Return the ``schema_version`` label of the history-key migration."""
    name, _ = _key(table)
    return f"gh-1303-{table}-{name.replace('_', '-')}"


def statement_periods(period: str | None) -> tuple[str, ...]:
    """Map a query ``period`` to the period values FMP stores for it.

    FMP labels annual rows ``FY`` and quarterly rows ``Q1``..``Q4``; the
    TTM rows are stored under ``TTM`` by the fetchers.
    """
    value = str(period or "annual").strip().lower()
    if value in ("annual", "fy"):
        return ("FY",)
    if value == "quarter":
        return _QUARTERS
    return (value.upper(),)


def metric_segments(
    period: str | None,
    ttm: str,
    limit: int | None,
    *,
    default_limit: int = DEFAULT_STATEMENT_LIMIT,
) -> list[Segment]:
    """Segments for key metrics and ratios, which mix one TTM row with periods.

    ``default_limit`` must match what the upstream fetcher requests when the
    caller gives no ``limit``, so a cache hit returns what a miss would.
    """
    periodic: Segment = (statement_periods(period), limit or default_limit)
    ttm_only: Segment = ((TTM_PERIOD,), 1)
    if ttm == "only":
        return [ttm_only]
    if ttm == "exclude":
        return [periodic]
    return [ttm_only, periodic]


def record_currency(item: dict[str, Any]) -> str:
    """Currency to store for a ratios record; ``""`` when FMP gives none."""
    return str(item.get("reportedCurrency") or "")


def _keyable(row: dict[str, Any], key_columns: Sequence[str]) -> bool:
    """Return True when every key column has a value (currency may be "")."""
    return all(
        (
            row.get(c) not in (None, "")
            if c in _REQUIRED_KEY_COLUMNS
            else row.get(c) is not None
        )
        for c in key_columns
    )


def _current_database() -> str:
    """Name of the database the next query will use (honours overrides)."""
    try:
        return str(get_connection_pool().connection_params.get("database") or "")
    except Exception:  # noqa: BLE001 - no configuration: one shared scope
        return ""


def stored_period(item: dict[str, Any], override: str | None = None) -> str | None:
    """Return the period value to store for one FMP record."""
    if override:
        return override
    value = item.get("fiscal_period") or item.get("period")
    return str(value).strip().upper() if value else None


def is_auth_error(exc: BaseException) -> bool:
    """Return True for an FMP key or plan rejection (401/402/403 or upgrade)."""
    if not isinstance(exc, UnauthorizedError):
        return False
    match = _STATUS_IN_MESSAGE.search(str(exc))
    return match is None or int(match.group(1)) in _AUTH_STATUS_CODES


def fmp_rejection(
    exc: BaseException, label: str, symbols: Iterable[str]
) -> UnauthorizedError | None:
    """Return a sanitized error for an FMP key or plan rejection, else None.

    The upstream message (response body, possibly a request URL) is dropped:
    the new error names only the status, the endpoint label and the symbols.
    """
    if not is_auth_error(exc):
        return None
    match = _STATUS_IN_MESSAGE.search(str(exc))
    status = f"status {match.group(1)}" if match else "plan or key rejection"
    names = ", ".join(s for s in symbols if s)
    error = UnauthorizedError(
        f"FMP rejected the API key or plan for {label} ({status}); "
        f"requested: {names or 'n/a'}. Check the key and subscription tier.",
        provider_name="FMP",
    )
    error.fmp_label = label  # type: ignore[attr-defined]
    error.fmp_status = status  # type: ignore[attr-defined]
    return error


def warn_fmp_rejection(
    rejection: BaseException, unanswered: Iterable[str] = ()
) -> None:
    """Emit a non-fatal ``OpenBBWarning`` for a rejection that left results.

    The command runner records it in ``OBBject.warnings``. The text carries
    only the status, the endpoint label and the symbols still unanswered
    after every fallback (none when every requested symbol was rescued).
    """
    label = getattr(rejection, "fmp_label", None)
    if label is None:
        text = str(rejection)
    else:
        names = ", ".join(s for s in unanswered if s)
        scope = f"unanswered: {names}" if names else "no requested symbols unanswered"
        text = (
            f"FMP rejected the API key or plan for {label} "
            f"({getattr(rejection, 'fmp_status', 'plan or key rejection')}); "
            f"{scope}. Check the key and subscription tier."
        )
    warnings.warn(
        f"{text} Returning results from stored or fallback sources.",
        OpenBBWarning,
        stacklevel=2,
    )


def _db_error(exc: BaseException) -> str:
    """``"<ExceptionType> <code>"`` without the driver's message text."""
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
    return type(exc).__name__ + (f" {code}" if code is not None else "")


# ---------------------------------------------------------------------------
# One-time migration: the history key on the statement tables.
# ---------------------------------------------------------------------------


def _has_history_key(table: str) -> bool:
    """Return True when a unique index covers exactly the table's key columns."""
    _, columns = _key(table)
    rows = execute_query(
        "SELECT INDEX_NAME AS index_name, COLUMN_NAME AS column_name, "
        "NON_UNIQUE AS non_unique FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table,),
    )
    unique: dict[str, set[str]] = {}
    for row in rows or []:
        if int(row["non_unique"]) == 0:
            unique.setdefault(str(row["index_name"]), set()).add(
                str(row["column_name"]).lower()
            )
    return set(columns) in unique.values()


def _dedupe_statement_rows(table: str) -> int:
    """Delete duplicate key rows, keeping the newest copy.

    The newest copy is the one with the latest ``cached_at`` (a NULL counts
    as oldest); ties go to the highest ``id``. Deterministic and safe to
    re-run: a table without duplicates loses nothing.
    """
    _, columns = _key(table)
    same_key = " AND ".join(f"older.{c} = newer.{c}" for c in columns)
    newest_wins = (
        "COALESCE(newer.cached_at, '1970-01-01 00:00:00') > "
        "COALESCE(older.cached_at, '1970-01-01 00:00:00') OR "
        "(COALESCE(newer.cached_at, '1970-01-01 00:00:00') = "
        "COALESCE(older.cached_at, '1970-01-01 00:00:00') AND newer.id > older.id)"
    )
    doomed = execute_query(
        f"SELECT DISTINCT older.id AS id FROM {table} older "  # noqa: S608
        f"JOIN {table} newer ON {same_key} AND ({newest_wins})"
    )
    ids = sorted(int(row["id"]) for row in doomed or [])
    deleted = 0
    for start in range(0, len(ids), _DEDUPE_DELETE_BATCH):
        batch = ids[start : start + _DEDUPE_DELETE_BATCH]
        marks = ", ".join(["%s"] * len(batch))
        deleted += int(
            execute_query(
                f"DELETE FROM {table} WHERE id IN ({marks})",  # noqa: S608
                tuple(batch),
            )
            or 0
        )
    return deleted


def _migrate_history_key(table: str) -> int:
    """Dedupe and add the key. Returns rows removed; raises when it fails."""
    name, columns = _key(table)
    removed = 0
    if not _has_history_key(table):
        removed = _dedupe_statement_rows(table)
        try:
            execute_query(
                f"ALTER TABLE {table} ADD UNIQUE KEY "  # noqa: S608
                f"{name} ({', '.join(columns)})"
            )
        except Exception as exc:  # noqa: BLE001
            code = exc.args[0] if exc.args else None
            if code != _MYSQL_DUPLICATE_KEY_NAME:
                raise
            # 1061: a key of that name exists. Accept it only if it is ours.
            if not _has_history_key(table):
                raise RuntimeError(
                    f"{table}: index {name} exists with other columns"
                ) from exc
        logger.info(
            "%s: added UNIQUE (%s); removed %d duplicate rows (#1303)",
            table,
            ", ".join(columns),
            removed,
        )
    execute_query(_FETCH_STATE_DDL)
    return removed


def ensure_statement_history_key(table: str) -> bool:
    """Add the history key to a statement table, once (#1303).

    Skips when this process already confirmed the key or the migration is
    recorded in ``schema_version``; otherwise removes duplicate rows (newest
    ``cached_at`` per key wins), adds the key, creates the fetch-state table
    and records the migration. Every step is idempotent.

    A failure is logged once at ERROR and remembered for
    ``MIGRATION_RETRY_SECONDS``; calls in that window return False at once.
    When this returns False, callers must not write: without the key an
    upsert would add duplicate rows.
    """
    safe_identifier(table)
    version = statement_migration_version(table)
    scope = (_current_database(), table)
    with _key_lock(scope):
        if scope in _KEY_READY:
            return True
        failed_at = _KEY_FAILED_AT.get(scope)
        if failed_at is not None and time.monotonic() - failed_at < (
            MIGRATION_RETRY_SECONDS
        ):
            return False
        try:
            if migration_ran(version) and _has_history_key(table):
                execute_query(_FETCH_STATE_DDL)
                removed = None
            else:
                # Not migrated yet, or the table was recreated without its
                # key after the migration was recorded.
                removed = _migrate_history_key(table)
        except Exception as exc:  # noqa: BLE001
            _KEY_FAILED_AT[scope] = time.monotonic()
            logger.error(
                "%s: history-key migration failed (%s); cache writes are "
                "skipped, retry in %ds (#1303)",
                table,
                _db_error(exc),
                MIGRATION_RETRY_SECONDS,
            )
            return False
        if removed is not None:
            record_migration(version, notes=f"removed {removed} duplicate rows")
        _KEY_FAILED_AT.pop(scope, None)
        _KEY_READY.add(scope)
        return True


def _key_lock(scope: tuple[str, str]) -> threading.Lock:
    """One lock per (database, table): migrations of other tables never wait."""
    with _KEY_LOCKS_GUARD:
        return _KEY_LOCKS.setdefault(scope, threading.Lock())


def _reset_statement_key_flags_for_tests() -> None:
    """Test-only: forget which tables this process has migrated or failed."""
    with _KEY_LOCKS_GUARD:
        _KEY_READY.clear()
        _KEY_FAILED_AT.clear()


# ---------------------------------------------------------------------------
# Statement writes and reads.
# ---------------------------------------------------------------------------


def upsert_statement_rows(
    table: str, rows: list[dict[str, Any]], *, columns: Sequence[str]
) -> int:
    """Insert or update statement rows on the table's history key.

    A new period is added, a stored period is overwritten (restatement) and
    every other stored period is left alone. In ``ROLLING_TTM_TABLES`` the
    TTM row is a rolling snapshot: only the newest TTM row per symbol is
    kept. The statement tables keep their dated TTM rows.
    Rows missing a key column cannot be keyed and are skipped with a WARNING.
    """
    _, key_columns = _key(table)
    for column in (table, *columns):
        safe_identifier(column)
    missing = [c for c in key_columns if c not in columns]
    if missing:
        raise ValueError(f"upsert_statement_rows needs key columns {missing}")
    keyed = [r for r in rows if _keyable(r, key_columns)]
    if len(keyed) < len(rows):
        logger.warning(
            "%s: skipped %d of %d rows without %s",
            table,
            len(rows) - len(keyed),
            len(rows),
            ", ".join(key_columns),
        )
    if not keyed:
        return 0
    updates = ", ".join(f"{c} = VALUES({c})" for c in columns if c not in key_columns)
    # VALUES(col) matches the provider's other upserts; MySQL 9 reports it as
    # deprecated (warning 1287) but still supports it.
    query = (
        f"INSERT INTO {table} ({', '.join(columns)}) "  # noqa: S608
        f"VALUES ({', '.join(['%s'] * len(columns))}) "
        f"ON DUPLICATE KEY UPDATE {updates + ', ' if updates else ''}"
        "is_valid = TRUE, cached_at = CURRENT_TIMESTAMP"
    )
    written = int(
        execute_many(query, [tuple(r[c] for c in columns) for r in keyed]) or 0
    )
    newest_ttm: dict[str, str] = {}
    for row in keyed if table in ROLLING_TTM_TABLES else []:
        if row["period"] == TTM_PERIOD:
            sym, day = row["symbol"], str(row["date"])
            newest_ttm[sym] = max(day, newest_ttm.get(sym, day))
    for sym, day in newest_ttm.items():
        execute_query(
            f"DELETE FROM {table} WHERE symbol = %s "  # noqa: S608
            "AND period = %s AND date < %s",
            (sym, TTM_PERIOD, day),
        )
    return written


def _segment_label(periods: tuple[str, ...]) -> str:
    return ",".join(periods)


def _record_key(table: str, item: dict[str, Any], period: str | None) -> tuple:
    """Return the stored key of one FMP record, in key column order."""
    _, columns = _key(table)
    values = {
        "symbol": str(item.get("symbol") or "").strip(),
        "date": str(item.get("date") or "")[:10],
        "period": stored_period(item, period),
        "currency": record_currency(item),
    }
    return tuple(values[c] for c in columns)


def record_fetch_counts(
    table: str,
    symbols: Iterable[str],
    segments: Iterable[Segment],
    records: list[dict[str, Any]],
    period: str | None = None,
) -> None:
    """Record a successful fetch in ``fmp_statement_fetch_state`` (#1406).

    Per symbol and period set: how many distinct keyable rows FMP returned
    for how many requested, and when. :func:`read_statement_cache` uses it to
    decide freshness and completeness. Never deletes data rows. Best effort:
    a failure is logged, not raised.
    """
    safe_identifier(table)
    params = []
    segments = list(segments)
    try:
        for symbol in symbols:
            mine = [
                r
                for r in records
                if str(r.get("symbol") or "").strip().upper() == symbol.strip().upper()
            ]
            for periods, limit in segments:
                fresh = [
                    r
                    for r in mine
                    if stored_period(r, period) in periods
                    and str(r.get("date") or "").strip()
                ]
                returned = len({_record_key(table, r, period) for r in fresh})
                params.append(
                    (table, symbol, _segment_label(periods), int(limit), returned)
                )
        if params:
            execute_many(
                f"INSERT INTO {FETCH_STATE_TABLE} "  # noqa: S608
                "(table_name, symbol, segment, requested, returned) "
                "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
                "requested = VALUES(requested), returned = VALUES(returned), "
                "fetched_at = CURRENT_TIMESTAMP",
                params,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s: fetch reconcile failed: %s", table, _db_error(exc))


def expire_fetch_state(table: str, symbols: Iterable[str]) -> None:
    """Forget the last fetch of ``symbols`` so the next read goes to FMP.

    Used by ``refresh=True`` before it fetches: if that refresh fails or
    returns nothing, the stored rows stay (#1302) but are no longer treated
    as fresh. Best effort: a failure is logged, not raised.
    """
    symbols = list(symbols)
    if not symbols:
        return
    marks = ", ".join(["%s"] * len(symbols))
    try:
        execute_query(
            f"DELETE FROM {FETCH_STATE_TABLE} "  # noqa: S608
            f"WHERE table_name = %s AND symbol IN ({marks})",
            (table, *symbols),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s: fetch-state expiry failed: %s", table, _db_error(exc))


def _decode(payload: Any) -> dict[str, Any] | None:
    if not payload:
        return None
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return None
    return payload


def _fetch_state(
    table: str, symbol: str, periods: tuple[str, ...], max_age_seconds: int
) -> dict | None:
    """Last fetch of a segment; ``fresh`` is computed on the database clock."""
    try:
        rows = execute_query(
            "SELECT requested, returned, "  # noqa: S608
            "(fetched_at >= CURRENT_TIMESTAMP - INTERVAL %s SECOND) AS fresh "
            f"FROM {FETCH_STATE_TABLE} "
            "WHERE table_name = %s AND symbol = %s AND segment = %s",
            (int(max_age_seconds), table, symbol, _segment_label(periods)),
        )
    except Exception:  # noqa: BLE001 - no state yet means "not known"
        return None
    return rows[0] if rows else None


_MISS, _EMPTY, _HIT = "miss", "empty", "hit"


def _segment_status(
    table: str,
    symbol: str,
    periods: tuple[str, ...],
    *,
    limit: int,
    stored: int,
    max_age_seconds: int,
) -> str:
    """Classify a segment against its last fetch: miss, empty or hit.

    The last successful fetch must be within the refresh interval (database
    clock) and must have covered the request: either it asked for at least
    ``limit`` rows, or it got fewer rows than it asked for (that is all FMP
    has). A fetch that returned no rows makes the segment EMPTY: it is
    answered with no rows, never with older stored ones.
    """
    state = _fetch_state(table, symbol, periods, max_age_seconds)
    if not state or not int(state.get("fresh") or 0):
        return _MISS
    requested, returned = int(state["requested"]), int(state["returned"])
    if returned == 0:
        # FMP has nothing for this segment (e.g. no TTM row for an ETF).
        return _EMPTY
    if requested >= limit:
        need = min(limit, returned)
    elif returned < requested:
        need = returned
    else:
        return _MISS
    return _HIT if need <= stored else _MISS


# Two rows of one (period, fiscalYear, currency) whose dates are closer than
# this are one corrected period; further apart they are real dual-FY rows
# (a fiscal-year-end change).
_CORRECTION_WINDOW_DAYS = 14


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _currency(payload: dict[str, Any]) -> str:
    return str(payload.get("reportedCurrency") or payload.get("currency") or "")


def dedupe_corrected_periods(
    entries: list[tuple[dict[str, Any], Any]],
) -> list[dict[str, Any]]:
    """Collapse corrected/restated periods on read; nothing is deleted (#1415).

    ``entries`` are ``(payload, cached_at)`` newest date first. Rows with the
    same period and ``fiscalYear`` whose dates lie within
    ``_CORRECTION_WINDOW_DAYS`` are one fiscal period; the newest ``cached_at``
    wins, then ``acceptedDate``, ``filingDate`` and a content tiebreak. An
    empty or missing currency matches any currency (FMP filled it in later),
    but two different non-empty currencies are separate rows. Rows without a
    ``fiscalYear`` or a parsable date are never merged. Output is newest date
    first.
    """
    groups: dict[tuple, list[list[tuple[dict[str, Any], Any]]]] = {}
    for entry in entries:
        payload = entry[0]
        day = _day(payload.get("date"))
        fiscal_year = payload.get("fiscalYear")
        if fiscal_year in (None, "") or day is None:
            groups.setdefault(("solo", id(payload)), []).append([entry])
            continue
        currency = _currency(payload)
        key = (payload.get("period"), str(fiscal_year))
        for cluster in groups.setdefault(key, []):
            currencies = {c for m in cluster if (c := _currency(m[0]))}
            if (not currency or not currencies or currency in currencies) and any(
                abs((day - (_day(m[0].get("date")) or day)).days)
                < _CORRECTION_WINDOW_DAYS
                for m in cluster
            ):
                cluster.append(entry)
                break
        else:
            groups[key].append([entry])

    def _rank(entry: tuple[dict[str, Any], Any]) -> tuple[str, str, str, str]:
        payload, cached_at = entry
        return (
            str(cached_at or ""),
            str(payload.get("acceptedDate") or ""),
            str(payload.get("filingDate") or ""),
            json.dumps(payload, sort_keys=True, default=str),
        )

    winners = [
        max(cluster, key=_rank)[0]
        for clusters in groups.values()
        for cluster in clusters
    ]
    return sorted(winners, key=lambda p: str(p.get("date") or ""), reverse=True)


def read_statement_cache(
    table: str,
    symbol: str,
    segments: Iterable[Segment],
    refresh_after: timedelta,
    *,
    allow_stale: bool = False,
) -> list[dict[str, Any]] | None:
    """Read stored statement rows for one symbol (#1303).

    Each segment is answered from the newest ``limit`` rows stored for its
    periods. Without ``allow_stale`` the cache answers only when, for every
    segment, the last successful fetch ran within ``refresh_after`` and
    covered this request (see :func:`_segment_status`); otherwise it
    returns ``None`` (a miss) and the caller asks FMP. ``[]`` is an answer:
    FMP was asked and had nothing, so the caller must not refetch (#1415).
    With ``allow_stale`` it returns whatever is stored (the last good copy,
    used when FMP fails) and never ``None``.
    """
    safe_identifier(table)
    max_age = int(refresh_after.total_seconds())
    out: list[dict[str, Any]] = []
    for periods, limit in segments:
        marks = ", ".join(["%s"] * len(periods))
        # No SQL LIMIT: corrected periods are collapsed first (#1415), so
        # the window must count distinct fiscal periods, not stored rows.
        rows = execute_query(
            f"SELECT data_json, cached_at FROM {table} "  # noqa: S608
            f"WHERE symbol = %s AND period IN ({marks}) AND is_valid = TRUE "
            "ORDER BY date DESC",
            (symbol, *periods),
        )
        payloads = dedupe_corrected_periods(
            [
                (p, r.get("cached_at"))
                for r in rows or []
                if (p := _decode(r.get("data_json")))
            ]
        )[: int(limit)]
        if not allow_stale:
            status = _segment_status(
                table,
                symbol,
                periods,
                limit=limit,
                stored=len(payloads),
                max_age_seconds=max_age,
            )
            if status == _MISS:
                return None
            if status == _EMPTY:
                continue
        out.extend(payloads)
    return out


# ---------------------------------------------------------------------------
# Stale fallback shared by every durable reader.
# ---------------------------------------------------------------------------


def order_by_request(
    rows: list[dict[str, Any]], symbols: list[str]
) -> list[dict[str, Any]]:
    """Order ``rows`` like the requested ``symbols`` (#1415).

    The match ignores case and surrounding blanks (request ``aapl``, stored
    ``AAPL``); a row whose symbol was not requested sorts last instead of
    raising ``ValueError``. The sort is stable.
    """
    rank: dict[str, int] = {}
    for index, name in enumerate(symbols):
        rank.setdefault(str(name).strip().upper(), index)
    return sorted(
        rows,
        key=lambda row: rank.get(str(row.get("symbol", "")).strip().upper(), len(rank)),
    )


def serve_stored_rows(
    label: str,
    symbols: Iterable[str],
    read_stored: Callable[[str], list[dict[str, Any]]],
    reason: str,
    *,
    warn_uncovered: bool = True,
) -> list[dict[str, Any]]:
    """Return the stored rows for ``symbols`` after FMP failed to refresh them.

    Logs one WARNING naming the symbols served from storage and one naming
    the symbols that have neither fresh nor stored rows. ``reason`` is an
    exception type name or a short phrase, never an upstream message (those
    can carry the request URL and API key).
    """
    served: list[dict[str, Any]] = []
    names: list[str] = []
    uncovered: list[str] = []
    for symbol in symbols:
        try:
            rows = read_stored(symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "%s: stored-row read for %s failed: %s",
                label,
                symbol,
                type(exc).__name__,
            )
            rows = []
        if rows:
            served.extend(rows)
            names.append(symbol)
        else:
            uncovered.append(symbol)
    if names:
        logger.warning(
            "%s: FMP refresh failed (%s); serving the last stored rows for %s",
            label,
            reason,
            ", ".join(names),
        )
    if uncovered and warn_uncovered:
        logger.warning(
            "%s: FMP refresh failed (%s); no fresh or stored rows for %s",
            label,
            reason,
            ", ".join(uncovered),
        )
    return served


def serve_stored_or_raise(
    label: str,
    symbols: Iterable[str],
    read_stored: Callable[[str], list[dict[str, Any]]],
    exc: BaseException,
) -> list[dict[str, Any]]:
    """After an FMP error: stored rows for every symbol, or re-raise ``exc``.

    The stale fallback applies only when every requested symbol has stored
    rows; otherwise the original error propagates (the contract before
    #1302), after a WARNING naming the symbols without rows. A key or plan
    rejection (:func:`is_auth_error`) always propagates.
    """
    if is_auth_error(exc):
        logger.warning(
            "%s: FMP rejected the API key or plan; stored rows are not served",
            label,
        )
        raise exc
    symbols = list(symbols)
    served: list[dict[str, Any]] = []
    uncovered: list[str] = []
    for symbol in symbols:
        try:
            rows = read_stored(symbol)
        except Exception as read_exc:  # noqa: BLE001
            logger.warning(
                "%s: stored-row read for %s failed: %s",
                label,
                symbol,
                type(read_exc).__name__,
            )
            rows = []
        if rows:
            served.extend(rows)
        else:
            uncovered.append(symbol)
    if uncovered:
        logger.warning(
            "%s: FMP refresh failed (%s); no fresh or stored rows for %s",
            label,
            type(exc).__name__,
            ", ".join(uncovered),
        )
        raise exc
    logger.warning(
        "%s: FMP refresh failed (%s); serving the last stored rows for %s",
        label,
        type(exc).__name__,
        ", ".join(symbols),
    )
    return served


def symbols_missing_from(
    symbols: Iterable[str], records: Iterable[dict[str, Any]]
) -> list[str]:
    """Return the requested symbols that have no record in ``records``."""
    returned = {str(r.get("symbol") or "").strip().upper() for r in records}
    return [s for s in symbols if s.strip().upper() not in returned]
