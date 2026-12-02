"""Add held-symbol + time-window indexes to the fmp_cached news / filings tables (#189).

New databases get the indexes from the table DDL in
``openbb_fmp_cached/utils/cache_schema.py``. Existing tables are changed only
by this explicit script, never at import or server startup.

Dry run (the default) prints the state and the DDL, and writes nothing::

    python scripts/fmp_cached_migrate_news_indexes.py [--database <name>]

Apply::

    python scripts/fmp_cached_migrate_news_indexes.py --apply --database <name>

Indexes (column order follows the only SQL read path on these tables,
``DatabaseManager.get_stored_data`` in ``utils/cache_manager.py``:
``WHERE symbol = %s AND is_valid = TRUE ORDER BY date DESC``; equality
columns first, then ``date`` so a ``date >= since`` window and the
descending sort are served by a backward range scan with no filesort)::

    company_news     idx_company_news_symbol_valid_date     (symbol, is_valid, date)
    company_filings  idx_company_filings_symbol_valid_date  (symbol, is_valid, date)
    world_news       idx_world_news_valid_date              (is_valid, date)

The tables use the generic flattened DDL: there is no ``published_at`` or
``form_type`` column, so those are not indexed (the issue's wording assumed
them). An index is never added when its table or one of its columns is missing.

Each statement is an online ``ALTER TABLE ... ADD INDEX ... ALGORITHM=INPLACE,
LOCK=NONE``: reads and writes continue, and it fails fast instead of copying the
table. ``SHOW INDEX`` is checked first, so the script is idempotent: an index
that already exists (by name, or any index that leads with the same columns)
is skipped. A same-named index with different columns aborts before any write.

All statements, including ``SET SESSION lock_wait_timeout``, run on ONE
connection from fmp_cached's pool (session variables only apply to the
connection they were set on). ``SET STATEMENT ... FOR`` is MariaDB-only and is
not used. No row is ever changed or deleted. Only the database name is logged.
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("fmp_cached_migrate_news_indexes")

INDEXES: dict[str, tuple[str, tuple[str, ...]]] = {
    "company_news": (
        "idx_company_news_symbol_valid_date",
        ("symbol", "is_valid", "date"),
    ),
    "company_filings": (
        "idx_company_filings_symbol_valid_date",
        ("symbol", "is_valid", "date"),
    ),
    "world_news": ("idx_world_news_valid_date", ("is_valid", "date")),
}
LOCK_WAIT_TIMEOUT_S = 30
ER_SPECIFIC_ACCESS_DENIED = 1227  # PROCESS privilege missing (fmp_user)


class MigrationAborted(RuntimeError):
    """The migration stopped without changing any table."""


def add_index_sql(table: str, name: str, cols: tuple[str, ...]) -> str:
    """DDL: online, concurrent reads and writes allowed."""
    return (
        f"ALTER TABLE {table} ADD INDEX {name} ({', '.join(cols)}), "
        "ALGORITHM=INPLACE, LOCK=NONE"
    )


def table_exists(db: Any, table: str) -> bool:
    """Return True when the table exists in the current database."""
    rows = db.query(
        "SELECT 1 AS n FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table,),
    )
    return bool(rows)


def table_columns(db: Any, table: str) -> set[str]:
    """Column names of ``table``."""
    return {r["Field"] for r in db.query(f"SHOW COLUMNS FROM {table}")}


def existing_indexes(db: Any, table: str) -> dict[str, tuple[str, ...]]:
    """``SHOW INDEX``: index name -> ordered column tuple."""
    seqs: dict[str, list[tuple[int, str]]] = {}
    for r in db.query(f"SHOW INDEX FROM {table}"):
        seqs.setdefault(r["Key_name"], []).append(
            (int(r["Seq_in_index"]), r["Column_name"])
        )
    return {name: tuple(c for _, c in sorted(cols)) for name, cols in seqs.items()}


def index_state(db: Any, table: str, name: str, cols: tuple[str, ...]) -> str:
    """``present`` / ``missing`` / ``conflict`` from a fresh ``SHOW INDEX``."""
    found = existing_indexes(db, table)
    if any(have[: len(cols)] == cols for have in found.values()):
        return "present"
    if name in found:
        return "conflict"
    return "missing"


def plan(db: Any) -> list[tuple[str, str, str]]:
    """Inspect every table; returns ``(table, status, detail)`` rows."""
    out = []
    for table, (name, cols) in INDEXES.items():
        if not table_exists(db, table):
            out.append((table, "table missing", "created with the index on first use"))
            continue
        absent = [c for c in cols if c not in table_columns(db, table)]
        if absent:
            out.append((table, f"columns missing ({', '.join(absent)})", "skipped"))
            continue
        state = index_state(db, table, name, cols)
        out.append((table, state, name))
    return out


def open_transactions(db: Any) -> int | None:
    """Open InnoDB transactions (they hold metadata locks); None if unreadable.

    Needs the PROCESS privilege; fmp_user lacks it, so MySQL error 1227 only
    drops this informational line. Any other error is raised.
    """
    try:
        rows = db.query("SELECT COUNT(*) AS n FROM information_schema.innodb_trx")
    except Exception as exc:  # pylint: disable=broad-except
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        if code == ER_SPECIFIC_ACCESS_DENIED:
            return None
        raise
    return int(next(iter(rows[0].values())) or 0) if rows else 0


def apply(db: Any, rows: list[tuple[str, str, str]]) -> list[str]:
    """Add each missing index on the session connection. Returns added names."""
    todo = [t for t, status, _ in rows if status == "missing"]
    if not todo:
        return []
    db.execute(f"SET SESSION lock_wait_timeout = {LOCK_WAIT_TIMEOUT_S}")
    added = []
    for table in todo:
        name, cols = INDEXES[table]
        state = index_state(db, table, name, cols)  # SHOW INDEX right before ALTER
        if state == "present":
            continue
        if state == "conflict":
            raise MigrationAborted(f"{table}: index {name} exists with other columns")
        db.execute(add_index_sql(table, name, cols))
        if index_state(db, table, name, cols) != "present":
            raise MigrationAborted(f"{table}: {name} still missing after the ALTER")
        added.append(name)
    return added


class FmpCachedDb:
    """One dedicated connection from fmp_cached's pool and scoped config."""

    def __init__(self) -> None:
        # pylint: disable-next=import-outside-toplevel
        from openbb_fmp_cached.utils import database  # noqa: PLC0415

        self._db = database
        self._cm: Any = None
        self._conn: Any = None

    def connect(self, database: str | None) -> None:
        """Pin ``--database`` via the ContextVar, then open the one connection."""
        if database:
            self._db._database_override.set(  # pylint: disable=protected-access
                self._db.safe_identifier(database)
            )
        self._cm = self._db.get_connection_pool().get_connection()
        self._conn = self._cm.__enter__()  # pylint: disable=unnecessary-dunder-call

    def close(self) -> None:
        """Close the connection (the pool's context manager closes it)."""
        if self._cm is not None:
            cm, self._cm, self._conn = self._cm, None, None
            cm.__exit__(None, None, None)

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        """Run a read on the session connection."""
        with self._conn.cursor() as cursor:
            cursor.execute(sql, params)
            return list(cursor.fetchall() or [])

    def execute(self, sql: str) -> None:
        """Run a write on the session connection."""
        with self._conn.cursor() as cursor:
            cursor.execute(sql)

    def verify(self, database: str | None) -> str:
        """Check the connection resolves to ``--database`` or abort."""
        rows = self.query("SELECT DATABASE() AS db")
        resolved = rows[0].get("db") if rows else None
        logger.info("target database: %s", resolved)
        if database and resolved != database:
            raise MigrationAborted(
                f"--database {database!r} resolves to {resolved!r}; aborting"
            )
        return str(resolved)


def main(
    argv: list[str] | None = None,
    db_factory: Callable[[], Any] = FmpCachedDb,
) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only (default)")
    mode.add_argument("--apply", action="store_true", help="add the missing indexes")
    parser.add_argument("--database", help="database name (required with --apply)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.apply and not args.database:
        parser.error("--apply requires --database <name>")
    db = db_factory()
    try:
        db.connect(args.database)
        db.verify(args.database)
        trx = open_transactions(db)
        print(
            "open InnoDB transactions: "
            f"{'unknown (no PROCESS privilege)' if trx is None else trx}"
        )
        rows = plan(db)
        for table, status, detail in rows:
            print(f"{table}: {status} [{detail}]")
        conflicts = [t for t, status, _ in rows if status == "conflict"]
        if conflicts:
            raise MigrationAborted(
                f"same-named index with other columns on {', '.join(conflicts)}"
            )
        if not args.apply:
            for table, status, _ in rows:
                if status == "missing":
                    print(f"would run: {add_index_sql(table, *INDEXES[table])}")
            print("dry run: nothing written")
            return 0
        added = apply(db, rows)
        print(f"result: added {', '.join(added) if added else 'nothing (all present)'}")
    except MigrationAborted as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 2
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
