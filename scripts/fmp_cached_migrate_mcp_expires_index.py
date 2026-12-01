"""Add the ``expires_at`` index to an existing ``fmp_mcp_ephemeral`` (#1422).

New databases get the index from the table DDL. Existing tables are changed
only by this explicit script, never at import or server startup.

Dry run (the default) prints the state and the DDL, and writes nothing::

    python scripts/fmp_cached_migrate_mcp_expires_index.py [--database <name>]

Apply::

    python scripts/fmp_cached_migrate_mcp_expires_index.py --apply --database <name>

The statement is an online ``ALTER TABLE ... ADD INDEX ... ALGORITHM=INPLACE,
LOCK=NONE``: reads and writes continue, and it fails fast instead of copying
the table. It is idempotent: when an index already leads with ``expires_at``
nothing is run. The index serves ``DELETE ... WHERE expires_at < %s``.

No row is ever changed or deleted. Only the database name is logged.

The one intended exception to "never at startup": on SQLite the MCP store's
``create_tables`` runs ``CREATE INDEX IF NOT EXISTS`` for existing files. That
is local, cheap and idempotent; MySQL is never altered at startup.
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("fmp_cached_migrate_mcp_expires_index")

TABLE = "fmp_mcp_ephemeral"
INDEX = "idx_fmp_mcp_ephemeral_expires_at"
LOCK_WAIT_TIMEOUT_S = 30


class MigrationAborted(RuntimeError):
    """The migration stopped without changing the table."""


def add_index_sql() -> str:
    """DDL: online, concurrent reads and writes allowed."""
    return (
        f"ALTER TABLE {TABLE} ADD INDEX {INDEX} (expires_at), "
        "ALGORITHM=INPLACE, LOCK=NONE"
    )


def table_exists(db: Any) -> bool:
    """Return True when the table exists in the current database."""
    rows = db.query(
        "SELECT 1 AS n FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (TABLE,),
    )
    return bool(rows)


def has_expires_index(db: Any) -> bool:
    """Return True if any index already has ``expires_at`` as its first column."""
    rows = db.query(
        "SELECT INDEX_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
        "AND COLUMN_NAME = 'expires_at' AND SEQ_IN_INDEX = 1",
        (TABLE,),
    )
    return bool(rows)


def open_transactions(db: Any) -> int | None:
    """Open InnoDB transactions (they hold metadata locks); None if unreadable.

    Needs the PROCESS privilege; a least-privilege user lacks it, so a refusal
    only drops this informational line.
    """
    try:
        rows = db.query("SELECT COUNT(*) AS n FROM information_schema.innodb_trx")
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        return None
    return int(next(iter(rows[0].values())) or 0) if rows else 0


def apply(db: Any) -> str:
    """Add the index when absent. Returns ``"added"`` or ``"present"``."""
    if has_expires_index(db):
        logger.info("index on expires_at already present; nothing to do")
        return "present"
    # One connection: a session variable only applies to the connection it was set on.
    db.execute_session(
        [f"SET SESSION lock_wait_timeout = {LOCK_WAIT_TIMEOUT_S}", add_index_sql()]
    )
    if not has_expires_index(db):
        raise MigrationAborted("the index is still missing after the ALTER")
    return "added"


class FmpCachedDb:
    """Database backed by fmp_cached's connection helpers."""

    def __init__(self) -> None:
        # pylint: disable-next=import-outside-toplevel
        from openbb_fmp_cached.utils import database  # noqa: PLC0415

        self._db = database

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        """Run a SELECT."""
        return list(self._db.execute_query(sql, params) or [])

    def execute_session(self, statements: list[str]) -> None:
        """Run statements in order on ONE connection (session state carries).

        The connection comes from fmp_cached's pool, so the pinned database and
        scoped config apply; ``execute_query`` would open a new one per call.
        """
        pool = self._db.get_connection_pool()
        with pool.get_connection() as conn, conn.cursor() as cursor:
            for sql in statements:
                cursor.execute(sql)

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
        return str(resolved)


def main(
    argv: list[str] | None = None,
    db_factory: Callable[[], Any] = FmpCachedDb,
) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only (default)")
    mode.add_argument("--apply", action="store_true", help="add the index")
    parser.add_argument("--database", help="database name (required with --apply)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.apply and not args.database:
        parser.error("--apply requires --database <name>")
    db = db_factory()
    try:
        db.pin(args.database)
        if not table_exists(db):
            print(f"{TABLE} does not exist; new tables are created with the index")
            return 0
        present = has_expires_index(db)
        trx = open_transactions(db)
        print(
            f"expires_at index: {'present' if present else 'missing'}; open InnoDB "
            f"transactions: {'unknown (no PROCESS privilege)' if trx is None else trx}"
        )
        if not args.apply:
            if not present:
                print(f"would run: {add_index_sql()}")
            print("dry run: nothing written")
            return 0
        print(f"result: {apply(db)}")
    except MigrationAborted as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
