"""Additive migration: advisor report runs and their inputs (#1516). DRY RUN by default.

Creates ``advisor_report_run`` and ``advisor_report_input`` (``IF NOT
EXISTS``); it never alters or drops anything. A report run freezes the input
manifest of one advisor view at an as-of date: ids, hashes, dates and masked
labels only, never values or file contents (see ``reports``). The approval
log and exports are part (b) of #1516 and not created here.

Owner commands (run on a host that can reach the MySQL server, with DB_HOST,
DB_PORT, DB_USER and DB_PASSWORD set for an account allowed to CREATE)::

    # 1. dry run: print the DDL and the target, change nothing
    python -m portfolio_utils.import_wizard.migrate_report_runs --database <db>

    # 2. apply (asks for the database name again unless --yes is given)
    python -m portfolio_utils.import_wizard.migrate_report_runs --database <db> --apply

The script prints the database name and which tables exist; never the host,
user or password.
"""

# CLI: prints are its output (DDL and table names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import sys
from typing import Any

from .migrate_bank_transactions import _connect

RUN_TABLE = "advisor_report_run"
INPUT_TABLE = "advisor_report_input"
TABLES = (RUN_TABLE, INPUT_TABLE)

REPORT_RUN_DDL = f"""
CREATE TABLE IF NOT EXISTS {RUN_TABLE} (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    report_id          VARCHAR(80)  NOT NULL,              -- RPT-<as_of>-<view>-<hash8>
    report_type        VARCHAR(40)  NOT NULL,              -- reports.REPORT_TYPES key
    view_id            VARCHAR(40)  NOT NULL,              -- reports.VIEWS key
    household          VARCHAR(40)  NOT NULL DEFAULT '',   -- household id (slug), never a name
    as_of              DATE         NOT NULL,
    created_at         DATETIME     NOT NULL,              -- UTC
    state              VARCHAR(20)  NOT NULL,              -- generated (approval states: part b)
    input_count        INT          NOT NULL,
    unresolved_count   INT          NOT NULL,              -- inputs missing, unknown or unavailable
    manifest_sha256    CHAR(64)     NOT NULL,
    UNIQUE KEY uq_advisor_report_run (report_id),
    INDEX idx_advisor_report_run_as_of (as_of)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

REPORT_INPUT_DDL = f"""
CREATE TABLE IF NOT EXISTS {INPUT_TABLE} (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    report_id          VARCHAR(80)  NOT NULL,
    seq                INT          NOT NULL,
    input_kind         VARCHAR(30)  NOT NULL,              -- document | owner_config | ...
    input_id           VARCHAR(120) NOT NULL,              -- receipt id, config version, ...
    label              VARCHAR(200) NOT NULL,              -- masked (<= 4 account digits)
    as_of              VARCHAR(10)  NOT NULL DEFAULT '',   -- '' = unknown
    sha256             VARCHAR(64)  NOT NULL DEFAULT '',
    status             VARCHAR(20)  NOT NULL,              -- included | missing | unknown | unavailable
    UNIQUE KEY uq_advisor_report_input (report_id, seq),
    CONSTRAINT fk_advisor_report_input_run FOREIGN KEY (report_id)
        REFERENCES {RUN_TABLE} (report_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

REPORT_DDL = (REPORT_RUN_DDL, REPORT_INPUT_DDL)

# The same shape in the SQLite sandbox (created on first use by publish).
REPORT_SANDBOX_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {RUN_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT, report_id TEXT NOT NULL UNIQUE,
        report_type TEXT NOT NULL, view_id TEXT NOT NULL,
        household TEXT NOT NULL DEFAULT '', as_of TEXT NOT NULL,
        created_at TEXT NOT NULL, state TEXT NOT NULL,
        input_count INTEGER NOT NULL, unresolved_count INTEGER NOT NULL,
        manifest_sha256 TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS {INPUT_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        report_id TEXT NOT NULL REFERENCES {RUN_TABLE}(report_id),
        seq INTEGER NOT NULL, input_kind TEXT NOT NULL, input_id TEXT NOT NULL,
        label TEXT NOT NULL, as_of TEXT NOT NULL DEFAULT '',
        sha256 TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
        UNIQUE (report_id, seq))""",
)


def table_exists(cursor: Any, table: str) -> bool:
    """Whether ``table`` (one of :data:`TABLES`) exists in the current database."""
    if table not in TABLES:
        raise ValueError("unknown table")
    cursor.execute("SHOW TABLES LIKE %s", (table,))
    return cursor.fetchone() is not None


def run(argv: list[str] | None = None, connect: Any = _connect) -> int:
    """CLI entry point; ``connect`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Create the advisor report tables (dry run by default)."
    )
    parser.add_argument("--database", required=True, help="target MySQL database")
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = parser.parse_args(argv)

    print(f"target database: {args.database}")
    for ddl in REPORT_DDL:
        print(ddl + ";")
    if not args.apply:
        print("dry run: nothing executed (add --apply to create the tables)")
        return 0
    if not args.yes:
        typed = input(f"type the database name to apply to {args.database}: ")
        if typed.strip() != args.database:
            print("aborted: database name did not match")
            return 2
    conn = connect(args.database)
    try:
        cur = conn.cursor()
        for table, ddl in zip(TABLES, REPORT_DDL):
            if table_exists(cur, table):
                print(f"{table} already exists: nothing to do")
                continue
            cur.execute(ddl)
            conn.commit()
            print(f"{table} created" if table_exists(cur, table) else "create failed")
        missing = [t for t in TABLES if not table_exists(cur, t)]
        return 1 if missing else 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(run())
