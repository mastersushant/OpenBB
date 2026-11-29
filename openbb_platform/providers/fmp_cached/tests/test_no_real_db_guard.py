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
    pymysql.connect(host="127.0.0.1", user="u", password="p")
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
    assert "fmp_cached_tests_home_" not in os.path.expanduser("~")
    assert DatabaseConfig().config["user"]
    with (
        pytest.raises(testing.RealDatabaseBlockedError),
        get_connection_pool().get_connection(),
    ):
        pass  # pragma: no cover


def _load_record_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[4] / "scripts" / "pi_fmp_record.py"
    spec = importlib.util.spec_from_file_location("pi_fmp_record_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("extra", "expect_clear"), [([], False), (["--allow-db-writes"], True)]
)
def test_record_script_deletes_rows_only_with_flag(monkeypatch, extra, expect_clear):
    script = _load_record_script()
    cleared = MagicMock()
    monkeypatch.setattr(script, "_check_api_key", lambda: None)
    monkeypatch.setattr(script, "_clear_cache_for", cleared)
    monkeypatch.setattr(
        "sys.argv",
        ["pi_fmp_record.py", "--endpoint", "etf_holdings", "--dry-run", *extra],
    )
    assert script.main() == 0
    assert cleared.called is expect_clear
