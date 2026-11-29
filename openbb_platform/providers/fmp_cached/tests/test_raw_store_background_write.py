# ruff: noqa: D103
"""Raw-store writes run in the background so a slow database never delays an answer."""

from __future__ import annotations

import asyncio
import logging
import threading

import pytest
from openbb_fmp_cached.utils import raw_response_store as store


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


@pytest.mark.asyncio
async def test_the_caller_is_not_held_by_a_slow_write(background):
    store.schedule_persist("grades", {"symbol": "AAPL"}, [{"symbol": "AAPL"}], b"[1]")
    # we get here while the write is still blocked
    assert await asyncio.to_thread(background.started.wait, 5)
    assert background.statements == []
    background.release.set()
    await store.drain()
    assert len(background.statements) == 1


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


# --- sync callers (obb.fmp_cached.* runs the coroutine in its own loop/portal) -------


def _run_fetch_with_slow_writer(runner, background, monkeypatch):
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

    async def call():
        return await fetcher.aextract_data(
            fetcher.transform_query({"query": "Apple"}), {"fmp_cached_api_key": "k"}
        )

    result: dict = {}

    def target():
        result["rows"] = runner(call)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=3)
    finished = not thread.is_alive()
    background.release.set()  # let the slow write end, whatever happened
    thread.join(timeout=5)
    return finished, result


def test_asyncio_run_does_not_wait_for_a_slow_write(background, monkeypatch):
    """``asyncio.run`` joins the default executor on exit; our writer is not in it."""
    finished, result = _run_fetch_with_slow_writer(
        lambda call: asyncio.run(call()), background, monkeypatch
    )
    assert finished, "the sync caller was held by the background write"
    assert result["rows"] == [{"symbol": "AAPL"}]


def test_anyio_portal_does_not_wait_for_a_slow_write(background, monkeypatch):
    anyio = pytest.importorskip("anyio")
    from anyio.from_thread import start_blocking_portal

    def runner(call):
        with start_blocking_portal() as portal:
            return portal.call(call)

    finished, result = _run_fetch_with_slow_writer(runner, background, monkeypatch)
    assert anyio is not None
    assert finished, "the portal shutdown was held by the background write"
    assert result["rows"] == [{"symbol": "AAPL"}]


def test_the_write_still_happens_after_the_caller_returned(background, monkeypatch):
    finished, _ = _run_fetch_with_slow_writer(
        lambda call: asyncio.run(call()), background, monkeypatch
    )
    assert finished
    deadline = 5.0
    import time

    end = time.monotonic() + deadline
    while not background.statements and time.monotonic() < end:
        time.sleep(0.05)
    assert len(background.statements) == 1


def test_drain_waits_only_for_writes_of_any_loop(background):
    """A write scheduled from one loop can be drained from another."""
    store.schedule_persist("grades", {"symbol": "A"}, [{"x": 1}], b"[1]")

    async def later():
        background.release.set()
        await store.drain()

    asyncio.run(later())
    assert len(background.statements) == 1
