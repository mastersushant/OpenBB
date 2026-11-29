# ruff: noqa: D103
"""Raw-store writes use a short connect timeout; other callers are unchanged (#1306)."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock

from openbb_fmp_cached.utils import database, raw_response_store


def _capture(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def fake_connect(**kwargs):
        calls.append(kwargs)
        return MagicMock()

    monkeypatch.setattr(database.pymysql, "connect", fake_connect)
    monkeypatch.setattr(
        database,
        "get_connection_pool",
        lambda: database.ConnectionPool(
            MagicMock(connection_params={"host": "h", "user": "u"})
        ),
    )
    return calls


def test_default_connection_has_no_timeout_override(monkeypatch):
    calls = _capture(monkeypatch)
    with database.get_connection_pool().get_connection():
        pass
    assert "connect_timeout" not in calls[0]


def test_short_connect_timeout_applies_inside_the_context_only(monkeypatch):
    calls = _capture(monkeypatch)
    with database.short_connect_timeout(2.0):
        with database.get_connection_pool().get_connection():
            pass
    with database.get_connection_pool().get_connection():
        pass
    assert calls[0]["connect_timeout"] == 2.0
    assert "connect_timeout" not in calls[1]


def test_the_store_writer_connects_with_a_short_timeout(monkeypatch):
    seen: list[float | None] = []

    @contextmanager
    def fake_pool_connection():
        seen.append(database._connect_timeout_override.get())
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value.rowcount = 1
        yield conn

    pool = MagicMock()
    pool.get_connection = fake_pool_connection
    monkeypatch.setattr(database, "get_connection_pool", lambda: pool)
    writer = raw_response_store._MySqlWriter()
    writer.execute("INSERT INTO t VALUES (%s)", (1,))
    writer.executemany("INSERT INTO t VALUES (%s)", [(1,)])
    assert seen == [raw_response_store.WRITE_CONNECT_TIMEOUT_S] * 2
    assert database._connect_timeout_override.get() is None
