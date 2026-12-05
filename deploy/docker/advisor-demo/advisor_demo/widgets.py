"""widgets.json assembly: imports every widget module and exposes the registry."""

from __future__ import annotations

from typing import Any

# Importing the widget modules registers their widgets.
# pylint: disable=unused-import
from . import w_advanced, w_advisor, w_pm, w_trading  # noqa: F401
from .registry import REGISTRY

__all__ = ["REGISTRY", "widgets_manifest"]


def widgets_manifest() -> dict[str, Any]:
    """Return widgets.json (an object keyed by widget id)."""
    return {wid: spec.manifest() for wid, spec in REGISTRY.items()}
