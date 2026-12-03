"""widgets.json assembly: imports every widget module and exposes the registry."""

from __future__ import annotations

from typing import Any

from . import w_advanced, w_advisor  # noqa: F401  # pylint: disable=unused-import
from .registry import REGISTRY

__all__ = ["REGISTRY", "widgets_manifest"]


def widgets_manifest() -> dict[str, Any]:
    """Return widgets.json (an object keyed by widget id)."""
    return {wid: spec.manifest() for wid, spec in REGISTRY.items()}
