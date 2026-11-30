"""Raw answers of the search-style fetchers in the MCP store tables (#1306).

``_SearchFetcherBase`` (``models/search_endpoints.py``) is a live pass-through.
After each good answer, this module writes FMP's raw bytes into the tables of
the ``fmp_cached`` MCP server (``openbb_fmp_cached_mcp.store``), so that the
OpenBB commands and the MCP server share them.

Parity with the MCP server comes from reusing its own code, not a copy:

- the row key is ``request_key`` over ``to_rest_params`` of the parameters
  actually sent to FMP, which is what the MCP server keys the same request by;
- the table and the TTL come from ``resolve_policy`` (``fmp_cached`` is a
  persistent store: only the ephemeral class expires; a series request without
  a date range is ephemeral there, so it is here);
- error bodies are filtered by the server's own ``is_error_body``.

Only 200 answers that are neither error bodies nor empty are stored. A store
failure is logged and never drops the fetched data. Writes are scheduled in the background (the fetch never waits on the
store) and run in a worker thread with a copy of the caller's context, so the ``database_override``
ContextVar still selects the database; table readiness and "store down"
back-off are tracked per database scope.

The MCP extension is optional: without it nothing is stored.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

#: Seconds to skip a database scope after its store failed to answer.
STORE_RETRY_S = 60
_EMPTY_BODIES = (b"[]", b"{}")

_lock = threading.Lock()
_ready: set[tuple[int, str | None]] = set()
_down_until: dict[tuple[int, str | None], float] = {}

#: Builds the MCP ``Store``; tests replace it with an SQLite-backed one.
_store_factory: Callable[[], Any] | None = None


def _default_store() -> Any:
    # pylint: disable-next=import-outside-toplevel
    from openbb_fmp_cached_mcp.store import MySqlDatabase, Store

    return Store(MySqlDatabase())


def set_store_factory(factory: Callable[[], Any] | None) -> None:
    """Replace the store factory (``None`` restores the MySQL one) and reset state."""
    global _store_factory  # noqa: PLW0603  # pylint: disable=global-statement
    with _lock:
        _store_factory = factory
        _ready.clear()
        _down_until.clear()


def _scope() -> tuple[int, str | None]:
    """Return the database scope of the current context (connection config, database)."""
    # pylint: disable-next=import-outside-toplevel
    from openbb_fmp_cached.utils.database import (
        _connection_config_override,
        _database_override,
    )

    config = _connection_config_override.get()
    return (0 if config is None else id(config), _database_override.get())


def mcp_route(path: str, sent: dict[str, Any]) -> tuple[str, str, str, dict[str, str]]:
    """Return the MCP ``(tool, endpoint, path, rest_params)`` for a REST call.

    ``path`` is the fetcher's path without the leading slash; ``sent`` holds
    the parameters sent to FMP (without the key). Raises ``LookupError`` when
    the MCP server has no endpoint for the path.
    """
    # pylint: disable=import-outside-toplevel
    from openbb_fmp_cached_mcp.endpoint_map import PARAM_RENAMES, load_endpoint_map
    from openbb_fmp_cached_mcp.upstream import to_rest_params

    rest_path = "/" + path.lstrip("/")
    for tool, endpoints in load_endpoint_map().items():
        for endpoint, spec in endpoints.items():
            if spec["path"] == rest_path:
                return tool, endpoint, rest_path, to_rest_params(sent, PARAM_RENAMES)
    raise LookupError(rest_path)


def mcp_args(endpoint: str, params: dict[str, str]) -> dict[str, Any]:
    """Hosted-tool arguments for REST ``params`` (``from`` -> ``from_date``)."""
    # pylint: disable-next=import-outside-toplevel
    from openbb_fmp_cached_mcp.endpoint_map import PARAM_RENAMES

    reverse = {rest: hosted for hosted, rest in PARAM_RENAMES.items()}
    return {"endpoint": endpoint, **{reverse.get(k, k): v for k, v in params.items()}}


def _write(path: str, sent: dict[str, Any], body: bytes) -> None:
    """Store one good answer (worker thread; raises on store failures)."""
    # pylint: disable=import-outside-toplevel
    from openbb_fmp_cached_mcp.policy import resolve_policy
    from openbb_fmp_cached_mcp.service import MAX_STORED_BODY_BYTES, object_rows
    from openbb_fmp_cached_mcp.store import (
        DOCUMENT_TABLE,
        EPHEMERAL_TABLE,
        request_key,
    )

    try:
        tool, endpoint, rest_path, params = mcp_route(path, sent)
    except LookupError:
        return
    if len(body) > MAX_STORED_BODY_BYTES:
        return
    scope = _scope()
    with _lock:
        if _down_until.get(scope, 0.0) > time.monotonic():
            return
        factory = _store_factory or _default_store
    store = factory()
    policy = resolve_policy(tool, mcp_args(endpoint, params), today=store.now().date())
    if policy.mode == "no-store":
        return
    try:
        if scope not in _ready:
            store.create_tables()
            with _lock:
                _ready.add(scope)
        persistent = policy.mode != "ephemeral"
        store.put_response(
            DOCUMENT_TABLE if persistent else EPHEMERAL_TABLE,
            request_key(rest_path, params),
            tool=tool,
            endpoint=endpoint,
            path=rest_path,
            params=params,
            retention=policy.retention,
            status=200,
            body=body,
            fresh_s=policy.refresh_s,
        )
        if policy.feed:
            rows = object_rows(body)
            if rows:
                store.put_feed_items(rest_path, rows)
    except Exception:
        with _lock:
            _ready.discard(scope)
            _down_until[scope] = time.monotonic() + STORE_RETRY_S
        raise


def storable(path: str, status: int, body: bytes) -> bool:
    """Return True for an answer the MCP server would keep as a good copy."""
    if status != 200:
        return False
    try:
        # pylint: disable-next=import-outside-toplevel
        from openbb_fmp_cached_mcp.service import is_error_body
    except ImportError:
        return False
    if body.strip() in _EMPTY_BODIES or is_error_body("/" + path, body):
        return False
    try:
        return json.loads(body) not in ([], {})
    except ValueError:
        return False


_pending: set[asyncio.Task[None]] = set()


def _log_task_failure(task: asyncio.Task[None]) -> None:
    _pending.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("fmp_cached: raw answer store task failed")


def schedule_raw_answer(
    path: str, sent: dict[str, Any], status: int, body: bytes
) -> None:
    """Store the answer in the background; the caller never waits on the store.

    The task copies the caller's context (database override) and is referenced
    until done so it is not garbage-collected. Without a running loop nothing
    is stored.
    """
    try:
        task = asyncio.get_running_loop().create_task(
            store_raw_answer(path, sent, status, body)
        )
    except RuntimeError:
        return
    _pending.add(task)
    task.add_done_callback(_log_task_failure)


async def wait_pending() -> None:
    """Wait for the scheduled background writes (tests, orderly shutdown)."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


async def store_raw_answer(
    path: str, sent: dict[str, Any], status: int, body: bytes
) -> None:
    """Store FMP's raw answer for ``path``/``sent``; never raises."""
    try:
        if not storable(path, status, body):
            return
        # ``to_thread`` runs with a copy of this context: the database
        # override ContextVar of the caller applies to the write.
        await asyncio.to_thread(_write, path, sent, body)
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        logger.warning(
            "fmp_cached: raw answer of %s not stored (%s)", path, type(exc).__name__
        )


__all__ = [
    "STORE_RETRY_S",
    "mcp_args",
    "mcp_route",
    "schedule_raw_answer",
    "set_store_factory",
    "storable",
    "store_raw_answer",
    "wait_pending",
]
