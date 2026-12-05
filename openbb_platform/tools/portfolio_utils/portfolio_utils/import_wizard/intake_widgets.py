"""Widget specs for the document intake register (#1498, AC-07).

Served by the import-wizard backend next to the wizard's own widgets (see
``intake_routes``). Ids keep the advisor layout ids they replace.
"""

from __future__ import annotations

from typing import Any

OWNER_PARAM = {
    "paramName": "owner",
    "label": "Owner",
    "type": "endpoint",
    "optionsEndpoint": "options/owners",
    "value": "",
    "description": "Owner to show (empty: all). Documents with no owner always show.",
}
AS_OF_PARAM = {
    "paramName": "snapshot_date",
    "label": "As of",
    "type": "date",
    "value": "",
    "description": "Checklist date (empty: today).",
}


def _col(field: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": field, "headerName": header, **kw}


def _table(cols: list[dict[str, Any]]) -> dict[str, Any]:
    return {"table": {"showAll": True, "columnsDefs": cols}}


INTAKE_WIDGETS: dict[str, dict[str, Any]] = {
    "adv_doc_kpis": {
        "name": "Intake Status",
        "description": "Document intake counts per state: inbox, needs review, "
        "possible duplicates, quarantined, corrections, accepted this year.",
        "type": "metric",
        "endpoint": "w/kpis",
        "gridData": {"w": 28, "h": 9},
        "refetchInterval": 15000,
        "params": [OWNER_PARAM],
    },
    "adv_doc_queue": {
        "name": "Intake Queue",
        "description": "Every upload with institution, type, account, period and "
        "status. Originals are immutable; duplicates are flagged, never deleted.",
        "type": "table",
        "endpoint": "w/queue",
        "gridData": {"w": 40, "h": 9},
        "refetchInterval": 15000,
        "params": [OWNER_PARAM],
        "data": _table(
            [
                _col("upload_id", "Upload", pinned="left"),
                _col("institution", "Institution"),
                _col("doc_type", "Type"),
                _col("account", "Account"),
                _col("period", "Period"),
                _col("status", "Status"),
                _col("received", "Received (UTC)"),
                _col("note", "Note", width=280),
            ]
        ),
    },
    "adv_doc_lineage": {
        "name": "Correction Lineage",
        "description": "Accepted corrections: the receipt that supersedes, old vs "
        "new fact counts and the role that accepted it.",
        "type": "table",
        "endpoint": "w/lineage",
        "gridData": {"w": 20, "h": 6},
        "refetchInterval": 15000,
        "params": [OWNER_PARAM],
        "data": _table(
            [
                _col("document", "Document", width=220),
                _col("period", "Period"),
                _col("version", "Version"),
                _col("superseded_receipt", "Superseded receipt"),
                _col("superseding_receipt", "Superseding receipt"),
                _col("old_facts", "Old facts", cellDataType="number"),
                _col("new_facts", "New facts", cellDataType="number"),
                _col("accepted_by", "Accepted by (role)"),
                _col("accepted_at", "Accepted (UTC)"),
            ]
        ),
    },
    "adv_doc_missing": {
        "name": "Missing-Document Checklist",
        "description": "Expected documents (from the owner's register) with no "
        "accepted document for the period, and what each one blocks.",
        "type": "table",
        "endpoint": "w/missing",
        "gridData": {"w": 20, "h": 8},
        "refetchInterval": 60000,
        "params": [OWNER_PARAM, AS_OF_PARAM],
        "data": _table(
            [
                _col("document", "Document", width=240),
                _col("account", "Account"),
                _col("period", "Period"),
                _col("due", "Due"),
                _col("days_overdue", "Days overdue", cellDataType="number"),
                _col("blocks", "Blocks", width=240),
                _col("priority", "Priority"),
                _col("status", "Status"),
            ]
        ),
    },
}
