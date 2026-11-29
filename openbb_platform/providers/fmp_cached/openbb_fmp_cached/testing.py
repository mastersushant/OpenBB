"""Test-suite guard that stops unit tests from reaching a real MySQL server.

The provider reads MySQL credentials from ``~/.openbb_platform/user_settings.json``
(or ``DB_*`` environment variables). Unguarded test runs therefore connected to
the operator's live database and inserted, deleted and migrated real rows
(#1405). Suites that import ``openbb_fmp_cached`` install this guard from an
autouse session fixture::

    @pytest.fixture(scope="session", autouse=True)
    def _no_real_mysql():
        from openbb_fmp_cached.testing import install_db_guard

        restore = install_db_guard()
        yield
        restore()

What the guard does while installed:

* ``pymysql.connections.Connection.__init__`` (the class behind
  ``pymysql.connect``/``Connect``/``Connection``) raises
  :class:`RealDatabaseBlockedError`, so every code path, including ones added
  later, fails before a socket is opened. Tests that mock ``pymysql.connect``
  or the provider's connection helpers are unaffected.
* The environment and the user's settings are left alone (API keys in
  ``user_settings.json`` keep working); only the connection is refused.

Opt in with ``FMP_CACHED_TESTS_ALLOW_REAL_DB=1`` (checked on every connection
attempt) and only against a throwaway database, never the owner's cache.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pymysql.connections  # type: ignore[import-untyped]
import pymysql.err  # type: ignore[import-untyped]

ALLOW_REAL_DB_ENV = "FMP_CACHED_TESTS_ALLOW_REAL_DB"
LIVE_DATABASES = frozenset({"openbb_fmp_cache", "openbb_fmp_cache_test"})
SCRATCH_DATABASE = "openbb_fmp_cache_scratch"
BLOCKED_MESSAGE = (
    "real MySQL disabled in tests; set "
    f"{ALLOW_REAL_DB_ENV}=1 and use a throwaway database"
)

# If another copy of this module already installed the guard, keep the true
# original so copies never chain.
_current_init = pymysql.connections.Connection.__init__
_original_init = getattr(  # pylint: disable=protected-access
    _current_init, "_fmp_guard_original", _current_init
)


class RealDatabaseBlockedError(pymysql.err.OperationalError, RuntimeError):
    """Raised when a test tries to open a real MySQL connection.

    Subclasses ``pymysql.err.OperationalError`` so code that degrades on
    ``pymysql.MySQLError`` treats it as a database that is down.
    """

    def __init__(self, message: str = BLOCKED_MESSAGE) -> None:
        """Create the error with a single message argument."""
        super().__init__(message)


def real_db_allowed() -> bool:
    """Return True when the operator explicitly opted in to a real database."""
    return os.environ.get(ALLOW_REAL_DB_ENV) == "1"


def _configured_database() -> str | None:
    """Return the database the provider would use by default, if resolvable."""
    try:
        from openbb_fmp_cached.utils.database import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
            DatabaseConfig,
        )

        database = DatabaseConfig().config.get("database")
    except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        return None
    return database if isinstance(database, str) else None


_scratch_creation_depth = 0  # pylint: disable=invalid-name


@contextmanager
def allow_scratch_database_creation() -> Iterator[None]:
    """Permit database-less connections while a fixture creates the scratch DB.

    Only meaningful when opted in; it never allows a connection to a live or
    configured database, and the caller must create ``SCRATCH_DATABASE`` only.
    """
    global _scratch_creation_depth  # noqa: PLW0603  # pylint: disable=global-statement
    _scratch_creation_depth += 1
    try:
        yield
    finally:
        _scratch_creation_depth -= 1


def _refusal_for_opted_in(  # pylint: disable=too-many-return-statements
    kwargs: dict[str, Any],
) -> str | None:
    """Return why an opted-in connection must still be refused, else None."""
    if kwargs.get("read_default_file") or kwargs.get("read_default_group"):
        return "connections configured from an option file are refused"
    database = kwargs.get("database", kwargs.get("db"))
    if not isinstance(database, str) or not database:
        if _scratch_creation_depth > 0:
            return None  # a fixture is creating SCRATCH_DATABASE
        return "a connection without an explicit database name is refused"
    name = database.lower()
    if name == SCRATCH_DATABASE:
        return None
    configured = _configured_database()
    if configured is None:
        return (
            f"cannot tell whether {database!r} is live; "
            "only the scratch DB is allowed"
        )
    if name in LIVE_DATABASES or name == configured.lower():
        return f"refusing to connect to live database {database!r}"
    return None


def _guarded_init(self: Any, *args: Any, **kwargs: Any) -> None:
    if not real_db_allowed():
        raise RealDatabaseBlockedError(BLOCKED_MESSAGE)
    reason = _refusal_for_opted_in(kwargs)
    if reason:
        raise RealDatabaseBlockedError(
            f"{reason} from tests, even with {ALLOW_REAL_DB_ENV}=1; use a "
            f"throwaway database such as {SCRATCH_DATABASE!r}"
        )
    return _original_init(self, *args, **kwargs)


_guarded_init._fmp_guard_original = _original_init  # type: ignore[attr-defined]  # pylint: disable=protected-access


def install_db_guard() -> Callable[[], None]:
    """Install the guard and return a callable that removes it again."""
    previous = pymysql.connections.Connection.__init__
    pymysql.connections.Connection.__init__ = _guarded_init  # type: ignore[method-assign]

    def restore() -> None:
        pymysql.connections.Connection.__init__ = previous  # type: ignore[method-assign]

    return restore
