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
    with pytest.raises(testing.RealDatabaseBlockedError, match="refusing to connect"):
        pymysql.connect(host="127.0.0.1", user="u", password="p", **{kw: name})
    assert fake_init.call_count == 0
    # allowlist: even an innocent-looking name is refused
    with pytest.raises(testing.RealDatabaseBlockedError, match="refusing to connect"):
        pymysql.connect(host="127.0.0.1", user="u", password="p", **{kw: "scratch_db"})
    assert fake_init.call_count == 0
    pymysql.connect(
        host="127.0.0.1", user="u", password="p", **{kw: testing.SCRATCH_DATABASE}
    )
    assert fake_init.call_count == 1


@pytest.fixture
def opted_in(monkeypatch):
    fake_init = MagicMock(return_value=None)
    monkeypatch.setattr(testing, "_original_init", fake_init)
    monkeypatch.setenv(testing.ALLOW_REAL_DB_ENV, "1")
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


def test_opted_in_allows_the_scratch_database(opted_in):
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


def test_opted_in_is_an_allowlist_of_the_scratch_database(opted_in):
    with pytest.raises(testing.RealDatabaseBlockedError, match="refusing to connect"):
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


def test_root_conftest_installs_the_guard_for_every_suite(monkeypatch):
    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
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


def _load_provider_conftest():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("_provider_conftest_copy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _unwrap(fixture):
    return (
        fixture._get_wrapped_function()  # noqa: SLF001
        if hasattr(fixture, "_get_wrapped_function")
        else fixture.__wrapped__
    )


def test_setup_test_database_does_not_connect_when_not_opted_in(monkeypatch):
    """FMP_CACHE_AUTO_CREATE_DB=true in a dev env must not break unit tests."""
    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
    monkeypatch.setenv("FMP_CACHE_AUTO_CREATE_DB", "true")
    gen = _unwrap(_load_provider_conftest().setup_test_database)()
    next(gen)  # must not raise RealDatabaseBlockedError
    gen.close()


def test_setup_test_tables_scopes_the_scratch_override_to_one_test():
    """After a setup_test_tables test the configured pool is back (no leak)."""
    from openbb_fmp_cached.utils import database

    from . import test_equity_historical_cached as mod

    before = database._database_override.get()  # noqa: SLF001
    gen = _unwrap(mod.setup_test_tables)(None)
    next(gen)
    assert database._database_override.get() == testing.SCRATCH_DATABASE  # noqa: SLF001
    gen.close()
    assert database._database_override.get() == before  # noqa: SLF001


def test_session_setup_does_not_leave_the_override_set(monkeypatch):
    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
    from openbb_fmp_cached.utils import database

    gen = _unwrap(_load_provider_conftest().setup_test_database)()
    next(gen)
    assert database._database_override.get() is None  # noqa: SLF001
    gen.close()


def test_repo_root_conftest_guards_suites_outside_openbb_platform(monkeypatch):
    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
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


def test_fmp_cached_mcp_conftest_installs_the_guard_at_configure_time(monkeypatch):
    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[3]
        / "extensions"
        / "fmp_cached_mcp"
        / "tests"
        / "conftest.py"
    )
    spec = importlib.util.spec_from_file_location("_mcp_conftest_under_test", path)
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


def test_integration_skip_applies_only_to_this_suites_items(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.delenv(testing.ALLOW_REAL_DB_ENV, raising=False)
    provider_conftest = _load_provider_conftest()
    here = Path(__file__).resolve().parent

    def make(path, integration=True):
        added = []
        return SimpleNamespace(
            path=path,
            get_closest_marker=lambda name: object() if integration else None,
            add_marker=added.append,
            added=added,
        )

    inside = make(here / "test_x.py")
    inside_unit = make(here / "test_y.py", integration=False)
    outside = make(here.parents[3] / "extensions" / "backtest" / "tests" / "t.py")
    provider_conftest._skip_unopted_integration(  # noqa: SLF001
        [inside, inside_unit, outside]
    )
    assert len(inside.added) == 1
    assert inside_unit.added == []
    assert outside.added == []  # another suite's integration test is left alone

    monkeypatch.setenv(testing.ALLOW_REAL_DB_ENV, "1")
    again = make(here / "test_z.py")
    provider_conftest._skip_unopted_integration([again])  # noqa: SLF001
    assert again.added == []
