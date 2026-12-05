"""Versioned owner-configuration tables over a publish target (#1493).

Two tables (DDL for MySQL in ``migrate_owner_config``; the SQLite sandbox
creates them on first use):

* ``owner_config_version``: one row per accepted configuration version of a
  household: ``version_no`` (1, 2, ...), ``as_of`` (the date it takes
  effect), ``accepted_at``, the wizard ``receipt_id`` (unique: a retried
  accept never adds a second version), the source file and content hashes,
  the kinds the version defines and its item count.
* ``owner_config_item``: the COMPLETE item set of each version (kind, key,
  schema_version, JSON payload). Kinds an upload does not cover are carried
  over from the previous version, so any version reads on its own.

The version in force at a date D is the one with the latest ``as_of <= D``
(ties: the highest ``version_no``). Versions are never updated or deleted.

SQL text is built only from module constants and ``%s`` placeholders.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from . import owner_config
from .importers import CONFIG_ITEM_TABLE, CONFIG_VERSION_TABLE

VERSION_COLUMNS = (
    "household",
    "version_no",
    "schema_version",
    "as_of",
    "accepted_at",
    "receipt_id",
    "source_sha256",
    "content_sha256",
    "kinds",
    "item_count",
    "review_every_days",
)
_SELECT_VERSION = (  # nosec B608 - constant identifiers
    f"SELECT id, {', '.join(VERSION_COLUMNS)} FROM {CONFIG_VERSION_TABLE} "  # noqa: S608
)

CONFIG_SANDBOX_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {CONFIG_VERSION_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT, household TEXT NOT NULL,
        version_no INTEGER NOT NULL, schema_version INTEGER NOT NULL,
        as_of TEXT NOT NULL, accepted_at TEXT NOT NULL,
        receipt_id TEXT NOT NULL UNIQUE, source_sha256 TEXT NOT NULL,
        content_sha256 TEXT NOT NULL, kinds TEXT NOT NULL,
        item_count INTEGER NOT NULL, review_every_days INTEGER NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (household, version_no))""",
    f"""CREATE TABLE IF NOT EXISTS {CONFIG_ITEM_TABLE} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        version_id INTEGER NOT NULL REFERENCES {CONFIG_VERSION_TABLE}(id),
        kind TEXT NOT NULL, item_key TEXT NOT NULL,
        schema_version INTEGER NOT NULL, payload TEXT NOT NULL,
        UNIQUE (version_id, kind, item_key))""",
)


class ConfigPublishError(RuntimeError):
    """Publishing a configuration failed; nothing was written."""


def _version(row: Any) -> dict[str, Any]:
    out = dict(zip(("id",) + VERSION_COLUMNS, row))
    out["as_of"] = str(out["as_of"])[:10]
    out["accepted_at"] = str(out["accepted_at"])
    out["kinds"] = json.loads(out["kinds"]) if out["kinds"] else []
    return out


def _query(target: Any, sql: str, params: tuple = ()) -> list[Any]:
    conn = target.connect()
    try:
        cur = target.cursor(conn)
        cur.execute(sql, params)
        return list(cur.fetchall())
    finally:
        conn.close()


def households(target: Any) -> list[str]:
    """Households that have at least one configuration version."""
    rows = _query(
        target,
        f"SELECT DISTINCT household FROM {CONFIG_VERSION_TABLE}",  # noqa: S608
    )
    return sorted(str(r[0]) for r in rows)


def versions(target: Any, household: str) -> list[dict[str, Any]]:
    """All versions of a household, newest (highest version_no) first."""
    rows = _query(
        target,
        _SELECT_VERSION + "WHERE household = %s ORDER BY version_no DESC",
        (household,),
    )
    return [_version(r) for r in rows]


def version_in_force(target: Any, household: str, as_of: str) -> dict | None:
    """Return the version in force at ``as_of`` (ISO date), or None."""
    rows = _query(
        target,
        _SELECT_VERSION + "WHERE household = %s AND as_of <= %s "
        "ORDER BY as_of DESC, version_no DESC LIMIT 1",
        (household, as_of),
    )
    return _version(rows[0]) if rows else None


def _items_of(cur: Any, version_id: int, kind: str = "") -> list[dict[str, Any]]:
    sql = (
        f"SELECT kind, item_key, schema_version, payload FROM {CONFIG_ITEM_TABLE} "  # noqa: S608
        "WHERE version_id = %s"
    )
    params: tuple = (version_id,)
    if kind:
        sql += " AND kind = %s"
        params = (version_id, kind)
    cur.execute(sql + " ORDER BY kind, item_key", params)
    return [
        {
            "kind": str(k),
            "key": str(key),
            "schema_version": int(sv),
            "payload": json.loads(p) if isinstance(p, (str, bytes)) else p,
        }
        for k, key, sv, p in cur.fetchall()
    ]


def items(target: Any, version_id: int, kind: str = "") -> list[dict[str, Any]]:
    """Items of one version (optionally one kind), ordered by kind and key."""
    conn = target.connect()
    try:
        return _items_of(target.cursor(conn), version_id, kind)
    finally:
        conn.close()


def items_in_force(
    target: Any, household: str, as_of: str, kind: str = ""
) -> list[dict[str, Any]]:
    """Items of the version in force at ``as_of`` ([] when none is)."""
    version = version_in_force(target, household, as_of)
    return items(target, version["id"], kind) if version else []


def latest_items(target: Any, household: str) -> tuple[dict | None, list[dict]]:
    """Newest version of a household and its items (the base of the next one)."""
    found = versions(target, household)
    if not found:
        return None, []
    return found[0], items(target, found[0]["id"])


def _counts(version_no: int, inserted: bool, n_items: int) -> dict[str, Any]:
    return {
        CONFIG_VERSION_TABLE: {
            "inserted": int(inserted),
            "skipped_duplicate": int(not inserted),
            "version_no": version_no,
        },
        CONFIG_ITEM_TABLE: {
            "inserted": n_items if inserted else 0,
            "skipped_duplicate": 0 if inserted else n_items,
        },
    }


def publish_config(  # pylint: disable=too-many-arguments,too-many-locals
    target: Any,
    *,
    household: str,
    as_of: str,
    review_every_days: int | None,
    covered: list[str],
    new_items: list[dict[str, Any]],
    receipt_id: str,
    source_sha256: str,
) -> dict[str, Any]:
    """Write the next version in ONE transaction (no-op when nothing changed).

    The new version is the newest version's items with the ``covered`` kinds
    replaced by ``new_items``; it is re-checked with
    :func:`owner_config.check_merged` inside the transaction.
    """
    conn = target.connect()
    try:
        cur = target.cursor(conn)
        cur.execute(
            _SELECT_VERSION + "WHERE receipt_id = %s", (receipt_id,)  # noqa: S608
        )
        done = cur.fetchall()
        if done:
            version = _version(done[0])
            return _counts(version["version_no"], False, version["item_count"])
        cur.execute(
            _SELECT_VERSION + "WHERE household = %s ORDER BY version_no DESC LIMIT 1",
            (household,),
        )
        base_rows = cur.fetchall()
        base = _version(base_rows[0]) if base_rows else None
        base_items = _items_of(cur, base["id"]) if base else []
        merged = owner_config.merge(base_items, covered, new_items)
        problem = owner_config.check_merged(merged)
        if problem:
            raise ConfigPublishError(problem)
        kinds = sorted(set(base["kinds"] if base else []) | set(covered))
        digest = owner_config.content_hash(merged)
        if (
            base
            and base["content_sha256"] == digest
            and base["as_of"] == as_of
            and base["kinds"] == kinds
        ):
            return _counts(base["version_no"], False, len(merged))
        version_no = (base["version_no"] if base else 0) + 1
        values = (
            household,
            version_no,
            owner_config.SCHEMA_VERSION,
            as_of,
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            receipt_id,
            source_sha256,
            digest,
            json.dumps(kinds),
            len(merged),
            review_every_days,
        )
        cur.execute(
            f"INSERT INTO {CONFIG_VERSION_TABLE} ({', '.join(VERSION_COLUMNS)}) "  # noqa: S608
            f"VALUES ({', '.join(['%s'] * len(VERSION_COLUMNS))})",
            values,
        )
        cur.execute(
            f"SELECT id FROM {CONFIG_VERSION_TABLE} WHERE receipt_id = %s",  # noqa: S608
            (receipt_id,),
        )
        version_id = cur.fetchall()[0][0]
        for item in merged:
            cur.execute(
                f"INSERT INTO {CONFIG_ITEM_TABLE} "  # noqa: S608
                "(version_id, kind, item_key, schema_version, payload) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    version_id,
                    item["kind"],
                    item["key"],
                    item["schema_version"],
                    json.dumps(item["payload"], sort_keys=True),
                ),
            )
        conn.commit()
    except ConfigPublishError:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise ConfigPublishError(
            f"configuration publish rolled back ({type(exc).__name__})"
        ) from exc
    finally:
        conn.close()
    return _counts(version_no, True, len(merged))
