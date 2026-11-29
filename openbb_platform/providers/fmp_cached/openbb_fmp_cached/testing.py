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
from collections.abc import Callable
from typing import Any

import pymysql.connections  # type: ignore[import-untyped]

ALLOW_REAL_DB_ENV = "FMP_CACHED_TESTS_ALLOW_REAL_DB"
BLOCKED_MESSAGE = (
    "real MySQL disabled in tests; set "
    f"{ALLOW_REAL_DB_ENV}=1 and use a throwaway database"
)

_original_init = pymysql.connections.Connection.__init__


class RealDatabaseBlockedError(RuntimeError):
    """Raised when a test tries to open a real MySQL connection."""


def real_db_allowed() -> bool:
    """Return True when the operator explicitly opted in to a real database."""
    return os.environ.get(ALLOW_REAL_DB_ENV) == "1"


def _guarded_init(self: Any, *args: Any, **kwargs: Any) -> None:
    if real_db_allowed():
        return _original_init(self, *args, **kwargs)
    raise RealDatabaseBlockedError(BLOCKED_MESSAGE)


def install_db_guard() -> Callable[[], None]:
    """Install the guard and return a callable that removes it again."""
    pymysql.connections.Connection.__init__ = _guarded_init  # type: ignore[method-assign]

    def restore() -> None:
        pymysql.connections.Connection.__init__ = _original_init  # type: ignore[method-assign]

    return restore
