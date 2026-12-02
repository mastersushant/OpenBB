"""Unit tests for synchronous MySQL database utilities."""

import asyncio
import os
from unittest.mock import MagicMock, patch

import pymysql
import pytest
from openbb_fmp_cached.utils import database
from openbb_fmp_cached.utils.database import (
    ConnectionPool,
    DatabaseConfig,
    get_connection_pool,
)


def _configured_pool(database_name: str = "configured_db") -> ConnectionPool:
    config = DatabaseConfig.__new__(DatabaseConfig)
    config.config = {
        "host": "localhost",
        "port": 3306,
        "user": "tester",
        "password": "secret",
        "database": database_name,
        "charset": "utf8mb4",
        "test_mode": False,
    }
    return ConnectionPool(config)


def test_database_override_is_scoped_and_nested(monkeypatch):
    """Explicit database selection must restore the prior request scope."""
    configured_pool = _configured_pool()
    monkeypatch.setattr(database, "_connection_pool", configured_pool)

    assert get_connection_pool().connection_params["database"] == "configured_db"
    with database.database_override("alternate_db"):
        assert get_connection_pool().connection_params["database"] == "alternate_db"
        with database.database_override("nested_db"):
            assert get_connection_pool().connection_params["database"] == "nested_db"
        assert get_connection_pool().connection_params["database"] == "alternate_db"
    assert get_connection_pool() is configured_pool
    assert get_connection_pool().connection_params["database"] == "configured_db"


def test_database_override_rejects_invalid_identifier(monkeypatch):
    """A caller-controlled database name is rejected before any DB connection."""
    monkeypatch.setattr(database, "_connection_pool", _configured_pool())

    with (
        pytest.raises(ValueError, match="Invalid SQL identifier"),
        database.database_override("alternate; DROP DATABASE configured_db"),
    ):
        pass


def test_database_override_isolated_between_async_tasks(monkeypatch):
    """Concurrent provider calls must not observe each other's database."""
    monkeypatch.setattr(database, "_connection_pool", _configured_pool())

    async def read_scoped_database(name: str) -> str:
        with database.database_override(name):
            await asyncio.sleep(0)
            return get_connection_pool().connection_params["database"]

    async def gather_results() -> list[str]:
        return list(
            await asyncio.gather(
                read_scoped_database("request_a"),
                read_scoped_database("request_b"),
            )
        )

    assert asyncio.run(gather_results()) == ["request_a", "request_b"]
    assert get_connection_pool().connection_params["database"] == "configured_db"


def test_init_database_scopes_fresh_config_through_table_creation(monkeypatch):
    """Schema creation must not fall back to a stale global connection pool."""
    stale_pool = _configured_pool("stale_db")
    fresh_config = DatabaseConfig.__new__(DatabaseConfig)
    fresh_config.config = {
        **stale_pool.config.config,
        "user": "fresh_user",
        "database": "fresh_db",
    }
    monkeypatch.setattr(database, "_connection_pool", stale_pool)
    monkeypatch.setattr(database, "DatabaseConfig", lambda: fresh_config)
    monkeypatch.setattr(database.pymysql, "connect", MagicMock())

    observed: list[dict] = []

    def fake_create_all_tables():
        observed.append(get_connection_pool().connection_params)
        return True

    monkeypatch.setattr(
        "openbb_fmp_cached.utils.cache_schema.create_all_tables",
        fake_create_all_tables,
    )

    assert database.init_database(auto_create=True) is True
    assert observed == [
        {
            "host": "localhost",
            "port": 3306,
            "user": "fresh_user",
            "password": "secret",
            "database": "fresh_db",
            "charset": "utf8mb4",
        }
    ]
    assert get_connection_pool() is stale_pool


class TestDatabaseConfig:
    """Test database configuration management."""

    def test_missing_credentials_fail_fast(self):
        """No settings + no env vars must raise (no hardcoded credential defaults)."""
        with patch("os.path.exists", return_value=False), patch.dict(
            os.environ, {}, clear=True
        ), pytest.raises(ValueError):
            DatabaseConfig()

    def test_credentials_from_env(self):
        """Credentials are sourced from DB_USER/DB_PASSWORD env vars."""
        env = {"DB_USER": "tester", "DB_PASSWORD": "secret"}
        with patch("os.path.exists", return_value=False), patch.dict(
            os.environ, env, clear=True
        ):
            config = DatabaseConfig()
            assert config.config["host"] == "localhost"
            assert config.config["port"] == 3306
            assert config.config["user"] == "tester"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_connection_error_log_omits_driver_message(caplog):
    """#1313: the driver message can carry the DB user and host."""
    import logging

    import pymysql
    from openbb_fmp_cached.utils.database import ConnectionPool

    class _Conn:
        def close(self):
            pass

    pool = ConnectionPool.__new__(ConnectionPool)
    pool.database = None
    pool.config = type("C", (), {"connection_params": {}})()
    with patch("pymysql.connect", return_value=_Conn()), caplog.at_level(logging.ERROR):
        with pytest.raises(pymysql.err.OperationalError):
            with pool.get_connection():
                raise pymysql.err.OperationalError(
                    1045, "Access denied for 'secret-user'@'secret-host'"
                )
    text = caplog.text
    assert "secret-user" not in text and "secret-host" not in text
    assert "OperationalError 1045" in text


@pytest.mark.parametrize(
    "call",
    ["_ensure", "migration_ran", "record_migration", "list_migrations"],
)
def test_migration_helpers_log_sanitized_errors(call, caplog):
    """#1426: warnings carry the exception type, never user@host or DSNs."""
    import logging

    from openbb_fmp_cached.utils import database as db

    msg = (
        "Can't connect to MySQL server on 'db.internal.example' (10061) "
        "user 'bob'@'10.1.2.3' mysql://bob:pw@db.internal.example:3306/x "
        "host=db.internal.example:3306"
    )

    def boom(*_a, **_k):
        raise RuntimeError(msg)

    funcs = {
        "_ensure": lambda: db._ensure_schema_version_table(),
        "migration_ran": lambda: db.migration_ran("v1"),
        "record_migration": lambda: db.record_migration("v1"),
        "list_migrations": db.list_migrations,
    }
    with patch.object(db, "execute_query", boom), caplog.at_level(logging.WARNING):
        funcs[call]()
    text = caplog.text
    for secret in (
        "db.internal.example",
        "10.1.2.3",
        "bob",
        "3306",
        "mysql://",
        "Can't connect",
    ):
        assert secret not in text
    assert "RuntimeError" in text


@pytest.mark.parametrize(
    "exc,leaks",
    [
        (
            OSError("failed bob@10.1.2.3 via pymysql://u:p@h.example:3306/db"),
            ["bob", "h.example", "3306"],
        ),
        (
            pymysql.err.OperationalError(1130, "Host 'db.corp' is not allowed"),
            ["db.corp"],
        ),
        (
            pymysql.err.OperationalError(2003, "Can't connect to [fe80::1]:3306"),
            ["fe80", "3306"],
        ),
        (
            pymysql.err.OperationalError(
                2003, "Can't connect to MySQL server on dbhost1"
            ),
            ["dbhost1"],
        ),
        (
            pymysql.err.OperationalError(1049, "Unknown database 'x'"),
            ["'x'", "Unknown database"],
        ),
    ],
)
def test_sanitize_exception_is_an_allowlist(exc, leaks):
    from openbb_fmp_cached.utils.database import sanitize_exception

    out = sanitize_exception(exc)
    assert out.startswith(type(exc).__name__)
    for leak in leaks:
        assert leak not in out


def test_sanitize_exception_known_code_gets_fixed_hint():
    from openbb_fmp_cached.utils.database import sanitize_exception

    exc = pymysql.err.OperationalError(1049, "Unknown database 'x'")
    assert sanitize_exception(exc) == "OperationalError 1049 (unknown database)"


def test_replace_rows_rollback_failure_log_has_no_driver_text(caplog):
    """#1426: the rollback-failure ERROR log carries no user@host."""
    import logging

    secret = "Access denied for 'secret-user'@'secret-host'"

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a):
            raise pymysql.err.OperationalError(1045, secret)

    class _Conn:
        def cursor(self):
            return _Cursor()

        def rollback(self):
            raise pymysql.err.OperationalError(2013, "lost 'rb-host'")

        def close(self):
            pass

    pool = MagicMock()
    pool.connection_params = {}
    with patch.object(database, "get_connection_pool", return_value=pool), patch(
        "pymysql.connect", return_value=_Conn()
    ), caplog.at_level(logging.ERROR), pytest.raises(pymysql.err.OperationalError):
        database.replace_rows("t", "k", 1, [{"a": 1}])
    assert "secret-user" not in caplog.text and "rb-host" not in caplog.text
    assert "OperationalError 1045" in caplog.text
