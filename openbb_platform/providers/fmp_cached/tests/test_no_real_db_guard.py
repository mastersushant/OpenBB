"""Regression tests for #1405: tests must not reach a real MySQL server."""

# ruff: noqa: D103, S106

from __future__ import annotations

import os
from unittest.mock import MagicMock

import pymysql
import pytest
from openbb_fmp_cached import testing
from openbb_fmp_cached.utils import database
from openbb_fmp_cached.utils.database import DatabaseConfig, get_connection_pool


def test_pool_connection_factory_is_blocked(monkeypatch):
    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
    monkeypatch.setenv("DB_USER", "someone")
    monkeypatch.setenv("DB_PASSWORD", "pw")
    monkeypatch.setattr(database, "_connection_pool", None)
    with pytest.raises(
        RuntimeError, match="real MySQL disabled in tests"
    ), get_connection_pool().get_connection():
        pass  # pragma: no cover


def test_every_pymysql_entry_point_is_blocked(monkeypatch):
    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
    for factory in (
        pymysql.connect,
        pymysql.Connect,
        pymysql.Connection,
        pymysql.connections.Connection,
    ):
        with pytest.raises(testing.RealDatabaseBlockedError):
            factory(host="127.0.0.1", user="u", password="p")


def test_non_unit_opt_in_value_stays_blocked(monkeypatch):
    monkeypatch.setenv(testing.ALLOW_REAL_DB_ENV, "true")
    with pytest.raises(testing.RealDatabaseBlockedError):
        pymysql.connect(host="127.0.0.1", user="u", password="p")


def test_opt_in_reaches_the_real_factory(monkeypatch):
    fake_init = MagicMock(return_value=None)
    monkeypatch.setattr(testing, "_original_init", fake_init)
    monkeypatch.setenv(testing.ALLOW_REAL_DB_ENV, "1")
    monkeypatch.setattr(testing, "_configured_database", lambda: None)
    pymysql.connect(
        host="127.0.0.1", user="u", password="p", database=testing.SCRATCH_DATABASE
    )
    assert fake_init.call_count == 1


def test_guard_active_at_session_start():
    with pytest.raises(testing.RealDatabaseBlockedError):
        pymysql.connect(host="127.0.0.1", user="u", password="p")


def test_real_home_config_still_cannot_connect(monkeypatch):
    """Settings resolve from the real home, yet connecting raises the guard error."""
    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
    monkeypatch.setenv("DB_USER", "someone")
    monkeypatch.setenv("DB_PASSWORD", "pw")
    monkeypatch.setattr(database, "_connection_pool", None)
    assert DatabaseConfig().config["user"]
    with (
        pytest.raises(testing.RealDatabaseBlockedError),
        get_connection_pool().get_connection(),
    ):
        pass  # pragma: no cover


def test_install_leaves_environment_alone(monkeypatch):
    monkeypatch.setenv("DB_NAME", "keepme")
    before = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "DB_NAME")}
    restore = testing.install_db_guard()
    try:
        assert before == {k: os.environ.get(k) for k in before}
    finally:
        restore()


def test_blocked_error_looks_like_a_down_database():
    err = testing.RealDatabaseBlockedError()
    assert isinstance(err, pymysql.err.OperationalError)
    assert isinstance(err, pymysql.MySQLError)
    assert isinstance(err, RuntimeError)
    assert "real MySQL disabled in tests" in str(err)


@pytest.mark.parametrize("kw", ["database", "db"])
@pytest.mark.parametrize("name", ["openbb_fmp_cache", "openbb_fmp_cache_test"])
def test_opt_in_still_refuses_live_databases(monkeypatch, kw, name):
    fake_init = MagicMock(return_value=None)
    monkeypatch.setattr(testing, "_original_init", fake_init)
    monkeypatch.setenv(testing.ALLOW_REAL_DB_ENV, "1")
    with pytest.raises(testing.RealDatabaseBlockedError, match="live database"):
        pymysql.connect(host="127.0.0.1", user="u", password="p", **{kw: name})
    assert fake_init.call_count == 0
    monkeypatch.setattr(testing, "_configured_database", lambda: "my_live_cache")
    pymysql.connect(host="127.0.0.1", user="u", password="p", **{kw: "scratch_db"})
    assert fake_init.call_count == 1


@pytest.fixture
def opted_in(monkeypatch):
    fake_init = MagicMock(return_value=None)
    monkeypatch.setattr(testing, "_original_init", fake_init)
    monkeypatch.setenv(testing.ALLOW_REAL_DB_ENV, "1")
    monkeypatch.setattr(testing, "_configured_database", lambda: "my_live_cache")
    return fake_init


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"database": ""},
        {"database": "scratch_db", "read_default_file": "~/.my.cnf"},
        {"database": "my_live_cache"},
        {"db": "MY_LIVE_CACHE"},
    ],
)
def test_opted_in_still_refuses_unsafe_connections(opted_in, kwargs):
    with pytest.raises(testing.RealDatabaseBlockedError):
        pymysql.connect(host="127.0.0.1", user="u", password="p", **kwargs)
    assert opted_in.call_count == 0


def test_opted_in_allows_the_scratch_database_even_if_configured(opted_in, monkeypatch):
    monkeypatch.setattr(
        testing, "_configured_database", lambda: testing.SCRATCH_DATABASE
    )
    pymysql.connect(
        host="127.0.0.1", user="u", password="p", database=testing.SCRATCH_DATABASE
    )
    assert opted_in.call_count == 1


def test_record_script_child_never_gets_the_db_opt_in(monkeypatch):
    script = _load_record_script()
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["env"] = kwargs.get("env")
        return MagicMock(returncode=1)

    monkeypatch.setattr(script, "_check_api_key", lambda: None)
    monkeypatch.setattr(script.subprocess, "run", fake_run)
    monkeypatch.setenv(testing.ALLOW_REAL_DB_ENV, "1")
    monkeypatch.setattr("sys.argv", ["pi_fmp_record.py"])
    script.main()
    assert (
        seen["args"][seen["args"].index("-m", 3) + 1]
        == "record_http and not integration"
    )
    assert seen["env"] is not None
    assert testing.ALLOW_REAL_DB_ENV not in seen["env"]


def test_a_second_copy_of_the_module_does_not_chain():
    import importlib.util

    spec = importlib.util.spec_from_file_location("_guard_copy", testing.__file__)
    copy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(copy)
    assert copy._original_init is testing._original_init  # noqa: SLF001


def _load_record_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[4] / "scripts" / "pi_fmp_record.py"
    spec = importlib.util.spec_from_file_location("pi_fmp_record_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_record_script_never_touches_mysql(monkeypatch):
    script = _load_record_script()
    assert not hasattr(script, "_clear_cache_for")
    assert "--allow-db-writes" not in script.__doc__
    monkeypatch.setattr(script, "_check_api_key", lambda: None)
    monkeypatch.setattr(
        "sys.argv", ["pi_fmp_record.py", "--endpoint", "etf_holdings", "--dry-run"]
    )
    assert script.main() == 0


def test_opted_in_refuses_non_scratch_when_configured_db_is_unknown(
    opted_in, monkeypatch
):
    monkeypatch.setattr(testing, "_configured_database", lambda: None)
    with pytest.raises(testing.RealDatabaseBlockedError, match="only the scratch"):
        pymysql.connect(host="127.0.0.1", user="u", password="p", database="x_db")
    pymysql.connect(
        host="127.0.0.1", user="u", password="p", database=testing.SCRATCH_DATABASE
    )
    assert opted_in.call_count == 1


def test_database_less_connect_only_inside_scratch_creation(opted_in):
    with pytest.raises(testing.RealDatabaseBlockedError):
        pymysql.connect(host="127.0.0.1", user="u", password="p")
    with testing.allow_scratch_database_creation():
        pymysql.connect(host="127.0.0.1", user="u", password="p")
        with pytest.raises(testing.RealDatabaseBlockedError):
            pymysql.connect(
                host="127.0.0.1", user="u", password="p", database="openbb_fmp_cache"
            )
    assert opted_in.call_count == 1
    with pytest.raises(testing.RealDatabaseBlockedError):
        pymysql.connect(host="127.0.0.1", user="u", password="p")


def _eh_rows():
    return [
        {
            "date": "2024-01-02",
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 10,
        }
    ]


def test_store_returns_false_on_connection_errors_and_logs_code(monkeypatch, caplog):
    from openbb_fmp_cached.models import equity_historical as eh

    query = MagicMock(symbol="AAPL")
    monkeypatch.setattr(
        eh,
        "execute_many",
        MagicMock(side_effect=pymysql.err.OperationalError(2003, "cannot connect")),
    )
    with caplog.at_level("WARNING"):
        assert eh._store_in_database_cache(query, _eh_rows()) is False  # noqa: SLF001
    assert any("2003" in r.getMessage() for r in caplog.records)
    with pytest.raises(pymysql.err.OperationalError):
        eh._store_in_database_cache(query, _eh_rows(), strict=True)  # noqa: SLF001


@pytest.mark.parametrize(
    "exc",
    [
        pymysql.err.DataError(1264, "out of range"),
        pymysql.err.IntegrityError(1062, "dup"),
        pymysql.err.ProgrammingError(1146, "no table"),
    ],
)
def test_store_reraises_non_connection_errors(monkeypatch, exc):
    from openbb_fmp_cached.models import equity_historical as eh

    monkeypatch.setattr(eh, "execute_many", MagicMock(side_effect=exc))
    with pytest.raises(type(exc)):
        eh._store_in_database_cache(  # noqa: SLF001
            MagicMock(symbol="AAPL"), _eh_rows()
        )


def _fetcher_env(monkeypatch, store):
    import datetime as dt

    from openbb_fmp_cached.models import equity_historical as eh

    start, end = dt.date(2024, 1, 2), dt.date(2024, 1, 3)
    fresh = [{"date": "2024-01-02", "close": 1.5}]

    async def fake_direct(*_a, **_k):
        return [dict(r) for r in fresh]

    monkeypatch.setattr(eh, "init_database", lambda *a, **k: True)
    monkeypatch.setattr(eh, "_analyze_cache_gaps", lambda q: ([], [(start, end)]))
    monkeypatch.setattr(eh, "_fetch_from_fmp_direct", fake_direct)
    monkeypatch.setattr(eh, "_store_in_database_cache", store)
    query = eh.FMPCachedEquityHistoricalQueryParams(
        symbol="AAPL", start_date=start, end_date=end
    )
    return eh, query, fresh


def test_fetcher_returns_fresh_rows_when_cache_write_fails(monkeypatch):
    import asyncio

    eh, query, fresh = _fetcher_env(monkeypatch, lambda *a, **k: False)
    out = asyncio.run(
        eh.FMPCachedEquityHistoricalFetcher.aextract_data(query, {"fmp_api_key": "k"})
    )
    assert [(r["date"], r["close"]) for r in out] == [
        (r["date"], r["close"]) for r in fresh
    ]


def test_fetcher_returns_fresh_rows_when_store_raises_data_error(monkeypatch):
    import asyncio

    def boom(*_a, **_k):
        raise pymysql.err.DataError(1264, "out of range")

    eh, query, fresh = _fetcher_env(monkeypatch, boom)
    out = asyncio.run(
        eh.FMPCachedEquityHistoricalFetcher.aextract_data(query, {"fmp_api_key": "k"})
    )
    assert [(r["date"], r["close"]) for r in out] == [
        (r["date"], r["close"]) for r in fresh
    ]


def test_root_conftest_installs_the_guard_for_every_suite():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "conftest.py"
    spec = importlib.util.spec_from_file_location("_root_conftest_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module._install_fmp_cached_db_guard)  # noqa: SLF001
    before = pymysql.connections.Connection.__init__
    try:
        pymysql.connections.Connection.__init__ = testing._original_init  # noqa: SLF001
        module.pytest_configure()
        with pytest.raises(RuntimeError, match="real MySQL disabled"):
            pymysql.connect(host="127.0.0.1", user="u", password="p")
    finally:
        pymysql.connections.Connection.__init__ = before


@pytest.mark.parametrize("code", [1054, 1205, 1213, 1045])
def test_store_reraises_non_connection_operational_errors(monkeypatch, code):
    from openbb_fmp_cached.models import equity_historical as eh

    monkeypatch.setattr(
        eh,
        "execute_many",
        MagicMock(side_effect=pymysql.err.OperationalError(code, "not a connection")),
    )
    with pytest.raises(pymysql.err.OperationalError):
        eh._store_in_database_cache(  # noqa: SLF001
            MagicMock(symbol="AAPL"), _eh_rows()
        )


@pytest.mark.parametrize("code", [2002, 2003, 2006, 2013])
def test_store_returns_false_only_for_connection_codes(monkeypatch, code):
    from openbb_fmp_cached.models import equity_historical as eh

    monkeypatch.setattr(
        eh,
        "execute_many",
        MagicMock(side_effect=pymysql.err.OperationalError(code, "gone")),
    )
    assert (
        eh._store_in_database_cache(MagicMock(symbol="A"), _eh_rows()) is False
    )  # noqa: SLF001


def test_setup_test_database_does_not_connect_when_not_opted_in(monkeypatch):
    """FMP_CACHE_AUTO_CREATE_DB=true in a dev env must not break unit tests."""
    import sys

    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
    monkeypatch.setenv("FMP_CACHE_AUTO_CREATE_DB", "true")
    fixture = sys.modules["tests.conftest"].setup_test_database
    func = (
        fixture._get_wrapped_function()  # noqa: SLF001
        if hasattr(fixture, "_get_wrapped_function")
        else fixture.__wrapped__
    )
    gen = func()
    next(gen)  # must not raise RealDatabaseBlockedError
    gen.close()


def test_repo_root_conftest_guards_suites_outside_openbb_platform():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[4] / "conftest.py"
    assert path.is_file()
    spec = importlib.util.spec_from_file_location("_repo_root_conftest", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    before = pymysql.connections.Connection.__init__
    try:
        pymysql.connections.Connection.__init__ = testing._original_init  # noqa: SLF001
        module.pytest_configure(None)
        with pytest.raises(RuntimeError, match="real MySQL disabled"):
            pymysql.connect(host="127.0.0.1", user="u", password="p")
    finally:
        pymysql.connections.Connection.__init__ = before
