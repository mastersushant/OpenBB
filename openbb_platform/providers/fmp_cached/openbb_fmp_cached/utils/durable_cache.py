"""Durable fmp_cached tables: refresh-after reads, stale fallback, history (#1302, #1303).

The nine durable tables (the five statement tables, ``etf_holdings``,
``equity_profile``, ``equity_peers`` and ``institutional_ownership``) are never
pruned. Their reader TTL is a *refresh-after* interval: once it has passed the
reader asks FMP again, and if FMP fails the reader serves the stored rows with
a WARNING (last good copy wins).

The five statement tables also keep history. Rows are keyed by
``(symbol, period, date)``: a refresh adds new periods, overwrites a restated
period and keeps every older period. :func:`ensure_statement_history_key` is
the one-time migration that adds that key to existing tables.
"""

from __future__ import annotations

import logging
import threading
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

STATEMENT_HISTORY_TABLES: frozenset[str] = frozenset(
    {
        "balance_sheet",
        "cash_flow",
        "income_statement",
        "key_metrics",
        "financial_ratios",
    }
)
STATEMENT_KEY_COLUMNS: tuple[str, ...] = ("symbol", "period", "date")
STATEMENT_KEY_NAME = "uk_symbol_period_date"
DEFAULT_STATEMENT_LIMIT = 5
TTM_PERIOD = "TTM"
_QUARTERS: tuple[str, ...] = ("Q1", "Q2", "Q3", "Q4")
_DEDUPE_DELETE_BATCH = 500
_MYSQL_DUPLICATE_KEY_NAME = 1061

_KEY_READY: set[str] = set()
_KEY_LOCK = threading.Lock()

# A segment is (stored period values, number of rows the caller needs).
Segment = tuple[tuple[str, ...], int]


def statement_migration_version(table: str) -> str:
    """Return the ``schema_version`` label of the history-key migration."""
    return f"gh-1303-{table}-uk-symbol-period-date"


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


def metric_segments(period: str | None, ttm: str, limit: int | None) -> list[Segment]:
    """Segments for key metrics and ratios, which mix one TTM row with periods."""
    periodic: Segment = (statement_periods(period), limit or DEFAULT_STATEMENT_LIMIT)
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


# ---------------------------------------------------------------------------
# One-time migration: UNIQUE (symbol, period, date) on the statement tables.
# ---------------------------------------------------------------------------


def _has_history_key(table: str) -> bool:
    """Return True when a unique index covers exactly (symbol, period, date)."""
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
    return set(STATEMENT_KEY_COLUMNS) in unique.values()


def _dedupe_statement_rows(table: str) -> int:
    """Delete duplicate (symbol, period, date) rows, keeping the newest copy.

    The newest copy is the one with the latest ``cached_at`` (a NULL counts
    as oldest); ties go to the highest ``id``. Deterministic and safe to
    re-run: a table without duplicates loses nothing.
    """
    newest_wins = (
        "COALESCE(newer.cached_at, '1970-01-01 00:00:00') > "
        "COALESCE(older.cached_at, '1970-01-01 00:00:00') OR "
        "(COALESCE(newer.cached_at, '1970-01-01 00:00:00') = "
        "COALESCE(older.cached_at, '1970-01-01 00:00:00') AND newer.id > older.id)"
    )
    doomed = execute_query(
        f"SELECT DISTINCT older.id AS id FROM {table} older "  # noqa: S608
        f"JOIN {table} newer ON older.symbol = newer.symbol "
        "AND older.period = newer.period AND older.date = newer.date "
        f"AND ({newest_wins})"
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


def ensure_statement_history_key(table: str) -> bool:
    """Add UNIQUE (symbol, period, date) to a statement table, once (#1303).

    Steps: skip when this process already confirmed the key or the migration
    is recorded in ``schema_version``; otherwise remove duplicate rows
    (newest ``cached_at`` per key wins), add the key and record the
    migration. Every step is idempotent, so a failed run is retried on the
    next call.

    Returns True when the key is in place. When it returns False, callers
    must not write: without the key an upsert would add duplicate rows.
    """
    if table not in STATEMENT_HISTORY_TABLES:
        raise ValueError(f"{table!r} is not a statement history table")
    safe_identifier(table)
    version = statement_migration_version(table)
    with _KEY_LOCK:
        if table in _KEY_READY:
            return True
        try:
            if migration_ran(version):
                _KEY_READY.add(table)
                return True
            removed = 0
            if not _has_history_key(table):
                removed = _dedupe_statement_rows(table)
                try:
                    execute_query(
                        f"ALTER TABLE {table} ADD UNIQUE KEY "  # noqa: S608
                        f"{STATEMENT_KEY_NAME} ({', '.join(STATEMENT_KEY_COLUMNS)})"
                    )
                except Exception as exc:  # noqa: BLE001
                    code = exc.args[0] if exc.args else None
                    if code != _MYSQL_DUPLICATE_KEY_NAME:
                        raise
                logger.info(
                    "%s: added UNIQUE (symbol, period, date); removed %d "
                    "duplicate rows (#1303)",
                    table,
                    removed,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "%s: history-key migration failed (%s); cache writes are "
                "skipped until it succeeds (#1303)",
                table,
                type(exc).__name__,
            )
            return False
        record_migration(version, notes=f"removed {removed} duplicate rows")
        _KEY_READY.add(table)
        return True


def _reset_statement_key_flags_for_tests() -> None:
    """Test-only: forget which tables this process has migrated."""
    with _KEY_LOCK:
        _KEY_READY.clear()


# ---------------------------------------------------------------------------
# Statement writes and reads.
# ---------------------------------------------------------------------------


def upsert_statement_rows(
    table: str, rows: list[dict[str, Any]], *, columns: Sequence[str]
) -> int:
    """Insert or update statement rows keyed by (symbol, period, date).

    A new period is added, a stored period is overwritten (restatement) and
    every other stored period is left alone. Rows without a symbol, period
    or date cannot be keyed and are skipped with a WARNING.
    """
    if table not in STATEMENT_HISTORY_TABLES:
        raise ValueError(f"{table!r} is not a statement history table")
    for column in (table, *columns):
        safe_identifier(column)
    missing = [c for c in STATEMENT_KEY_COLUMNS if c not in columns]
    if missing:
        raise ValueError(f"upsert_statement_rows needs key columns {missing}")
    keyed = [r for r in rows if all(r.get(c) for c in STATEMENT_KEY_COLUMNS)]
    if len(keyed) < len(rows):
        logger.warning(
            "%s: skipped %d of %d rows without symbol, period or date",
            table,
            len(rows) - len(keyed),
            len(rows),
        )
    if not keyed:
        return 0
    updates = ", ".join(
        f"{c} = VALUES({c})" for c in columns if c not in STATEMENT_KEY_COLUMNS
    )
    # VALUES(col) matches the provider's other upserts; MySQL 9 reports it as
    # deprecated (warning 1287) but still supports it.
    query = (
        f"INSERT INTO {table} ({', '.join(columns)}) "  # noqa: S608
        f"VALUES ({', '.join(['%s'] * len(columns))}) "
        f"ON DUPLICATE KEY UPDATE {updates + ', ' if updates else ''}"
        "is_valid = TRUE, cached_at = CURRENT_TIMESTAMP"
    )
    return int(execute_many(query, [tuple(r[c] for c in columns) for r in keyed]) or 0)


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
        import json  # pylint: disable=import-outside-toplevel

        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            return None
    return payload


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
    segment holds at least ``limit`` rows and the newest copy in it was
    written within ``refresh_after``; otherwise it returns ``[]`` and the
    caller asks FMP. With ``allow_stale`` it returns whatever is stored (the
    last good copy, used when FMP fails).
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
            if len(payloads) < limit or not stamps or max(stamps) < cutoff:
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

    Logs one WARNING naming the symbols served from storage. ``reason`` is
    an exception type name or a short phrase, never an upstream message
    (those can carry the request URL and API key).
    """
    served: list[dict[str, Any]] = []
    names: list[str] = []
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
            continue
        if rows:
            served.extend(rows)
            names.append(symbol)
    if names:
        logger.warning(
            "%s: FMP refresh failed (%s); serving the last stored rows for %s",
            label,
            reason,
            ", ".join(names),
        )
    return served


def symbols_missing_from(
    symbols: Iterable[str], records: Iterable[dict[str, Any]]
) -> list[str]:
    """Return the requested symbols that have no record in ``records``."""
    returned = {str(r.get("symbol") or "").strip().upper() for r in records}
    return [s for s in symbols if s.strip().upper() not in returned]
