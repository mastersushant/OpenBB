"""Publish targets for accepted imports (#1488).

SQL text is built only from module constants and ``%s`` placeholders; values
are always bound parameters (hence the S608 suppressions).

``sandbox`` (the default) is a SQLite file in the evidence store's
``staging/`` with the same tables as the live MySQL schema, so the wizard can
be demonstrated end to end without touching the live database. ``mysql`` is
the live target; it is used only when the owner sets
``IMPORT_WIZARD_PUBLISH_TARGET=mysql`` and ``IMPORT_WIZARD_MYSQL_DATABASE``.
The live target never runs DDL: ``bank_transactions`` is created by the
owner with ``migrate_bank_transactions --apply`` and the Fidelity history
tables (#1495) with ``migrate_fidelity_history --apply``.

Both targets reuse ``parse_fidelity_positions``' SQL (``INSERT_SQL``,
``INSERT_ACCOUNT_OWNER_SQL`` and the per-snapshot ``portfolio_basket``
rebuild). Every publish is one transaction; rows already present are
skipped inside that transaction, so a retry never double-imports.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterable, Sequence
from typing import Any

from portfolio_utils.parse_fidelity_positions import (
    INSERT_ACCOUNT_OWNER_SQL,
    INSERT_SQL,
    _rebuild_portfolio_basket_for_snapshot,
)

from .account_register import DDL_SQLITE as REGISTER_DDL_SQLITE
from .config_store import CONFIG_SANDBOX_DDL
from .importers import (
    BANK_TABLE,
    HISTORY_TABLES,
    POSITIONS_TABLE,
    position_key,
)
from .migrate_fidelity_history import (
    DDL as HISTORY_DDL,
    ddl_columns,
)
from .migrate_report_runs import REPORT_SANDBOX_DDL

PROVENANCE_COLUMNS = (
    "source_file_sha256",
    "source_line",
    "import_receipt_id",
    "importer",
    "importer_version",
)
# Columns each Fidelity history table is published with (#1495), in DDL order.
HISTORY_COLUMNS: dict[str, tuple[str, ...]] = {
    table: tuple(ddl_columns(HISTORY_DDL[table])) for table in HISTORY_TABLES
}
INSERT_HISTORY_SQL = {  # nosec B608 - constant identifiers
    table: f"INSERT IGNORE INTO {table} ({', '.join(cols)}) "  # noqa: S608
    f"VALUES ({', '.join(['%s'] * len(cols))})"
    for table, cols in HISTORY_COLUMNS.items()
}

BANK_COLUMNS = (
    "institution",
    "account_type",
    "account_name",
    "posted_date",
    "description",
    "payee",
    "amount",
    "running_balance",
    "reference_number",
    "currency",
    "txn_fingerprint",
    "source_file_sha256",
    "source_line",
    "import_receipt_id",
    "importer",
    "importer_version",
)
INSERT_BANK_SQL = (  # nosec B608 - constant identifiers
    f"INSERT IGNORE INTO {BANK_TABLE} ({', '.join(BANK_COLUMNS)}) "  # noqa: S608
    f"VALUES ({', '.join(['%s'] * len(BANK_COLUMNS))})"
)
POSITION_COLUMNS = (
    "snapshot_date",
    "account_name",
    "basket_name",
    "symbol",
    "description",
    "acquired",
    "term",
    "total_gain_loss",
    "pct_gain_loss",
    "current_value",
    "quantity",
    "avg_cost_basis",
    "cost_basis_total",
    "transfer_avail_date",
    "share_source",
    "grant_date",
)

SANDBOX_DDL: tuple[str, ...] = (
    (
        """CREATE TABLE IF NOT EXISTS Portfolio_Positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        snapshot_date TEXT NULL, account_name TEXT NOT NULL DEFAULT '',
        basket_name TEXT NOT NULL DEFAULT '', symbol TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '', acquired TEXT NULL,
        term TEXT NOT NULL DEFAULT '', total_gain_loss REAL NOT NULL DEFAULT 0,
        pct_gain_loss REAL NOT NULL DEFAULT 0, current_value REAL NOT NULL DEFAULT 0,
        quantity REAL NOT NULL DEFAULT 0, avg_cost_basis REAL NOT NULL DEFAULT 0,
        cost_basis_total REAL NOT NULL DEFAULT 0, transfer_avail_date TEXT NULL,
        share_source TEXT NOT NULL DEFAULT '', grant_date TEXT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS Account_Owner (
        id INTEGER PRIMARY KEY AUTOINCREMENT, account_name TEXT NOT NULL,
        owner TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (account_name, owner))""",
        """CREATE TABLE IF NOT EXISTS portfolio_basket (
        id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot_date TEXT NOT NULL,
        symbol TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        total_quantity REAL NOT NULL DEFAULT 0, total_cost_basis REAL NOT NULL DEFAULT 0,
        total_current_value REAL NOT NULL DEFAULT 0, total_gain_loss REAL NOT NULL DEFAULT 0,
        pct_return REAL NOT NULL DEFAULT 0, portfolio_weight_pct REAL NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (snapshot_date, symbol))""",
        f"""CREATE TABLE IF NOT EXISTS {BANK_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT, institution TEXT NOT NULL,
        account_type TEXT NOT NULL, account_name TEXT NOT NULL,
        posted_date TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        payee TEXT NOT NULL DEFAULT '', amount TEXT NOT NULL,
        running_balance TEXT NULL, reference_number TEXT NOT NULL DEFAULT '',
        currency TEXT NOT NULL DEFAULT 'USD', txn_fingerprint TEXT NOT NULL UNIQUE,
        source_file_sha256 TEXT NOT NULL, source_line INTEGER NOT NULL,
        import_receipt_id TEXT NOT NULL, importer TEXT NOT NULL,
        importer_version TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    )
    + CONFIG_SANDBOX_DDL
    # The owner's account register (#1492) lives beside the facts in the sandbox.
    + (REGISTER_DDL_SQLITE,)
    # Advisor report runs and their input manifests (#1516).
    + REPORT_SANDBOX_DDL
)


def _sqlite_history_ddl(table: str) -> str:
    """SQLite twin of a history table: same columns and NOT NULLs, values as TEXT.

    Amounts stay exact decimal strings in the sandbox; readers convert them
    with ``Decimal``. ``fingerprint`` is UNIQUE as in MySQL.
    """
    cols = []
    for line in HISTORY_DDL[table].splitlines()[1:]:
        words = line.split()
        if not words or words[0] not in HISTORY_COLUMNS[table]:
            continue
        name = words[0]
        kind = "INTEGER" if name == "source_line" else "TEXT"
        null = "NOT NULL" if "NOT NULL" in line.split("--")[0] else "NULL"
        unique = " UNIQUE" if name == "fingerprint" else ""
        cols.append(f"{name} {kind} {null}{unique}")
    body = ", ".join(
        ["id INTEGER PRIMARY KEY AUTOINCREMENT", *cols]
        + ["created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"]
    )
    return f"CREATE TABLE IF NOT EXISTS {table} ({body})"


SANDBOX_DDL = SANDBOX_DDL + tuple(_sqlite_history_ddl(t) for t in HISTORY_TABLES)


class PublishError(RuntimeError):
    """Publishing failed; the transaction was rolled back."""


class _SqliteCursor:
    """Translate the MySQL-flavoured SQL we reuse into SQLite syntax."""

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self._cursor = cursor

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        sql = sql.replace("%s", "?").replace("INSERT IGNORE", "INSERT OR IGNORE")
        return self._cursor.execute(sql, tuple(params))

    def fetchall(self) -> list[Any]:
        return self._cursor.fetchall()

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount


def _chunks(items: list[Any], size: int = 500) -> Iterable[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


class SqlTarget:
    """A publish target over a DB-API connection factory."""

    def __init__(self, name: str, connect: Any, dialect: str) -> None:
        self.name = name
        self._connect = connect
        self.dialect = dialect

    def _cursor(self, conn: Any) -> Any:
        cur = conn.cursor()
        return _SqliteCursor(cur) if self.dialect == "sqlite" else cur

    def connect(self) -> Any:
        """Open a connection (callers commit/close; used by ``config_store``)."""
        return self._connect()

    def cursor(self, conn: Any) -> Any:
        """Return a cursor that takes ``%s`` placeholders on either dialect."""
        return self._cursor(conn)

    # -- reads (preview) ------------------------------------------------------
    def read_rows(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        """Run one read-only query (``%s`` placeholders) and return its rows."""
        conn = self._connect()
        try:
            cur = self._cursor(conn)
            cur.execute(sql, params)
            return [tuple(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def account_owners(self) -> list[tuple[str, str]]:
        """``(account_name, owner)`` rows of ``Account_Owner``."""
        conn = self._connect()
        try:
            cur = self._cursor(conn)
            cur.execute("SELECT account_name, owner FROM Account_Owner")
            return [(str(a), str(o)) for a, o in cur.fetchall()]
        finally:
            conn.close()

    def _existing_positions(self, cur: Any, snapshots: list[str]) -> set[tuple]:
        found: set[tuple] = set()
        for chunk in _chunks(snapshots):
            marks = ", ".join(["%s"] * len(chunk))
            cur.execute(
                "SELECT snapshot_date, account_name, symbol, acquired, quantity "  # noqa: S608
                f"FROM {POSITIONS_TABLE} WHERE snapshot_date IN ({marks})",
                chunk,
            )
            for snap, acct, sym, acq, qty in cur.fetchall():
                found.add(
                    position_key(
                        {
                            "snapshot_date": str(snap),
                            "account_name": acct,
                            "symbol": sym,
                            "acquired": str(acq) if acq else "",
                            "quantity": qty,
                        }
                    )
                )
        return found

    def _existing_fingerprints(self, cur: Any, fps: list[str]) -> set[str]:
        found: set[str] = set()
        for chunk in _chunks(fps):
            marks = ", ".join(["%s"] * len(chunk))
            cur.execute(
                f"SELECT txn_fingerprint FROM {BANK_TABLE} "  # noqa: S608
                f"WHERE txn_fingerprint IN ({marks})",
                chunk,
            )
            found.update(str(r[0]) for r in cur.fetchall())
        return found

    def existing(
        self, snapshots: list[str], fingerprints: list[str]
    ) -> tuple[set[tuple], set[str]]:
        """Natural keys already published (positions, bank fingerprints)."""
        conn = self._connect()
        try:
            cur = self._cursor(conn)
            positions = self._existing_positions(cur, snapshots) if snapshots else set()
            fps = (
                self._existing_fingerprints(cur, fingerprints)
                if fingerprints
                else set()
            )
            return positions, fps
        finally:
            conn.close()

    def existing_history(self, table: str, fingerprints: list[str]) -> set[str]:
        """Fingerprints of ``table`` (a Fidelity history table) already published."""
        if table not in HISTORY_COLUMNS:
            raise ValueError("not a history table")
        found: set[str] = set()
        if not fingerprints:
            return found
        conn = self._connect()
        try:
            cur = self._cursor(conn)
            for chunk in _chunks(fingerprints):
                marks = ", ".join(["%s"] * len(chunk))
                cur.execute(
                    f"SELECT fingerprint FROM {table} "  # noqa: S608
                    f"WHERE fingerprint IN ({marks})",
                    chunk,
                )
                found.update(str(r[0]) for r in cur.fetchall())
        finally:
            conn.close()
        return found

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        """Run a read-only SELECT built from constants and ``%s`` placeholders."""
        if not sql.lstrip().upper().startswith("SELECT"):
            raise ValueError("query() runs SELECT statements only")
        conn = self._connect()
        try:
            cur = self._cursor(conn)
            cur.execute(sql, params)
            return [tuple(r) for r in cur.fetchall()]
        finally:
            conn.close()

    # -- write (accept) -------------------------------------------------------
    def publish(
        self,
        positions: list[dict[str, Any]],
        bank_rows: list[dict[str, Any]],
        owner_links: list[tuple[str, str]],
        history: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, dict[str, int]]:
        """Insert everything in ONE transaction; skip rows already present."""
        counts = {
            POSITIONS_TABLE: {"inserted": 0, "skipped_duplicate": 0},
            BANK_TABLE: {"inserted": 0, "skipped_duplicate": 0},
            "Account_Owner": {"inserted": 0, "skipped_duplicate": 0},
            "portfolio_basket": {"rebuilt_snapshots": 0},
        }
        history = {t: rows for t, rows in (history or {}).items() if rows}
        for table in history:
            if table not in HISTORY_COLUMNS:
                raise PublishError("unknown history table")
            counts[table] = {"inserted": 0, "skipped_duplicate": 0}
        conn = self._connect()
        try:
            cur = self._cursor(conn)
            for account_name, owner in owner_links:
                cur.execute(INSERT_ACCOUNT_OWNER_SQL, (account_name, owner))
                key = "inserted" if cur.rowcount > 0 else "skipped_duplicate"
                counts["Account_Owner"][key] += 1
            snapshots = sorted({str(p["snapshot_date"]) for p in positions})
            present = self._existing_positions(cur, snapshots) if snapshots else set()
            for row in positions:
                key = position_key(row)
                if key in present:
                    counts[POSITIONS_TABLE]["skipped_duplicate"] += 1
                    continue
                present.add(key)
                cur.execute(INSERT_SQL, tuple(row[c] for c in POSITION_COLUMNS))
                counts[POSITIONS_TABLE]["inserted"] += 1
            for snapshot in snapshots:
                _rebuild_portfolio_basket_for_snapshot(cur, snapshot)
                counts["portfolio_basket"]["rebuilt_snapshots"] += 1
            for row in bank_rows:
                cur.execute(INSERT_BANK_SQL, tuple(row[c] for c in BANK_COLUMNS))
                key = "inserted" if cur.rowcount > 0 else "skipped_duplicate"
                counts[BANK_TABLE][key] += 1
            for table, rows in history.items():
                cols = HISTORY_COLUMNS[table]
                for row in rows:
                    cur.execute(INSERT_HISTORY_SQL[table], tuple(row[c] for c in cols))
                    key = "inserted" if cur.rowcount > 0 else "skipped_duplicate"
                    counts[table][key] += 1
            conn.commit()
        except Exception as exc:
            conn.rollback()
            raise PublishError(f"publish rolled back ({type(exc).__name__})") from exc
        finally:
            conn.close()
        return counts


def sandbox_target(path: str) -> SqlTarget:
    """SQLite sandbox with the live tables' shape (created on first use)."""

    def connect() -> sqlite3.Connection:
        conn = sqlite3.connect(path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        for ddl in SANDBOX_DDL:
            conn.execute(ddl)
        conn.commit()
        return conn

    return SqlTarget("sandbox", connect, "sqlite")


def mysql_target(database: str) -> SqlTarget:
    """Return the live MySQL target (DB_HOST/DB_PORT/DB_USER/DB_PASSWORD from the env)."""
    if not database:
        raise PublishError("IMPORT_WIZARD_MYSQL_DATABASE is not set")

    def connect() -> Any:
        import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        return pymysql.connect(
            host=os.environ.get("DB_HOST", "127.0.0.1"),
            port=int(os.environ.get("DB_PORT", "3306")),
            user=os.environ.get("DB_USER", ""),
            password=os.environ.get("DB_PASSWORD", ""),
            database=database,
            charset="utf8mb4",
            autocommit=False,
            connect_timeout=10,
        )

    return SqlTarget(f"mysql:{database}", connect, "mysql")
