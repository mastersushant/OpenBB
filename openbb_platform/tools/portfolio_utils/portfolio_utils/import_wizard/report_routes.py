"""Token-gated, read-only routes and widgets for advisor reports (#1516, part a).

Registered on the import-wizard app, whose token middleware covers every path
except /health, /widgets.json and /apps.json: these answer 403 without or with
a wrong token and 503 when no token is configured. Nothing here writes,
previews an export or exports (part b, gated by the owner).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from fastapi import FastAPI, HTTPException

from . import reports
from .service import Wizard

HOUSEHOLD_PARAM = {
    "paramName": "household_id",
    "label": "Household",
    "type": "text",
    "value": "",
    "optional": True,
    "show": False,
    "description": "Household of the owner configuration (empty: the only one).",
}
REPORT_PARAM = {
    "paramName": "report_id",
    "label": "Report",
    "type": "endpoint",
    "optionsEndpoint": "options/reports",
    "value": "",
    "description": "A generated report's frozen inputs (empty: live inputs now).",
}
VIEW_PARAM = {
    "paramName": "view",
    "label": "View",
    "type": "endpoint",
    "optionsEndpoint": "options/report_views",
    "value": "networth",
    "description": "Advisor view whose live inputs to list (ignored for a report).",
}
OWNER_PARAM = {
    "paramName": "owner",
    "label": "Owner",
    "type": "endpoint",
    "optionsEndpoint": "options/owners",
    "value": "",
    "optional": True,
    "description": "Owner (empty: all). Documents with no owner always count.",
}
AS_OF_PARAM = {
    "paramName": "snapshot_date",
    "label": "As of",
    "type": "date",
    "value": None,
    "optional": True,
    "description": "As-of date for live inputs (empty: today).",
}


def _col(field: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": field, "headerName": header, **kw}


def _table(cols: list[dict[str, Any]]) -> dict[str, Any]:
    return {"table": {"showAll": True, "columnsDefs": cols}}


REPORT_WIDGETS: dict[str, dict[str, Any]] = {
    "adv_rep_list": {
        "name": "Reports",
        "description": "Generated reports: type, view, as-of date, input and "
        "unresolved-input counts, and state. Metadata only, never values.",
        "type": "table",
        "endpoint": "advisor/reports/list",
        "gridData": {"w": 24, "h": 9},
        "refetchInterval": 60000,
        "category": "Advisor",
        "subCategory": "Reports",
        "params": [HOUSEHOLD_PARAM],
        "data": _table(
            [
                _col("report_id", "Report ID", pinned="left", width=240),
                _col("title", "Title", width=260),
                _col("as_of", "As of"),
                _col("inputs", "Inputs", cellDataType="number"),
                _col("unresolved", "Unresolved", cellDataType="number"),
                _col("state", "State"),
                _col("created", "Created (UTC)"),
            ]
        ),
    },
    "adv_rep_manifest": {
        "name": "Input Manifest",
        "description": "Exactly which owner inputs and documents feed a view or "
        "a generated report: ids, hashes, as-of dates and masked labels. Status "
        "is included, missing, unknown or unavailable.",
        "type": "table",
        "endpoint": "advisor/reports/manifest",
        "gridData": {"w": 16, "h": 9},
        "refetchInterval": 60000,
        "category": "Advisor",
        "subCategory": "Reports",
        "params": [REPORT_PARAM, VIEW_PARAM, OWNER_PARAM, AS_OF_PARAM, HOUSEHOLD_PARAM],
        "data": _table(
            [
                _col("input_kind", "Input"),
                _col("label", "Label", width=260),
                _col("input_id", "Id", width=200),
                _col("as_of", "As of"),
                _col("sha256", "SHA-256", width=200),
                _col("status", "Status"),
            ]
        ),
    },
}


def _as_of(value: str) -> str:
    raw = (value or "").strip()[:10]
    if not raw:
        return ""
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise HTTPException(422, {"message": "as-of date is not a date"}) from exc


def register(app: FastAPI, get_wizard: Callable[[], Wizard]) -> None:
    """Add the report list, the manifest and their option endpoints."""

    @app.get("/advisor/reports/list")
    def report_list(household_id: str = "") -> list[dict[str, Any]]:
        return reports.report_rows(get_wizard().target, household_id.strip())

    @app.get("/advisor/reports/manifest")
    def report_manifest(  # pylint: disable=too-many-arguments
        report_id: str = "",
        view: str = "networth",
        owner: str = "",
        snapshot_date: str = "",
        household_id: str = "",
    ) -> list[dict[str, Any]]:
        wiz = get_wizard()
        if report_id.strip():
            try:
                rows = reports.frozen_manifest(wiz.target, report_id.strip())
            except Exception as exc:  # pylint: disable=broad-except
                reports.LOG.info(
                    "reports: run store unreadable (%s)", type(exc).__name__
                )
                return [reports.row_unavailable("report", "Report store unavailable")]
            if rows is None:
                raise HTTPException(404, {"message": "unknown report"})
            return rows
        try:
            return reports.live_manifest(
                wiz.store,
                wiz.target,
                view.strip() or "networth",
                household=household_id.strip(),
                owner=owner,
                as_of=_as_of(snapshot_date),
            )
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    @app.get("/options/reports")
    def report_options() -> list[dict[str, str]]:
        live = [{"label": "Live inputs (now)", "value": ""}]
        rows = reports.report_rows(get_wizard().target)
        return live + [
            {"label": r["title"], "value": r["report_id"]}
            for r in rows
            if r["report_id"]
        ]

    @app.get("/options/report_views")
    def view_options() -> list[dict[str, str]]:
        return [{"label": v.label, "value": k} for k, v in reports.VIEWS.items()]
