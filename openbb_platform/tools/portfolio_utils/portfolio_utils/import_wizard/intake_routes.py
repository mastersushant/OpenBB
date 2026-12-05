"""Token-gated routes for the document intake register (#1498, AC-07).

Registered on the import-wizard app (the token middleware covers every path
except /health, /widgets.json and /apps.json, so these answer 403 without or
with a wrong token and 503 when no token is configured).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException

from .intake import (
    RegisterError,
    kpi_cards,
    lineage_rows,
    load_register,
    missing_rows,
    queue_rows,
    register_path,
    unavailable_row,
)
from .service import Wizard


def _as_of(value: str) -> date | None:
    try:
        return date.fromisoformat((value or "").strip()[:10]) if value else None
    except ValueError:
        return None


def register(app: FastAPI, get_wizard: Callable[[], Wizard]) -> None:
    """Add /options/owners and /w/{kpis,queue,lineage,missing}."""

    @app.get("/options/owners")
    def owner_options() -> list[dict[str, str]]:
        store = get_wizard().store
        owners = {s.get("owner", "") for s in store.list_states()}
        owners |= {r.get("owner", "") for r in store.list_receipts()}
        return [{"label": "All owners", "value": ""}] + [
            {"label": o, "value": o} for o in sorted(owners - {""})
        ]

    @app.get("/w/kpis")
    def kpis_widget(owner: str = "") -> list[dict[str, Any]]:
        return kpi_cards(get_wizard().store, owner)

    @app.get("/w/queue")
    def queue_widget(owner: str = "") -> list[dict[str, Any]]:
        return queue_rows(get_wizard().store, owner)

    @app.get("/w/lineage")
    def lineage_widget(owner: str = "") -> list[dict[str, Any]]:
        return lineage_rows(get_wizard().store, owner)

    @app.get("/w/missing")
    def missing_widget(
        owner: str = "", snapshot_date: str = ""
    ) -> list[dict[str, Any]]:
        wiz = get_wizard()
        path = register_path(Path(wiz.store.root), dict(os.environ))
        try:
            items = load_register(path)
        except RegisterError as exc:
            return [unavailable_row(str(exc))]
        if items is None:
            return missing_rows(wiz.store, None)
        if snapshot_date and _as_of(snapshot_date) is None:
            raise HTTPException(422, {"message": "as-of date is not a date"})
        return missing_rows(wiz.store, items, owner, _as_of(snapshot_date))
