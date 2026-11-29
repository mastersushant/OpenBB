"""Model-safe validation-error summaries (#138).

Pydantic errors echo model-authored input (extra keys in ``loc``, offending
values in ``input``/``msg``). Anything fed back to the model or written to
logs goes through :func:`safe_error_summary`, which reports only field paths
drawn from the schema's own known field names plus the error type.
"""

from __future__ import annotations

import typing
from typing import Any

from pydantic import BaseModel, ValidationError

UNEXPECTED = "unexpected field"


def _collect(tp: Any, names: set[str], seen: set[type]) -> None:
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        if tp in seen:
            return
        seen.add(tp)
        model = typing.cast("type[BaseModel]", tp)
        for fname, info in model.model_fields.items():
            names.add(fname)
            if info.alias:
                names.add(info.alias)
            _collect(info.annotation, names, seen)
        return
    for arg in typing.get_args(tp):
        _collect(arg, names, seen)


def known_field_names(*models: Any) -> frozenset[str]:
    """Every field name reachable from the given schema types."""
    names: set[str] = set()
    seen: set[type] = set()
    for model in models:
        _collect(model, names, seen)
    return frozenset(names)


def safe_error_summary(exc: Exception, *models: Any, limit: int = 500) -> str:
    """Field paths from the schema + error types only; never input or text."""
    if not isinstance(exc, ValidationError):
        return type(exc).__name__
    known = known_field_names(*models)
    parts = []
    for err in exc.errors():
        if err["type"] == "extra_forbidden":
            parts.append(f"{UNEXPECTED}: {err['type']}")
            continue
        loc = ".".join(
            str(x) if isinstance(x, int) or x in known else UNEXPECTED
            for x in err["loc"]
        )
        parts.append(f"{loc}: {err['type']}")
    return "; ".join(parts)[:limit]
