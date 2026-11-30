"""UTC bar keys for cached intraday rows (#1386).

Pure helpers and SQL used by ``models.equity_intraday_historical``: the
naive New York -> UTC mapping that keeps the DST fall-back hours apart, and
detection of the table's ``ts_utc`` migration state. The runtime never
alters the table; ``scripts/fmp_cached_migrate_intraday_utc.py`` does.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from openbb_fmp_cached.utils.database import _database_override, execute_query

logger = logging.getLogger(__name__)

_NEW_YORK = ZoneInfo("America/New_York")

# Old-schema write: omits ``ts_utc``. Only valid while the column is absent.
# After the key swap ``ts_utc`` is NOT NULL with no DEFAULT, and the
# migration script refuses to run unless sql_mode is strict, so an old
# process running this INSERT fails (MySQL error 1364) instead of writing
# 0000-00-00 and letting ON DUPLICATE KEY overwrite another bar.
_UPSERT_SQL = """
    INSERT INTO equity_intraday_historical
        (symbol, interval_type, ts, open_price, high_price, low_price,
         close_price, volume, is_extended, is_valid)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
    ON DUPLICATE KEY UPDATE
        open_price = VALUES(open_price),
        high_price = VALUES(high_price),
        low_price = VALUES(low_price),
        close_price = VALUES(close_price),
        volume = VALUES(volume),
        is_extended = VALUES(is_extended),
        is_valid = TRUE,
        updated_at = CURRENT_TIMESTAMP
    """

# Mid-migration the unique key is still the naive ``ts``: a repeat hour
# overwrites the row, so ``ts_utc`` is rewritten with it to stay consistent.
_UPSERT_SQL_UTC = """
    INSERT INTO equity_intraday_historical
        (symbol, interval_type, ts, open_price, high_price, low_price,
         close_price, volume, is_extended, is_valid, ts_utc)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, %s)
    ON DUPLICATE KEY UPDATE
        open_price = VALUES(open_price),
        high_price = VALUES(high_price),
        low_price = VALUES(low_price),
        close_price = VALUES(close_price),
        volume = VALUES(volume),
        is_extended = VALUES(is_extended),
        ts_utc = VALUES(ts_utc),
        is_valid = TRUE,
        updated_at = CURRENT_TIMESTAMP
    """

_TS_UTC_STATE_SQL = """
    SELECT IS_NULLABLE FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE()
      AND TABLE_NAME = 'equity_intraday_historical'
      AND COLUMN_NAME = 'ts_utc'
    """

# Databases already migrated (terminal state, never rechecked). The old and
# mid-migration states are rechecked on every call so a running process picks
# up the migration without a restart.
_UTC_READY_DATABASES: set[str | None] = set()


class TsUtcStateUnknown(RuntimeError):
    """The ``ts_utc`` schema state could not be read; refuse to write (#1386)."""


def _schema_query(sql: str) -> Any:
    """Run a schema lookup through its own seam, apart from the bar queries."""
    return execute_query(sql)


def _ts_utc_state() -> str:
    """Return the ``ts_utc`` migration state of the table (#1386).

    ``"old"``: no ``ts_utc`` column. ``"mid"``: the column exists and is
    nullable (unique key still on ``ts``). ``"utc"``: migrated, the column is
    NOT NULL and the unique key is ``(symbol, interval_type, ts_utc)``. The
    runtime never alters the table; the migration script does.

    Fails closed: if the check itself fails, raise ``TsUtcStateUnknown``
    rather than guess "old" (an old-mode INSERT omits ``ts_utc``, which on a
    migrated table either errors or, on a non-strict server, overwrites
    another bar).
    """
    database = _database_override.get()
    if database in _UTC_READY_DATABASES:
        return "utc"
    try:
        rows = _schema_query(_TS_UTC_STATE_SQL)
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("ts_utc state check failed; refusing to guess: %s", exc)
        raise TsUtcStateUnknown(str(exc)) from exc
    row = rows[0] if isinstance(rows, (list, tuple)) and rows else None
    nullable = (
        row.get("IS_NULLABLE", row.get("is_nullable"))
        if isinstance(row, dict)
        else None
    )
    if nullable == "NO":
        _UTC_READY_DATABASES.add(database)
        return "utc"
    return "mid" if nullable == "YES" else "old"


def _ts_utc_read_state() -> str:
    """``_ts_utc_state`` for reads: an unknown state reads in old mode.

    Old-mode reads never touch ``ts_utc``, so they are safe on any schema;
    only writes must fail closed.
    """
    try:
        return _ts_utc_state()
    except TsUtcStateUnknown:
        return "old"


def _utc_sort_key(row: dict[str, Any]) -> datetime:
    """``COALESCE(ts_utc, ts read as the first, daylight-time occurrence)``."""
    value = row.get("ts_utc")
    if isinstance(value, datetime):
        return value
    return (
        row["ts"]
        .replace(tzinfo=_NEW_YORK, fold=0)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def _to_bars(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert DB rows to the fetcher's bar dicts (``ts_utc`` is not exposed)."""

    def number(value: Any) -> float | None:
        return float(value) if value is not None else None

    return [
        {
            "symbol": row["symbol"],
            "interval": row["interval_type"],
            "date": row["ts"],
            "open": number(row["open_price"]),
            "high": number(row["high_price"]),
            "low": number(row["low_price"]),
            "close": number(row["close_price"]),
            "volume": int(row["volume"]) if row["volume"] is not None else None,
            "is_extended": bool(row["is_extended"]),
        }
        for row in rows
    ]


def _parse_ts(value: Any) -> Any:
    """Parse FMP's naive New York ``YYYY-MM-DD HH:MM:SS`` bar start."""
    if isinstance(value, str):
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    return value


def _is_ambiguous(value: datetime) -> bool:
    """Return True for New York wall-clock times that occur twice (fall-back)."""
    first = value.replace(tzinfo=_NEW_YORK, fold=0).utcoffset()
    second = value.replace(tzinfo=_NEW_YORK, fold=1).utcoffset()
    return first != second


def _is_nonexistent(value: datetime) -> bool:
    """Return True for New York wall-clock times skipped at spring-forward.

    Such a time (e.g. 02:30 on the March transition day) round-trips through
    UTC to a different wall clock; read as daylight time it would land on
    the 03:xx bar's instant and overwrite it under the UTC key.
    """
    aware = value.replace(tzinfo=_NEW_YORK)
    back = aware.astimezone(timezone.utc).astimezone(_NEW_YORK)
    return back.replace(tzinfo=None) != value


def _utc_keys(stamps: list[datetime]) -> list[datetime]:
    """Map naive New York bar starts to naive UTC instants (#1386).

    The repeated fall-back hour is resolved by response order: FMP sends a
    time-ordered series, so within one fall-back night the clock running
    backwards (or repeating) marks the start of the second, standard-time
    hour. Bars before that point, or with no earlier repeat in the batch,
    keep the first (daylight-time) reading.
    """
    order = list(range(len(stamps)))
    if len(stamps) > 1 and stamps[0] > stamps[-1]:
        order.reverse()
    folds = [0] * len(stamps)
    second_hour_dates: set = set()
    prev: datetime | None = None
    for i in order:
        ts = stamps[i]
        if _is_ambiguous(ts):
            if ts.date() in second_hour_dates:
                folds[i] = 1
            elif (
                prev is not None
                and prev.date() == ts.date()
                and _is_ambiguous(prev)
                and ts <= prev
            ):
                second_hour_dates.add(ts.date())
                folds[i] = 1
        prev = ts
    return [
        ts.replace(tzinfo=_NEW_YORK, fold=fold)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
        for ts, fold in zip(stamps, folds)
    ]
