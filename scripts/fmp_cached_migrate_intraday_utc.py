"""Migrate ``equity_intraday_historical`` to the UTC unique key (#1386).

Dry run (the default) prints counts only and writes nothing::

    python scripts/fmp_cached_migrate_intraday_utc.py [--database <name>]

Apply (take a mysqldump of the table first)::

    python scripts/fmp_cached_migrate_intraday_utc.py --apply --database <name>

Steps, each idempotent and resumable:

1. add a nullable ``ts_utc DATETIME(0)`` column if it is missing;
2. backfill ``ts_utc`` in primary-key batches (``WHERE ts_utc IS NULL``),
   reading every naive New York ``ts`` as its first (daylight-time)
   occurrence, computed in Python;
3. abort if any two rows share ``(symbol, interval_type, ts_utc)``;
4. bound the metadata-lock wait (``lock_wait_timeout``), re-check NULLs and
   collisions, then swap the unique key to ``(symbol, interval_type,
   ts_utc)`` and make ``ts_utc`` NOT NULL (no DEFAULT) in one ``ALTER``.

``--apply`` refuses to run unless the server's sql_mode is strict. Stop every
fmp_cached writer and deploy the new code first (see the design doc runbook).

No row is ever deleted. Only the database name is logged.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from zoneinfo import ZoneInfo

logger = logging.getLogger("fmp_cached_migrate_intraday_utc")

TABLE = "equity_intraday_historical"
OLD_UNIQUE = "unique_symbol_interval_ts"
NEW_UNIQUE = "unique_symbol_interval_ts_utc"
TS_INDEX = "idx_symbol_interval_ts"
NEW_YORK = ZoneInfo("America/New_York")
BACKUP_REMINDER = (
    "Before --apply, back up the table, e.g. "
    f"mysqldump --single-transaction <database> {TABLE} > {TABLE}-pre-1386.sql"
)


class MigrationAborted(RuntimeError):
    """The migration stopped before changing the unique key."""


class Db(Protocol):
    """The two DB calls the migration needs (fmp_cached's helpers fit)."""

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        """Run a SELECT and return dict rows."""

    def execute(self, sql: str, params: tuple = ()) -> int:
        """Run a statement and return the affected row count."""

    def execute_many(self, sql: str, params_list: list[tuple]) -> int:
        """Run one statement for many parameter tuples."""

    def session(self) -> AbstractContextManager[Any]:
        """Run every statement inside the block on one dedicated connection."""


def to_utc(ts: datetime) -> datetime:
    """Naive New York bar start -> naive UTC, first occurrence when repeated."""
    return (
        ts.replace(tzinfo=NEW_YORK, fold=0)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def transition_hours(year: int) -> tuple[datetime, datetime]:
    """Return (spring-forward missing hour, fall-back repeated hour) starts."""
    found: list[datetime] = []
    point = datetime(year, 1, 1)
    offset = point.replace(tzinfo=NEW_YORK).utcoffset()
    while point.year == year and len(found) < 2:
        nxt = point + timedelta(hours=1)
        nxt_offset = nxt.replace(tzinfo=NEW_YORK).utcoffset()
        if nxt_offset != offset:
            # Spring: 02:00 does not exist. Fall: 01:00 happens twice. Either
            # way the hour starting at ``point`` is the odd one.
            found.append(point)
            offset = nxt_offset
        point = nxt
    return found[0], found[1]


def _count(rows: Sequence[dict[str, Any]]) -> int:
    if not rows:
        return 0
    value = next(iter(rows[0].values()))
    return int(value or 0)


def column_state(db: Db) -> str:
    """Return ``"absent"``, ``"nullable"`` or ``"not_null"`` for ``ts_utc``."""
    rows = db.query(
        "SELECT IS_NULLABLE FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
        "AND COLUMN_NAME = 'ts_utc'",
        (TABLE,),
    )
    if not rows:
        return "absent"
    nullable = rows[0].get("IS_NULLABLE", rows[0].get("is_nullable"))
    return "not_null" if nullable == "NO" else "nullable"


def index_names(db: Db) -> set[str]:
    """Return the index names on the table."""
    rows = db.query(
        "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (TABLE,),
    )
    return {str(r.get("INDEX_NAME", r.get("index_name"))) for r in rows}


def year_range(db: Db) -> range:
    """Years spanned by ``ts`` (empty when the table is empty)."""
    rows = db.query(f"SELECT MIN(ts) AS lo, MAX(ts) AS hi FROM {TABLE}")  # nosec B608
    lo = rows[0].get("lo") if rows else None
    hi = rows[0].get("hi") if rows else None
    if not isinstance(lo, datetime) or not isinstance(hi, datetime):
        return range(0)
    return range(lo.year, hi.year + 1)


def _rows_between(db: Db, start: datetime, end: datetime) -> list[dict[str, Any]]:
    return db.query(
        f"SELECT symbol, interval_type, ts FROM {TABLE} "  # nosec B608
        "WHERE ts >= %s AND ts < %s",
        (start, end),
    )


def count_between(db: Db, start: datetime, end: datetime) -> int:
    """Count rows with ``start <= ts < end``."""
    return _count(
        db.query(
            f"SELECT COUNT(*) AS n FROM {TABLE} "  # nosec B608
            "WHERE ts >= %s AND ts < %s",
            (start, end),
        )
    )


def count_null(db: Db, state: str) -> int:
    """Rows still without ``ts_utc`` (every row when the column is absent)."""
    where = "" if state == "absent" else " WHERE ts_utc IS NULL"
    return _count(db.query(f"SELECT COUNT(*) AS n FROM {TABLE}{where}"))  # nosec B608


def count_duplicate_keys(db: Db) -> int:
    """Groups of rows already sharing ``(symbol, interval_type, ts_utc)``."""
    return _count(
        db.query(
            "SELECT COUNT(*) AS n FROM (SELECT symbol, interval_type, ts_utc "  # nosec B608
            f"FROM {TABLE} WHERE ts_utc IS NOT NULL "
            "GROUP BY symbol, interval_type, ts_utc HAVING COUNT(*) > 1) dup"
        )
    )


def projected_collisions(db: Db, years: range) -> int:
    """Rows the backfill would map onto another row's UTC instant.

    Only a non-existent spring-forward time (02:xx) can do that: read as
    daylight time it lands on the 03:xx bar of the same series.
    """
    hits = 0
    for year in years:
        spring, _ = transition_hours(year)
        for row in _rows_between(db, spring, spring + timedelta(hours=1)):
            twin = row["ts"] + timedelta(hours=1)
            hits += _count(
                db.query(
                    f"SELECT COUNT(*) AS n FROM {TABLE} "  # nosec B608
                    "WHERE symbol = %s AND interval_type = %s AND ts = %s",
                    (row["symbol"], row["interval_type"], twin),
                )
            )
    return hits


@dataclass
class Report:
    """Dry-run counts (no row data)."""

    state: str
    null_rows: int
    fallback_hour_rows: int
    collisions: int


def survey(db: Db) -> Report:
    """Count what the migration would do. Read-only."""
    state = column_state(db)
    years = year_range(db)
    fallback = sum(
        count_between(db, hour, hour + timedelta(hours=1))
        for hour in (transition_hours(y)[1] for y in years)
    )
    collisions = projected_collisions(db, years)
    if state != "absent":
        collisions += count_duplicate_keys(db)
    return Report(state, count_null(db, state), fallback, collisions)


def add_column_sql() -> str:
    """DDL for step 1: online, concurrent reads and writes allowed."""
    return (
        f"ALTER TABLE {TABLE} ADD COLUMN ts_utc DATETIME(0) NULL AFTER ts"
        ", ALGORITHM=INPLACE, LOCK=NONE"
    )


def swap_key_sql(has_ts_index: bool) -> str:
    """DDL for step 4: one statement, so the table always has a unique key.

    ``ts_utc`` becomes NOT NULL with no DEFAULT: under strict sql_mode an
    INSERT that omits it fails (error 1364) instead of writing 0000-00-00.
    ``ALGORITHM=INPLACE`` fails fast rather than silently copying the table.
    ``LOCK=SHARED`` (reads allowed, writes blocked while the unique key is
    built) instead of ``LOCK=NONE``: no write can slip a NULL or a duplicate
    in between the pre-swap re-check and the end of the build. Any row that
    did would make the ALTER fail as a whole, leaving the old key in place.
    """
    parts = [
        f"ADD UNIQUE KEY {NEW_UNIQUE} (symbol, interval_type, ts_utc)",
        f"DROP INDEX {OLD_UNIQUE}",
        "MODIFY COLUMN ts_utc DATETIME(0) NOT NULL",
        "ALGORITHM=INPLACE, LOCK=SHARED",
    ]
    if not has_ts_index:
        parts.insert(1, f"ADD INDEX {TS_INDEX} (symbol, interval_type, ts)")
    return f"ALTER TABLE {TABLE} " + ", ".join(parts)


STRICT_MODES = ("STRICT_TRANS_TABLES", "STRICT_ALL_TABLES")
LOCK_WAIT_TIMEOUT_S = 30


def strict_sql_mode(db: Db) -> bool:
    """Return True if the global sql_mode is strict (what writers get)."""
    rows = db.query("SELECT @@GLOBAL.sql_mode AS m")
    mode = str(rows[0].get("m") or "") if rows else ""
    return any(m in mode.upper().split(",") for m in STRICT_MODES)


ER_SPECIFIC_ACCESS_DENIED = 1227  # missing PROCESS privilege


def _mysql_errno(exc: BaseException) -> int | None:
    """Return the MySQL error code of a driver exception, if it has one."""
    code = getattr(exc, "errno", None)
    if code is None and exc.args:
        code = exc.args[0]
    return code if isinstance(code, int) else None


def open_transactions(db: Db) -> int | None:
    """Count open InnoDB transactions (read-only; they hold metadata locks).

    Returns None when the user lacks the PROCESS privilege (error 1227); the
    operator must then check as an admin. Any other error propagates.
    """
    try:
        return _count(
            db.query("SELECT COUNT(*) AS n FROM information_schema.innodb_trx")
        )
    except Exception as exc:  # noqa: BLE001
        if _mysql_errno(exc) == ER_SPECIFIC_ACCESS_DENIED:
            return None
        raise


def swap_key(db: Db) -> None:
    """Step 4: re-check, then swap the key (same session as ``apply``)."""
    remaining = count_null(db, "nullable")
    if remaining:
        raise MigrationAborted(
            f"{remaining} row(s) still have ts_utc NULL; a writer is still "
            "running old code. Stop every fmp_cached writer and rerun --apply."
        )
    duplicates = count_duplicate_keys(db)
    if duplicates:
        raise MigrationAborted(
            f"{duplicates} (symbol, interval_type, ts_utc) collision group(s); "
            "the unique key was NOT changed. Resolve them and rerun --apply."
        )
    db.execute(swap_key_sql(TS_INDEX in index_names(db)))


def _null_batches(db: Db, batch_size: int) -> Iterator[list[dict[str, Any]]]:
    last_id = 0
    while True:
        rows = db.query(
            f"SELECT id, ts FROM {TABLE} "  # nosec B608
            "WHERE ts_utc IS NULL AND id > %s ORDER BY id LIMIT %s",
            (last_id, batch_size),
        )
        if not rows:
            return
        yield rows
        last_id = int(rows[-1]["id"])


def backfill(db: Db, batch_size: int) -> int:
    """Fill ``ts_utc`` where NULL. Resumable: a rerun picks up the NULLs."""
    done = 0
    for rows in _null_batches(db, batch_size):
        db.execute_many(
            f"UPDATE {TABLE} SET ts_utc = %s WHERE id = %s AND ts_utc IS NULL",  # nosec B608
            [(to_utc(r["ts"]), r["id"]) for r in rows],
        )
        done += len(rows)
        logger.info("backfilled %d row(s)", done)
    return done


def apply(db: Db, batch_size: int) -> str:
    """Run steps 1-4. Returns the final column state.

    Call it inside ``db.session()``: ``SET SESSION`` binds only the connection
    it runs on, so the timeout, the re-checks and every ALTER share one.
    """
    state = column_state(db)
    if state == "not_null":
        logger.info("already migrated; nothing to do")
        return state
    db.execute(f"SET SESSION lock_wait_timeout = {LOCK_WAIT_TIMEOUT_S}")
    if state == "absent":
        db.execute(add_column_sql())
        logger.info("added column ts_utc")
    backfill(db, batch_size)
    # Rows written by an old process during the backfill: one more pass.
    backfill(db, batch_size)
    swap_key(db)
    logger.info("unique key is now (symbol, interval_type, ts_utc)")
    return column_state(db)


class FmpCachedDb:
    """``Db`` backed by fmp_cached's connection helpers.

    Outside ``session()`` each call takes a new pooled connection (fine for
    read-only SELECTs). Inside it, every call runs on one connection.
    """

    _conn: Any = None
    _pinned: str | None = None

    def __init__(self) -> None:
        from openbb_fmp_cached.utils import database  # noqa: PLC0415

        self._db = database

    @contextmanager
    def session(self) -> Iterator[FmpCachedDb]:
        """Hold one connection from fmp_cached's pool (same config, pinned
        database), verify the database on it, and close it on exit.
        """
        if self._conn is not None:
            raise RuntimeError("session already open")
        with self._db.get_connection_pool().get_connection() as conn:
            self._conn = conn
            try:
                rows = self.query("SELECT DATABASE() AS db")
                resolved = rows[0].get("db") if rows else None
                if self._pinned and resolved != self._pinned:
                    raise MigrationAborted(
                        f"session database {resolved!r} is not the pinned "
                        f"{self._pinned!r}; aborting"
                    )
                yield self
            finally:
                self._conn = None

    def _run(self, sql: str, params: Any, many: bool = False) -> Any:
        with self._conn.cursor() as cursor:
            if many:
                cursor.executemany(sql, params)
                return cursor.rowcount
            cursor.execute(sql, params)
            if sql.strip().upper().startswith("SELECT"):
                return cursor.fetchall()
            return cursor.rowcount

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        """Run a SELECT."""
        if self._conn is not None:
            return list(self._run(sql, params) or [])
        return list(self._db.execute_query(sql, params) or [])

    def execute(self, sql: str, params: tuple = ()) -> int:
        """Run a statement."""
        if self._conn is not None:
            return int(self._run(sql, params) or 0)
        return int(self._db.execute_query(sql, params) or 0)

    def execute_many(self, sql: str, params_list: list[tuple]) -> int:
        """Run a statement per parameter tuple."""
        if self._conn is not None:
            return int(self._run(sql, params_list, many=True) or 0)
        return int(self._db.execute_many(sql, params_list) or 0)

    def pin(self, database: str | None) -> str:
        """Pin ``--database`` via the ContextVar, then verify it or abort."""
        if database:
            self._db._database_override.set(  # pylint: disable=protected-access
                self._db.safe_identifier(database)
            )
        rows = self.query("SELECT DATABASE() AS db")
        resolved = rows[0].get("db") if rows else None
        logger.info("target database: %s", resolved)
        if database and resolved != database:
            raise MigrationAborted(
                f"--database {database!r} resolves to {resolved!r}; aborting"
            )
        self._pinned = database or None
        return str(resolved)


def main(
    argv: list[str] | None = None,
    db_factory: Callable[[], Any] = FmpCachedDb,
) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="counts only (default)")
    mode.add_argument("--apply", action="store_true", help="run the migration")
    parser.add_argument("--database", help="database name (required with --apply)")
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument(
        "--confirm-no-open-transactions",
        action="store_true",
        help="with --apply: you checked innodb_trx as an admin (needed when "
        "this user lacks the PROCESS privilege)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.apply and not args.database:
        parser.error("--apply requires --database <name>")
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    print(BACKUP_REMINDER)
    db = db_factory()
    try:
        db.pin(args.database)
        report = survey(db)
        print(
            f"ts_utc column: {report.state}; rows with ts_utc NULL: "
            f"{report.null_rows}; fall-back-hour rows: {report.fallback_hour_rows}; "
            f"potential collisions: {report.collisions}"
        )
        strict = strict_sql_mode(db)
        trx = open_transactions(db)
        trx_text = (
            "unknown (needs PROCESS privilege; check as an admin)"
            if trx is None
            else str(trx)
        )
        print(
            f"strict sql_mode: {'yes' if strict else 'NO'}; "
            f"open InnoDB transactions: {trx_text}"
        )
        if not args.apply:
            print("dry run: nothing written")
            return 0
        if not strict:
            raise MigrationAborted(
                "the server's sql_mode has neither STRICT_TRANS_TABLES nor "
                "STRICT_ALL_TABLES; an old writer's INSERT would then store "
                "ts_utc = 0000-00-00 and overwrite another bar. Enable strict "
                "mode (SET PERSIST sql_mode=...) and rerun; nothing changed"
            )
        if trx is None:
            if not args.confirm_no_open_transactions:
                raise MigrationAborted(
                    "cannot count open InnoDB transactions (needs PROCESS "
                    "privilege). Check as an admin: SELECT COUNT(*) FROM "
                    "information_schema.innodb_trx; then rerun with "
                    "--confirm-no-open-transactions; nothing changed"
                )
            logger.info("open transactions unknown; operator confirmed none")
        elif trx > 0:
            raise MigrationAborted(
                f"{trx} open InnoDB transaction(s); let them finish; " "nothing changed"
            )
        else:
            logger.info("no open InnoDB transactions")
        if report.collisions:
            raise MigrationAborted(
                f"{report.collisions} potential collision(s); nothing changed"
            )
        with db.session():
            final = apply(db, args.batch_size)
        print(f"final ts_utc state: {final}")
    except MigrationAborted as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
