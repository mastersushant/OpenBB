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
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from .database import (
    execute_many,
    execute_query,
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
MIGRATION_RETRY_SECONDS = 600
_QUARTERS: tuple[str, ...] = ("Q1", "Q2", "Q3", "Q4")
_DEDUPE_DELETE_BATCH = 500
_MYSQL_DUPLICATE_KEY_NAME = 1061

_KEY_READY: set[str] = set()
_KEY_FAILED_AT: dict[str, float] = {}
_KEY_LOCK = threading.Lock()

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


def stored_period(item: dict[str, Any], override: str | None = None) -> str | None:
    """Return the period value to store for one FMP record."""
    if override:
        return override
    value = item.get("fiscal_period") or item.get("period")
    return str(value).strip().upper() if value else None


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
    with _KEY_LOCK:
        if table in _KEY_READY:
            return True
        failed_at = _KEY_FAILED_AT.get(table)
        if failed_at is not None and time.monotonic() - failed_at < (
            MIGRATION_RETRY_SECONDS
        ):
            return False
        try:
            if migration_ran(version):
                execute_query(_FETCH_STATE_DDL)
                removed = None
            else:
                removed = _migrate_history_key(table)
        except Exception as exc:  # noqa: BLE001
            _KEY_FAILED_AT[table] = time.monotonic()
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
        _KEY_FAILED_AT.pop(table, None)
        _KEY_READY.add(table)
        return True


def _reset_statement_key_flags_for_tests() -> None:
    """Test-only: forget which tables this process has migrated or failed."""
    with _KEY_LOCK:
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
    every other stored period is left alone. The TTM row is a rolling
    snapshot: after the upsert only the newest TTM row per symbol is kept.
    Rows missing a key column cannot be keyed and are skipped with a WARNING.
    """
    _, key_columns = _key(table)
    for column in (table, *columns):
        safe_identifier(column)
    missing = [c for c in key_columns if c not in columns]
    if missing:
        raise ValueError(f"upsert_statement_rows needs key columns {missing}")
    keyed = [r for r in rows if all(r.get(c) for c in key_columns)]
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
    for row in keyed:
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


def record_fetch_counts(
    table: str,
    symbols: Iterable[str],
    segments: Iterable[Segment],
    records: list[dict[str, Any]],
    period: str | None = None,
) -> None:
    """Remember how many rows FMP returned per symbol and period set.

    Lets :func:`read_statement_cache` answer a company that has fewer periods
    than ``limit`` from the cache. Best effort: a failure is logged, not
    raised.
    """
    safe_identifier(table)
    params = []
    for symbol in symbols:
        mine = [
            r
            for r in records
            if str(r.get("symbol") or "").strip().upper() == symbol.strip().upper()
        ]
        for periods, limit in segments:
            count = sum(1 for r in mine if stored_period(r, period) in periods)
            params.append((table, symbol, _segment_label(periods), int(limit), count))
    if not params:
        return
    try:
        execute_many(
            f"INSERT INTO {FETCH_STATE_TABLE} "  # noqa: S608
            "(table_name, symbol, segment, requested, returned) "
            "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
            "requested = VALUES(requested), returned = VALUES(returned), "
            "fetched_at = CURRENT_TIMESTAMP",
            params,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s: fetch-state write failed: %s", table, _db_error(exc))


def _as_datetime(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _decode(payload: Any) -> dict[str, Any] | None:
    if not payload:
        return None
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return None
    return payload


def _fetch_state(table: str, symbol: str, periods: tuple[str, ...]) -> dict | None:
    try:
        rows = execute_query(
            f"SELECT requested, returned, fetched_at FROM {FETCH_STATE_TABLE} "  # noqa: S608
            "WHERE table_name = %s AND symbol = %s AND segment = %s",
            (table, symbol, _segment_label(periods)),
        )
    except Exception:  # noqa: BLE001 - no state yet means "not known"
        return None
    return rows[0] if rows else None


def _segment_complete(
    table: str,
    symbol: str,
    periods: tuple[str, ...],
    *,
    limit: int,
    stored: int,
    cutoff: datetime,
) -> bool:
    """Return True when ``stored`` rows answer ``limit`` (enough, or all FMP has)."""
    if stored >= limit:
        return True
    state = _fetch_state(table, symbol, periods)
    if not state:
        return False
    requested, returned = int(state["requested"]), int(state["returned"])
    fetched_at = _as_datetime(state.get("fetched_at"))
    # FMP returned fewer rows than it was asked for, so that is all it has.
    return (
        0 < returned < requested
        and stored >= returned
        and fetched_at is not None
        and fetched_at >= cutoff
    )


def read_statement_cache(
    table: str,
    symbol: str,
    segments: Iterable[Segment],
    refresh_after: timedelta,
    *,
    allow_stale: bool = False,
) -> list[dict[str, Any]]:
    """Read stored statement rows for one symbol (#1303).

    Each segment is answered from the newest ``limit`` rows stored for its
    periods. Without ``allow_stale`` the cache answers only when every
    segment is complete (at least ``limit`` rows, or every row FMP had at
    the last fetch) and its newest copy was written within ``refresh_after``;
    otherwise it returns ``[]`` and the caller asks FMP. With
    ``allow_stale`` it returns whatever is stored (the last good copy, used
    when FMP fails).
    """
    safe_identifier(table)
    cutoff = datetime.now() - refresh_after
    out: list[dict[str, Any]] = []
    for periods, limit in segments:
        marks = ", ".join(["%s"] * len(periods))
        rows = execute_query(
            f"SELECT data_json, cached_at FROM {table} "  # noqa: S608
            f"WHERE symbol = %s AND period IN ({marks}) AND is_valid = TRUE "
            "ORDER BY date DESC LIMIT %s",
            (symbol, *periods, int(limit)),
        )
        payloads = [p for p in (_decode(r.get("data_json")) for r in rows or []) if p]
        if not allow_stale:
            stamps = [s for s in (_as_datetime(r.get("cached_at")) for r in rows) if s]
            if not stamps or max(stamps) < cutoff:
                return []
            if not _segment_complete(
                table, symbol, periods, limit=limit, stored=len(payloads), cutoff=cutoff
            ):
                return []
        out.extend(payloads)
    return out


# ---------------------------------------------------------------------------
# Stale fallback shared by every durable reader.
# ---------------------------------------------------------------------------


def serve_stored_rows(
    label: str,
    symbols: Iterable[str],
    read_stored: Callable[[str], list[dict[str, Any]]],
    reason: str,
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
    if uncovered:
        logger.warning(
            "%s: FMP refresh failed (%s); no fresh or stored rows for %s",
            label,
            reason,
            ", ".join(uncovered),
        )
    return served


def symbols_missing_from(
    symbols: Iterable[str], records: Iterable[dict[str, Any]]
) -> list[str]:
    """Return the requested symbols that have no record in ``records``."""
    returned = {str(r.get("symbol") or "").strip().upper() for r in records}
    return [s for s in symbols if s.strip().upper() not in returned]
