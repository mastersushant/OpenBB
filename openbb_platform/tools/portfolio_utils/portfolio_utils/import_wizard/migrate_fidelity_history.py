"""Additive migration: Fidelity history tables (#1495). DRY RUN by default.

Creates (``IF NOT EXISTS``; never alters or drops anything):

* ``account_activity``: Fidelity Accounts History rows (buys, sells,
  dividends, interest, reinvestments, transfers, contributions, fees).
  Feeds the monthly income widget, AC-11 cash flows and AC-15 wash-sale
  look-back buys.
* ``realized_lots``: closed lots from the Realized Gain/Loss export
  (term ST/LT, proceeds, basis, gain, wash-sale disallowed). Feeds AC-14.
* ``open_lots``: open lots from the Unrealized Gain/Loss lot export, one
  snapshot per download. Feeds AC-15 tax lots and harvesting.
* ``equity_grants`` and ``equity_vests``: stock-plan grants (RSU/PSU/options,
  and one ESPP "grant" per offering period) and their vest / purchase events.
  Feed the vesting schedule widget.

Conventions shared by every table:

* ``account_name`` is the masked label (``Name (****1234)``) that joins
  ``Account_Owner.account_name``; no full account number is ever stored.
* Unknown values are NULL, never 0 (e.g. a Realized Gain/Loss export without
  a wash-sale column gives ``wash_disallowed`` NULL; a reported 0.00 gives 0).
* ``fingerprint`` (sha256 of the row's natural key and its occurrence number
  in the file) is UNIQUE, so overlapping exports and retries never
  double-insert. ``source_file_sha256`` / ``source_line`` / ``import_receipt_id``
  link each row to the immutable original and receipt in the evidence store.

See ``docs_orig/specs/fidelity_history_imports.md`` for the AC-15 queries.

Owner commands (run on a host that can reach the MySQL server, with DB_HOST,
DB_PORT, DB_USER and DB_PASSWORD set for an account allowed to CREATE)::

    # 1. dry run: print the DDL and the target, change nothing
    python -m portfolio_utils.import_wizard.migrate_fidelity_history --database <db>

    # 2. apply (asks for the database name again unless --yes is given)
    python -m portfolio_utils.import_wizard.migrate_fidelity_history --database <db> --apply

The script prints the database name and which tables already exist; never
the host, user or password.
"""

# CLI: prints are its output (DDL and table names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import sys
from typing import Any

from .migrate_bank_transactions import _connect

_PROVENANCE = """
    source_file_sha256 CHAR(64)      NOT NULL,             -- evidence: originals/<sha256>.<ext>
    source_line        INT           NOT NULL,
    import_receipt_id  CHAR(64)      NOT NULL,             -- receipts/<id>.json
    importer           VARCHAR(40)   NOT NULL,
    importer_version   VARCHAR(20)   NOT NULL,
    created_at         TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,"""

ACCOUNT_ACTIVITY_DDL = f"""
CREATE TABLE IF NOT EXISTS account_activity (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    institution        VARCHAR(40)   NOT NULL,             -- 'fidelity'
    account_name       VARCHAR(100)  NOT NULL,             -- masked label; joins Account_Owner.account_name
    account_type       VARCHAR(20)   NOT NULL,             -- taxable | tax_deferred | tax_free | hsa | unknown
    trade_date         DATE          NOT NULL,             -- Fidelity "Run Date"
    settle_date        DATE          NULL,
    action             VARCHAR(20)   NOT NULL,             -- buy|sell|dividend|interest|cap_gain_dist|reinvestment|...
    action_text        VARCHAR(255)  NOT NULL DEFAULT '',  -- Fidelity's Action text as exported
    symbol             VARCHAR(20)   NOT NULL DEFAULT '',
    description        VARCHAR(255)  NOT NULL DEFAULT '',
    quantity           DECIMAL(20,6) NULL,                 -- signed as exported (sells negative)
    price              DECIMAL(18,6) NULL,
    commission         DECIMAL(14,2) NULL,
    fees               DECIMAL(14,2) NULL,
    accrued_interest   DECIMAL(14,2) NULL,
    amount             DECIMAL(16,2) NULL,                 -- signed cash effect: credits +, debits -; NULL = not given
    currency           CHAR(3)       NOT NULL DEFAULT 'USD',
    fingerprint        CHAR(64)      NOT NULL,{_PROVENANCE}
    UNIQUE KEY uq_activity_fingerprint (fingerprint),
    INDEX idx_activity_account_date (account_name, trade_date),
    INDEX idx_activity_symbol_date (symbol, trade_date),  -- AC-15 wash-sale look-back
    INDEX idx_activity_action_date (action, trade_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

REALIZED_LOTS_DDL = f"""
CREATE TABLE IF NOT EXISTS realized_lots (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    institution        VARCHAR(40)   NOT NULL,
    account_name       VARCHAR(100)  NOT NULL,
    account_type       VARCHAR(20)   NOT NULL,
    symbol             VARCHAR(20)   NOT NULL,
    cusip              VARCHAR(9)    NOT NULL DEFAULT '',
    description        VARCHAR(200)  NOT NULL DEFAULT '',
    quantity           DECIMAL(20,6) NOT NULL,
    date_acquired      DATE          NULL,                 -- NULL = 'VARIOUS' or not given
    date_sold          DATE          NOT NULL,
    proceeds           DECIMAL(16,2) NOT NULL,
    cost_basis         DECIMAL(16,2) NULL,                 -- NULL = not provided by the broker
    gain               DECIMAL(16,2) NULL,                 -- signed; NULL when basis unknown
    term               CHAR(2)       NOT NULL DEFAULT '',  -- ST | LT | '' (unknown)
    wash_disallowed    DECIMAL(16,2) NULL,                 -- NULL = column not reported
    fingerprint        CHAR(64)      NOT NULL,{_PROVENANCE}
    UNIQUE KEY uq_realized_fingerprint (fingerprint),
    INDEX idx_realized_account_sold (account_name, date_sold),
    INDEX idx_realized_symbol_sold (symbol, date_sold)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

OPEN_LOTS_DDL = f"""
CREATE TABLE IF NOT EXISTS open_lots (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    institution        VARCHAR(40)   NOT NULL,
    snapshot_date      DATE          NOT NULL,             -- "Date downloaded" in the footer, or the wizard's as-of
    account_name       VARCHAR(100)  NOT NULL,
    account_type       VARCHAR(20)   NOT NULL,
    symbol             VARCHAR(20)   NOT NULL,
    description        VARCHAR(200)  NOT NULL DEFAULT '',
    date_acquired      DATE          NOT NULL,
    quantity           DECIMAL(20,6) NOT NULL,
    cost_basis         DECIMAL(16,2) NULL,                 -- total for the lot; NULL = not provided
    cost_per_share     DECIMAL(18,6) NULL,
    current_value      DECIMAL(16,2) NULL,
    unrealized_gain    DECIMAL(16,2) NULL,
    term               CHAR(2)       NOT NULL DEFAULT '',  -- ST | LT at snapshot_date
    fingerprint        CHAR(64)      NOT NULL,{_PROVENANCE}
    UNIQUE KEY uq_open_lots_fingerprint (fingerprint),
    INDEX idx_open_lots_snapshot_account (snapshot_date, account_name),
    INDEX idx_open_lots_symbol (symbol, snapshot_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

EQUITY_GRANTS_DDL = f"""
CREATE TABLE IF NOT EXISTS equity_grants (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    institution        VARCHAR(40)   NOT NULL,
    account_name       VARCHAR(100)  NOT NULL,             -- the stock-plan account label (masked)
    plan_type          VARCHAR(10)   NOT NULL,             -- RSU | PSU | NQSO | ISO | RSA | ESPP
    grant_ref          VARCHAR(16)   NOT NULL DEFAULT '',  -- masked grant id (****1234)
    symbol             VARCHAR(20)   NOT NULL DEFAULT '',
    grant_date         DATE          NULL,                 -- ESPP: offering start
    granted_quantity   DECIMAL(20,6) NULL,
    offering_start     DATE          NULL,                 -- ESPP only
    offering_end       DATE          NULL,                 -- ESPP only
    fingerprint        CHAR(64)      NOT NULL,             -- grant key; equity_vests.grant_fingerprint{_PROVENANCE}
    UNIQUE KEY uq_equity_grants_fingerprint (fingerprint),
    INDEX idx_equity_grants_account (account_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

EQUITY_VESTS_DDL = f"""
CREATE TABLE IF NOT EXISTS equity_vests (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    institution        VARCHAR(40)   NOT NULL,
    account_name       VARCHAR(100)  NOT NULL,
    grant_fingerprint  CHAR(64)      NOT NULL,             -- equity_grants.fingerprint
    plan_type          VARCHAR(10)   NOT NULL,
    symbol             VARCHAR(20)   NOT NULL DEFAULT '',
    event_type         VARCHAR(20)   NOT NULL,             -- vest | espp_purchase
    event_date         DATE          NOT NULL,
    quantity           DECIMAL(20,6) NULL,                 -- NULL = not yet known (e.g. future ESPP purchase)
    status             VARCHAR(20)   NOT NULL DEFAULT '',  -- as exported (scheduled, vested, purchased, ...)
    fmv                DECIMAL(18,6) NULL,                 -- price at vest / purchase when exported
    purchase_price     DECIMAL(18,6) NULL,                 -- ESPP only
    qualified_disposition_date DATE  NULL,                 -- ESPP only
    fingerprint        CHAR(64)      NOT NULL,{_PROVENANCE}
    UNIQUE KEY uq_equity_vests_fingerprint (fingerprint),
    INDEX idx_equity_vests_grant_date (grant_fingerprint, event_type, event_date),
    INDEX idx_equity_vests_account_date (account_name, event_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

DDL: dict[str, str] = {
    "account_activity": ACCOUNT_ACTIVITY_DDL,
    "realized_lots": REALIZED_LOTS_DDL,
    "open_lots": OPEN_LOTS_DDL,
    "equity_grants": EQUITY_GRANTS_DDL,
    "equity_vests": EQUITY_VESTS_DDL,
}


def ddl_columns(ddl: str) -> list[str]:
    """Column names of a CREATE TABLE statement (excluding id/created_at)."""
    cols = []
    for line in ddl.splitlines()[1:]:
        word = line.split()[0] if line.strip() else ""
        if (
            word
            and word.islower()
            and word not in ("id", "created_at", "unique", "index")
            and not word.startswith((")", "--"))
        ):
            cols.append(word)
    return cols


def existing_tables(cursor: Any) -> set[str]:
    """Which of the history tables exist in the current database."""
    found = set()
    for table in DDL:
        cursor.execute(f"SHOW TABLES LIKE '{table}'")
        if cursor.fetchone() is not None:
            found.add(table)
    return found


def run(argv: list[str] | None = None, connect: Any = _connect) -> int:
    """CLI entry point; ``connect`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Create the Fidelity history tables (dry run by default)."
    )
    parser.add_argument("--database", required=True, help="target MySQL database")
    parser.add_argument("--apply", action="store_true", help="execute the DDL")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = parser.parse_args(argv)

    print(f"target database: {args.database}")
    for ddl in DDL.values():
        print(ddl + ";\n")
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
        before = existing_tables(cur)
        for table, ddl in DDL.items():
            if table in before:
                print(f"{table} already exists: skipped")
                continue
            cur.execute(ddl)
        conn.commit()
        missing = set(DDL) - existing_tables(cur)
        if missing:
            print(f"create failed: {', '.join(sorted(missing))}")
            return 1
        print(f"created: {', '.join(t for t in DDL if t not in before) or 'none'}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(run())
