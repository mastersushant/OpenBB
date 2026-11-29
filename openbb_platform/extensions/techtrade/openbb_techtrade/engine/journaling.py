"""Opt-in, context-scoped journaling for scan / plan / simulate (#157 part A).

Journaling is OFF by default. It is enabled only from Python, for the current context::

    with journal_context("run-1.ndjson"):
        plans = obb.techtrade.scan().results

SECURITY: there is deliberately NO ``journal_path`` parameter on the public router commands --
OpenBB derives the REST / OpenAPI / MCP schema from command signatures, so such a parameter would
let an API caller pick a file-write path. The path is supplied only through this Python-only
context.

Path policy (:func:`resolve_journal_path`): a *relative* path is resolved under the allowed base
directory (default ``~/.openbb_platform/journals``) and must stay inside it (``..`` traversal and
symlink escapes are rejected); an *absolute* path is accepted only because the caller is in-process
Python. The file must end in ``.ndjson`` / ``.jsonl``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from openbb_core_journal import JournalWriter

from openbb_techtrade.journal_events import EVENT_TYPES

_SUFFIXES = (".ndjson", ".jsonl")

_ACTIVE: ContextVar[tuple[JournalWriter, str] | None] = ContextVar(
    "techtrade_journal", default=None
)


_PLAN: ContextVar[str | None] = ContextVar("techtrade_journal_plan", default=None)

#: Event types that belong to one plan; they are stamped with the active ``plan_id`` (#157 replay).
_PLAN_EVENTS = frozenset(
    {
        "signal_ranked",
        "plan_sized",
        "order_generated",
        "fill_simulated",
        "recommendation_built",
    }
)


def plan_id_for(segment: str, symbol: str) -> str:
    """Return the journal id of the plan for ``symbol`` in ``segment`` (unique within one scan)."""
    return f"{segment}:{symbol}"


@contextmanager
def plan_scope(plan_id: str) -> Iterator[None]:
    """Stamp every plan-level event emitted inside the block with ``plan_id``."""
    token = _PLAN.set(plan_id)
    try:
        yield
    finally:
        _PLAN.reset(token)


def default_journal_dir() -> Path:
    """Return the default allowed journal directory under the user's OpenBB data dir."""
    return Path.home() / ".openbb_platform" / "journals"


def resolve_journal_path(
    journal_path: str | Path, base_dir: Path | None = None
) -> Path:
    """Resolve ``journal_path`` to an absolute path, enforcing the path policy.

    Raises
    ------
    ValueError
        On a bad suffix, or a relative path that escapes ``base_dir``.
    """
    path = Path(journal_path)
    if path.suffix.lower() not in _SUFFIXES:
        raise ValueError(f"journal path must end in one of {_SUFFIXES}: {path.name!r}")
    if path.is_absolute():
        return path.resolve()
    base = (base_dir or default_journal_dir()).resolve()
    resolved = (base / path).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(
            f"journal path escapes the allowed directory {base}: {journal_path!s}"
        )
    return resolved


@contextmanager
def journal_context(
    journal_path: str | Path,
    *,
    session_id: str | None = None,
    base_dir: Path | None = None,
) -> Iterator[Path]:
    """Journal scan / plan / simulate events to ``journal_path`` for the current context."""
    path = resolve_journal_path(journal_path, base_dir)
    sid = session_id or uuid4().hex
    writer = JournalWriter(path, session_id=sid)
    token = _ACTIVE.set((writer, sid))
    try:
        yield path
    finally:
        _ACTIVE.reset(token)
        writer.close()


def journaling_active() -> bool:
    """Return whether a journal is active in the current context."""
    return _ACTIVE.get() is not None


def emit(event_type: str, **payload: Any) -> None:
    """Append a typed event to the active journal; a no-op when journaling is off."""
    active = _ACTIVE.get()
    if active is None:
        return
    writer, session_id = active
    event_cls: Any = EVENT_TYPES[event_type]
    plan_id = _PLAN.get()
    if plan_id is not None and event_type in _PLAN_EVENTS:
        payload = {**payload, "plan_id": plan_id}
    event = event_cls(
        ts=datetime.now(timezone.utc), session_id=session_id, payload=payload
    )
    writer.write(event)
