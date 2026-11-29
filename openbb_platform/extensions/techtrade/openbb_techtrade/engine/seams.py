"""Context-scoped injection of the engine's fetcher seams through the public routers (#73).

The engine entry points (:func:`~openbb_techtrade.engine.plan.build_plans`,
:func:`~openbb_techtrade.engine.scan.scan_segments`) accept injectable ``signal_fetcher`` /
``level_fetcher`` / ``candidate_fetcher`` / ``bars`` seams. The OBBject routers must NOT take these
as function parameters: OpenBB derives the REST query schema, OpenAPI document and MCP tool
signature from the command signature, so a callable parameter would leak into those surfaces.
Instead, callers (examples, drift-guard smoke tests) activate the seams for the current context::

    with inject_seams(signal_fetcher=fake_signals, level_fetcher=fake_levels):
        plans = obb.techtrade.plan(symbols=["MSFT"]).results

The routers read :func:`active_seams` and forward the values to the engine. Outside the context
manager nothing is injected and the engine defaults apply.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

SEAM_NAMES = ("candidate_fetcher", "signal_fetcher", "level_fetcher", "bars")

_ACTIVE: ContextVar[dict[str, Any]] = ContextVar(
    "techtrade_seams", default={}
)  # noqa: B039


@contextmanager
def inject_seams(
    **seams: Callable[..., Any] | dict[str, list] | None,
) -> Iterator[None]:
    """Activate engine seams (``SEAM_NAMES``) for the current context; ``None`` values are ignored."""
    unknown = set(seams) - set(SEAM_NAMES)
    if unknown:
        raise TypeError(
            f"unknown techtrade seam(s): {sorted(unknown)}; allowed: {SEAM_NAMES}"
        )
    token = _ACTIVE.set(
        {**_ACTIVE.get(), **{k: v for k, v in seams.items() if v is not None}}
    )
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def active_seams(*names: str) -> dict[str, Any]:
    """Return the currently injected seams restricted to ``names`` (all when empty)."""
    current = _ACTIVE.get()
    return {k: v for k, v in current.items() if not names or k in names}
