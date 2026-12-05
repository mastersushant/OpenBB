r"""Account register: schema, CSV loader and additive migration (#1492, AC-01).

The register is the owner's list of accounts the advisor app should cover:
a masked label, institution, type, tax treatment, role, whether it is a
liability, whether it counts toward net worth, and how often it should be
refreshed. It is shared by AC-01 (coverage, reconciliation, refresh log) and
AC-02 (the register template/import) so both read one schema.

The template lives at ``deploy/docker/advisor-templates/account_register.csv``
(repository-relative). :func:`parse_register` validates a CSV against
:data:`COLUMNS`; errors carry a line number and a reason, never a cell value.

Owner commands (DB_HOST, DB_PORT, DB_USER, DB_PASSWORD for an account that may
CREATE and INSERT)::

    # 1. dry run: print the DDL, validate the CSV, change nothing
    python -m portfolio_utils.import_wizard.account_register --database <db> \\
        --csv deploy/docker/advisor-templates/account_register.csv

    # 2. apply (asks for the database name again unless --yes is given)
    python -m portfolio_utils.import_wizard.account_register --database <db> \\
        --csv <your register.csv> --apply
"""

# CLI: prints are its output (DDL and counts only, never credentials or values).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import csv
import io
import os
import sys
from dataclasses import dataclass, field
from typing import Any

from .masking import is_masked_ok, mask_label

TABLE = "advisor_account_register"

COLUMNS = (
    "label",
    "institution",
    "account_type",
    "tax_type",
    "owner_role",
    "is_liability",
    "in_net_worth",
    "cadence_days",
)

ACCOUNT_TYPES = frozenset(
    {
        "checking",
        "savings",
        "credit_card",
        "brokerage",
        "retirement",
        "hsa",
        "espp",
        "loan",
        "mortgage",
        "other",
    }
)
TAX_TYPES = frozenset({"taxable", "tax_deferred", "tax_free", "hsa", "none"})
OWNER_ROLES = frozenset({"primary", "spouse", "joint", "dependent", "other"})
_TRUE = frozenset({"1", "true", "yes", "y"})
_FALSE = frozenset({"0", "false", "no", "n"})
MAX_CADENCE_DAYS = 400
MAX_ROWS = 500
# Labels are masked by the shared helper (AC-02 ``masking.py``): at most the
# last four numerals over the whole label, so separators cannot hide a number.
label_is_masked = is_masked_ok
safe_label = mask_label

# The shared template (``account_register.csv``) is also imported into the AC-02
# owner-config store, which names the type column ``type`` and capitalises roles.
COLUMN_ALIASES = {"type": "account_type"}
ROLE_ALIASES = {
    "owner": "primary",
    "partner": "spouse",
    "co-owner": "joint",
    "child": "dependent",
    "trust": "other",
    "beneficiary": "other",
}


DDL_MYSQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    label         VARCHAR(100) NOT NULL PRIMARY KEY,  -- masked; joins Account_Owner/bank_transactions.account_name
    institution   VARCHAR(40)  NOT NULL,
    account_type  VARCHAR(20)  NOT NULL,
    tax_type      VARCHAR(20)  NOT NULL,
    owner_role    VARCHAR(20)  NOT NULL,
    is_liability  TINYINT(1)   NOT NULL DEFAULT 0,
    in_net_worth  TINYINT(1)   NOT NULL DEFAULT 1,
    cadence_days  INT          NOT NULL,
    updated_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
""".strip()

DDL_SQLITE = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    label TEXT NOT NULL PRIMARY KEY, institution TEXT NOT NULL,
    account_type TEXT NOT NULL, tax_type TEXT NOT NULL, owner_role TEXT NOT NULL,
    is_liability INTEGER NOT NULL DEFAULT 0, in_net_worth INTEGER NOT NULL DEFAULT 1,
    cadence_days INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"""


@dataclass
class RegisterResult:
    """Parsed register: valid rows plus ``(line, reason)`` errors."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    errors: list[tuple[int, str]] = field(default_factory=list)


def _flag(raw: str) -> bool | None:
    value = (raw or "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def _column(name: str | None) -> str:
    key = (name or "").strip().lower()
    return COLUMN_ALIASES.get(key, key)


def parse_register(text: str) -> RegisterResult:
    """Validate register CSV text. Never echoes cell values in errors."""
    result = RegisterResult()
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    header = [_column(h) for h in (reader.fieldnames or [])]
    missing = [c for c in COLUMNS if c not in header]
    if missing:
        result.errors.append((1, f"missing column(s): {', '.join(missing)}"))
        return result
    seen: set[str] = set()
    for line, raw in enumerate(reader, start=2):
        if len(result.rows) + len(result.errors) >= MAX_ROWS:
            result.errors.append((line, f"more than {MAX_ROWS} rows"))
            break
        if raw.get(None):  # DictReader keys cells beyond the header under None
            result.errors.append((line, "too many columns"))
            continue
        row = {_column(k): (v or "").strip() for k, v in raw.items()}
        role = row.get("owner_role", "").lower()
        row["owner_role"] = ROLE_ALIASES.get(role, role)
        if not any(row.values()):
            continue
        problems = _row_problems(row)
        label = row["label"]
        if label in seen:
            problems.append("duplicate label")
        if problems:
            result.errors.append((line, "; ".join(problems)))
            continue
        seen.add(label)
        result.rows.append(
            {
                "label": label[:100],
                "institution": row["institution"].lower()[:40],
                "account_type": row["account_type"].lower(),
                "tax_type": row["tax_type"].lower(),
                "owner_role": row["owner_role"].lower(),
                "is_liability": bool(_flag(row["is_liability"])),
                "in_net_worth": bool(_flag(row["in_net_worth"])),
                "cadence_days": int(row["cadence_days"]),
            }
        )
    return result


def _row_problems(row: dict[str, str]) -> list[str]:
    problems: list[str] = []
    label = row.get("label", "")
    if not label:
        problems.append("label is empty")
    elif not label_is_masked(label):
        problems.append("label carries more than the last 4 digits of a number")
    if not row.get("institution"):
        problems.append("institution is empty")
    for name, allowed in (
        ("account_type", ACCOUNT_TYPES),
        ("tax_type", TAX_TYPES),
        ("owner_role", OWNER_ROLES),
    ):
        if row.get(name, "").lower() not in allowed:
            problems.append(f"{name} must be one of {sorted(allowed)}")
    for name in ("is_liability", "in_net_worth"):
        if _flag(row.get(name, "")) is None:
            problems.append(f"{name} must be true or false")
    cadence = row.get("cadence_days", "")
    if not cadence.isdigit() or not 1 <= int(cadence) <= MAX_CADENCE_DAYS:
        problems.append(f"cadence_days must be 1-{MAX_CADENCE_DAYS}")
    return problems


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


UPSERT_MYSQL = (
    f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "  # noqa: S608
    "ON DUPLICATE KEY UPDATE institution=VALUES(institution), "
    "account_type=VALUES(account_type), tax_type=VALUES(tax_type), "
    "owner_role=VALUES(owner_role), is_liability=VALUES(is_liability), "
    "in_net_worth=VALUES(in_net_worth), cadence_days=VALUES(cadence_days)"
)


def row_values(row: dict[str, Any]) -> tuple[Any, ...]:
    """Row as a parameter tuple in :data:`COLUMNS` order (booleans as 0/1)."""
    return tuple(int(row[c]) if isinstance(row[c], bool) else row[c] for c in COLUMNS)


def run(argv: list[str] | None = None, connect: Any = _connect) -> int:
    """CLI entry point; ``connect`` is injectable for tests."""
    parser = argparse.ArgumentParser(
        description="Create advisor_account_register and load a register CSV "
        "(dry run by default)."
    )
    parser.add_argument("--database", required=True, help="target MySQL database")
    parser.add_argument("--csv", help="register CSV to validate and load")
    parser.add_argument("--apply", action="store_true", help="execute the changes")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = parser.parse_args(argv)

    parsed = RegisterResult()
    if args.csv:
        with open(args.csv, encoding="utf-8") as handle:
            parsed = parse_register(handle.read())
        print(f"register rows valid: {len(parsed.rows)}, errors: {len(parsed.errors)}")
        for line, reason in parsed.errors:
            print(f"  line {line}: {reason}")
    print(f"target database: {args.database}")
    print(DDL_MYSQL + ";")
    if not args.apply:
        print("dry run: nothing executed (add --apply to create/load)")
        return 0
    if parsed.errors:
        print("aborted: fix the register errors first")
        return 2
    if not args.yes:
        typed = input(f"type the database name to apply to {args.database}: ")
        if typed.strip() != args.database:
            print("aborted: database name did not match")
            return 2
    conn = connect(args.database)
    try:
        cur = conn.cursor()
        cur.execute(DDL_MYSQL)
        for row in parsed.rows:
            cur.execute(UPSERT_MYSQL, row_values(row))
        conn.commit()
        print(f"{TABLE} ready; {len(parsed.rows)} row(s) upserted")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(run())
