"""Additive migration: owner configuration tables (#1493). DRY RUN by default.

Creates ``owner_config_version`` and ``owner_config_item`` (``IF NOT
EXISTS``); it never alters or drops anything. The import wizard publishes
accepted owner configuration (household YAML, holding map, account register)
into them as immutable versions; see ``config_store``.

Owner commands (run on a host that can reach the MySQL server, with DB_HOST,
DB_PORT, DB_USER and DB_PASSWORD set for an account allowed to CREATE)::

    # 1. dry run: print the DDL and the target, change nothing
    python -m portfolio_utils.import_wizard.migrate_owner_config --database <db>

    # 2. apply (asks for the database name again unless --yes is given)
    python -m portfolio_utils.import_wizard.migrate_owner_config --database <db> --apply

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

OWNER_CONFIG_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS owner_config_version (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    household          VARCHAR(40)  NOT NULL,              -- household id (slug), never a name
    version_no         INT          NOT NULL,              -- 1, 2, ... per household
    schema_version     SMALLINT     NOT NULL,              -- owner_config.SCHEMA_VERSION
    as_of              DATE         NOT NULL,              -- date the version takes effect
    accepted_at        DATETIME     NOT NULL,              -- UTC
    receipt_id         CHAR(64)     NOT NULL,              -- import wizard receipts/<id>.json
    source_sha256      CHAR(64)     NOT NULL,              -- evidence: originals/<sha256>.<ext>
    content_sha256     CHAR(64)     NOT NULL,              -- canonical item-set hash
    kinds              VARCHAR(400) NOT NULL,              -- JSON list of kinds this version defines
    item_count         INT          NOT NULL,
    review_every_days  INT          NULL,                  -- older than this reads as stale
    created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_owner_config_receipt (receipt_id),
    UNIQUE KEY uq_owner_config_household_version (household, version_no),
    INDEX idx_owner_config_household_as_of (household, as_of)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

OWNER_CONFIG_ITEM_DDL = """
CREATE TABLE IF NOT EXISTS owner_config_item (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    version_id         BIGINT       NOT NULL,              -- owner_config_version.id (complete item set)
    kind               VARCHAR(20)  NOT NULL,              -- account | bucket | goal | sleeve | profile | model | ...
    item_key           VARCHAR(160) NOT NULL,              -- natural key within the kind
    schema_version     SMALLINT     NOT NULL,
    payload            JSON         NOT NULL,              -- validated against owner_config.KIND_SCHEMAS
    UNIQUE KEY uq_owner_config_item (version_id, kind, item_key),
    INDEX idx_owner_config_item_kind (kind),
    CONSTRAINT fk_owner_config_item_version FOREIGN KEY (version_id)
        REFERENCES owner_config_version (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

OWNER_CONFIG_DDL = (OWNER_CONFIG_VERSION_DDL, OWNER_CONFIG_ITEM_DDL)
TABLES = ("owner_config_version", "owner_config_item")


def table_exists(cursor: Any, table: str) -> bool:
    """Whether ``table`` (one of :data:`TABLES`) exists in the current database."""
    if table not in TABLES:
        raise ValueError("unknown table")
    cursor.execute("SHOW TABLES LIKE %s", (table,))
    return cursor.fetchone() is not None


def run(argv: list[str] | None = None, connect: Any = _connect) -> int:
    """CLI entry point; ``connect`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Create the owner configuration tables (dry run by default)."
    )
    parser.add_argument("--database", required=True, help="target MySQL database")
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = parser.parse_args(argv)

    print(f"target database: {args.database}")
    for ddl in OWNER_CONFIG_DDL:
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
        for table, ddl in zip(TABLES, OWNER_CONFIG_DDL):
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
