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


# --- bounded queue, shutdown and process exit -------------------------------------


@pytest.fixture
def small_queue(monkeypatch):
    """A one-slot queue in front of a worker that is stuck on its first write."""
    import queue

    monkeypatch.setattr(store, "_QUEUE", queue.Queue(maxsize=1))
    monkeypatch.setattr(store._STATE, "worker", None)
    monkeypatch.setattr(store._STATE, "drop_logged_until", None)
    monkeypatch.setattr(store, "BACKGROUND_WRITES", True)
    writer = BlockingWriter()
    monkeypatch.setattr(store, "_WRITER", writer)
    yield writer
    writer.release.set()


def test_a_full_queue_drops_the_write_with_one_warning_per_window(
    small_queue, caplog, monkeypatch
):
    clock = {"t": 1000.0}
    monkeypatch.setattr(store, "_monotonic", lambda: clock["t"])
    rows = [{"x": 1}]
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        store.schedule_persist("grades", {"symbol": "A"}, rows, b"[1]")
        assert small_queue.started.wait(5)  # the worker holds write A
        store.schedule_persist("grades", {"symbol": "B"}, rows, b"[1]")  # queued
        for symbol in "CDE":  # queue full: dropped
            store.schedule_persist("grades", {"symbol": symbol}, rows, b"[1]")
        dropped = [r for r in caplog.records if "queue is full" in r.getMessage()]
        assert len(dropped) == 1
        clock["t"] += store.STORE_RETRY_S + 1
        store.schedule_persist("grades", {"symbol": "F"}, rows, b"[1]")
        dropped = [r for r in caplog.records if "queue is full" in r.getMessage()]
        assert len(dropped) == 2
    small_queue.release.set()
    asyncio.run(store.drain())
    assert len(small_queue.statements) == 2  # A and B only


def test_dropped_writes_never_raise_and_leave_nothing_pending(small_queue):
    rows = [{"x": 1}]
    store.schedule_persist("grades", {"symbol": "A"}, rows, b"[1]")
    assert small_queue.started.wait(5)
    store.schedule_persist("grades", {"symbol": "B"}, rows, b"[1]")
    before = len(store._PENDING)
    for symbol in "CDE":
        store.schedule_persist("grades", {"symbol": symbol}, rows, b"[1]")
    assert len(store._PENDING) == before


def test_a_worker_that_cannot_start_never_fails_the_fetch(monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(store, "_ensure_worker", broken)
    before = set(store._PENDING)
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        store.schedule_persist("grades", {"symbol": "A"}, [{"x": 1}], b"[1]")
    assert set(store._PENDING) == before
    assert [r for r in caplog.records if "not scheduled" in r.getMessage()]


def test_a_stuck_write_does_not_keep_the_process_alive():
    """The writer is a daemon thread: exit never joins a hung database write."""
    import subprocess
    import sys
    from pathlib import Path

    provider = Path(store.__file__).resolve().parents[2]
    code = (
        "import threading\n"
        "from openbb_fmp_cached.utils import raw_response_store as s\n"
        "class W:\n"
        "    def ensure_tables(self): pass\n"
        "    def execute(self, *a): threading.Event().wait()\n"
        "    def executemany(self, *a): pass\n"
        "s._WRITER = W()\n"
        "for i in range(5):\n"
        "    s.schedule_persist('grades', {'symbol': str(i)}, [{'x': 1}], b'[1]')\n"
        "print('scheduled')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code.replace("\n", "\n")],
        capture_output=True,
        text=True,
        timeout=20,
        env={**__import__("os").environ, "PYTHONPATH": str(provider)},
    )
    assert result.returncode == 0, result.stderr[-400:]
    assert "scheduled" in result.stdout
