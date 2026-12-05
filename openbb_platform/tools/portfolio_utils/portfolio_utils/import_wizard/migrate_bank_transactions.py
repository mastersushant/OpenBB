"""Additive migration: create ``bank_transactions`` (#1488). DRY RUN by default.

The import wizard publishes Bank of America checking, savings and credit-card
transactions into this table. The migration only CREATEs the table (``IF NOT
EXISTS``); it never alters or drops anything.

Owner commands (run on a host that can reach the MySQL server, with DB_HOST,
DB_PORT, DB_USER and DB_PASSWORD set for an account allowed to CREATE)::

    # 1. dry run: print the DDL and the target, change nothing
    python -m portfolio_utils.import_wizard.migrate_bank_transactions --database <db>

    # 2. apply (asks for the database name again unless --yes is given)
    python -m portfolio_utils.import_wizard.migrate_bank_transactions --database <db> --apply

The script prints the database name and whether the table already exists;
never the host, user or password.
"""

# CLI: prints are its output (DDL and counts only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

BANK_TRANSACTIONS_DDL = """
CREATE TABLE IF NOT EXISTS bank_transactions (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    institution        VARCHAR(40)   NOT NULL,             -- e.g. 'bofa'
    account_type       VARCHAR(20)   NOT NULL,             -- checking | savings | credit_card
    account_name       VARCHAR(100)  NOT NULL,             -- masked label; joins Account_Owner.account_name
    posted_date        DATE          NOT NULL,
    description        VARCHAR(255)  NOT NULL DEFAULT '',
    payee              VARCHAR(255)  NOT NULL DEFAULT '',
    amount             DECIMAL(14,2) NOT NULL,             -- signed as exported: credits +, debits -
    running_balance    DECIMAL(14,2) NULL,
    reference_number   VARCHAR(64)   NOT NULL DEFAULT '',
    currency           CHAR(3)       NOT NULL DEFAULT 'USD',
    txn_fingerprint    CHAR(64)      NOT NULL,             -- sha256 natural key; dedupe across overlapping exports
    source_file_sha256 CHAR(64)      NOT NULL,             -- evidence: originals/<sha256>.<ext>
    source_line        INT           NOT NULL,
    import_receipt_id  CHAR(64)      NOT NULL,             -- receipts/<id>.json
    importer           VARCHAR(40)   NOT NULL,
    importer_version   VARCHAR(20)   NOT NULL,
    created_at         TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_bank_txn_fingerprint (txn_fingerprint),
    INDEX idx_bank_txn_account_date (account_name, posted_date),
    INDEX idx_bank_txn_receipt (import_receipt_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()


def _connect(database: str) -> Any:
    import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return pymysql.connect(
        host=os.environ.get("DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("DB_PORT", "3306")),
        user=os.environ.get("DB_USER", ""),
        password=os.environ.get("DB_PASSWORD", ""),
        database=database,
        charset="utf8mb4",
        connect_timeout=10,
    )


def table_exists(cursor: Any) -> bool:
    """Whether ``bank_transactions`` exists in the current database."""
    cursor.execute("SHOW TABLES LIKE 'bank_transactions'")
    return cursor.fetchone() is not None


def run(argv: list[str] | None = None, connect: Any = _connect) -> int:
    """CLI entry point; ``connect`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Create bank_transactions (dry run by default)."
    )
    parser.add_argument("--database", required=True, help="target MySQL database")
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = parser.parse_args(argv)

    print(f"target database: {args.database}")
    print(BANK_TRANSACTIONS_DDL + ";")
    if not args.apply:
        print("dry run: nothing executed (add --apply to create the table)")
        return 0
    if not args.yes:
        typed = input(f"type the database name to apply to {args.database}: ")
        if typed.strip() != args.database:
            print("aborted: database name did not match")
            return 2
    conn = connect(args.database)
    try:
        cur = conn.cursor()
        if table_exists(cur):
            print("bank_transactions already exists: nothing to do")
            return 0
        cur.execute(BANK_TRANSACTIONS_DDL)
        conn.commit()
        created = table_exists(cur)
        print("bank_transactions created" if created else "create failed")
        return 0 if created else 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(run())
