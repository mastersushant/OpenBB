# ruff: noqa: D103
"""Raw-store writes run in the background so a slow database never delays an answer."""

from __future__ import annotations

import asyncio
import logging
import threading

import pytest
from openbb_fmp_cached.utils import raw_response_store as store

pytestmark = pytest.mark.asyncio


class BlockingWriter:
    """A writer that waits for the test before it finishes (a slow database)."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.statements: list[tuple[str, tuple]] = []

    def ensure_tables(self) -> None:
        """No tables."""

    def execute(self, sql, params=()):
        self.started.set()
        assert self.release.wait(5), "test never released the writer"
        self.statements.append((sql, params))
        return 1

    def executemany(self, sql, rows):
        return len(rows)


@pytest.fixture
def background(monkeypatch):
    monkeypatch.setattr(store, "BACKGROUND_WRITES", True)
    writer = BlockingWriter()
    monkeypatch.setattr(store, "_WRITER", writer)
    return writer


async def test_the_caller_is_not_held_by_a_slow_write(background):
    store.schedule_persist("grades", {"symbol": "AAPL"}, [{"symbol": "AAPL"}], b"[1]")
    # we get here while the write is still blocked
    assert await asyncio.to_thread(background.started.wait, 5)
    assert background.statements == []
    background.release.set()
    await store.drain()
    assert len(background.statements) == 1


async def test_a_failing_background_write_is_logged_not_raised(background, caplog):
    def boom(*args, **kwargs):
        raise RuntimeError("secret-dsn-text")

    background.release.set()
    background.execute = boom  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        store.schedule_persist("grades", {"symbol": "A"}, [{"x": 1}], b"[1]")
        await store.drain()
    assert "secret-dsn-text" not in caplog.text
    assert [r for r in caplog.records if "not stored" in r.getMessage()]


async def test_fetcher_returns_before_the_write_finishes(background, monkeypatch):
    import httpx
    from openbb_fmp_cached import fmp_cached_provider

    real = httpx.AsyncClient

    class _Client(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(
                lambda request: httpx.Response(200, content=b'[{"symbol": "AAPL"}]')
            )
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    fetcher = fmp_cached_provider.fetcher_dict["SearchName"]
    rows = await asyncio.wait_for(
        fetcher.aextract_data(
            fetcher.transform_query({"query": "Apple"}), {"fmp_cached_api_key": "k"}
        ),
        timeout=3,
    )
    assert rows == [{"symbol": "AAPL"}]
    assert background.statements == [], "the write has not finished yet"
    background.release.set()
    await store.drain()
    assert len(background.statements) == 1
