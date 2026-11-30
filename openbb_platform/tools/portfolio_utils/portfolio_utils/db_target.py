"""Make a CLI ``--database`` flag authoritative for fmp_cached connections.

fmp_cached's ``DatabaseConfig`` prefers OpenBB user_settings ``mysql_*`` over the
``DB_NAME`` environment variable, so setting ``DB_NAME`` alone can be silently
ignored and a run can write to a different (possibly live) database. This pins
the context-local ``_database_override`` instead, then verifies what the pool
will really connect to, logging the database name (never host or credentials).
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class DatabaseTargetMismatch(RuntimeError):
    """``--database`` was given but the resolved database differs."""


def _default_db_module():
    from openbb_fmp_cached.utils import database  # noqa: PLC0415

    return database


def pin_database(database: str | None, db_module=None) -> str:
    """Apply ``--database`` (if any) for the rest of the process; return the name.

    Logs the resolved database name at INFO. Raises ``DatabaseTargetMismatch``
    when ``database`` was requested but the connection would use another name.
    """
    db = db_module if db_module is not None else _default_db_module()
    if database:
        db._database_override.set(db.safe_identifier(database))  # noqa: SLF001
    pool = db.get_connection_pool()
    resolved = pool.connection_params.get("database")
    logger.info("target database: %s", resolved)
    if database and resolved != database:
        raise DatabaseTargetMismatch(
            f"--database {database!r} was requested but the connection resolves "
            f"to {resolved!r}; aborting before any write"
        )
    return resolved
