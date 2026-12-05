"""Widget specs and routes for the field review and evidence viewer (#1499).

``adv_doc_review`` (table, AI-readable: no source rows) and
``adv_doc_evidence`` (pdf, ``disableRetrievalForCopilot``: raw documents and
source rows). Clicking a field in the review sets the ``pdf_anchor`` group
that the evidence viewer reads (Workspace overlay patch pdfAnchor.ts).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from .evidence_view import EvidenceMissing, evidence_pdf, review_rows
from .store import EvidenceStore

UPLOAD_PARAM = {
    "paramName": "upload_id",
    "label": "Upload",
    "type": "endpoint",
    "optionsEndpoint": "options/uploads",
    "value": "",
    "description": "Upload to review (empty: the newest one).",
}
ANCHOR_PARAM = {
    "paramName": "pdf_anchor",
    "label": "Evidence anchor",
    "type": "text",
    "value": "",
    "description": "Document hash, page and highlight box of the selected field "
    "(set by clicking a field in Field Review).",
    "show": False,
}


def _col(field: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": field, "headerName": header, **kw}


EVIDENCE_WIDGETS: dict[str, dict[str, Any]] = {
    "adv_doc_review": {
        "name": "Field Review",
        "description": "Accepted (or staged) value per field with its review "
        "state, confidence and evidence anchor. Click a field to open its "
        "source in the Evidence Viewer. CSV/XLSX confidence is 100% "
        "(deterministic extraction); PDFs are kept as originals without "
        "field anchors.",
        "type": "table",
        "endpoint": "w/field_review",
        "gridData": {"w": 22, "h": 16},
        "refetchInterval": 15000,
        "params": [UPLOAD_PARAM, ANCHOR_PARAM],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("doc", "Upload", width=170),
                    _col("line", "Source row", cellDataType="number", width=90),
                    _col(
                        "field",
                        "Field (click: open source)",
                        renderFn="cellOnClick",
                        renderFnParams={
                            "actionType": "groupBy",
                            "groupBy": {
                                "paramName": "pdf_anchor",
                                "valueField": "pdf_anchor",
                            },
                        },
                    ),
                    _col("accepted", "Value"),
                    _col("anchor", "Evidence anchor"),
                    _col(
                        "confidence",
                        "Confidence",
                        cellDataType="number",
                        formatterFn="percent",
                    ),
                    _col("state", "State", width=200),
                    _col("pdf_anchor", "PDF anchor", hide=True),
                ],
            }
        },
    },
    "adv_doc_evidence": {
        "name": "Evidence Viewer",
        "description": "The stored original (PDF) or the source rows of a "
        "CSV/XLSX upload, opened at the selected field's row. Never sent to "
        "the AI sidebar.",
        "type": "pdf",
        "endpoint": "w/evidence",
        "gridData": {"w": 18, "h": 16},
        "disableRetrievalForCopilot": True,
        "params": [ANCHOR_PARAM],
    },
}


def build_router(get_store: Callable[[], EvidenceStore]) -> APIRouter:
    """Routes for the two widgets (the app's token gate covers them)."""
    router = APIRouter()

    @router.get("/w/field_review")
    def field_review(upload_id: str = "") -> list[dict[str, Any]]:
        return review_rows(get_store(), upload_id)

    @router.get("/w/evidence")
    def evidence(doc: str = "", pdf_anchor: str = "") -> Response:
        try:
            body = evidence_pdf(get_store(), doc or pdf_anchor)
        except EvidenceMissing as exc:
            raise HTTPException(404, "document not found") from exc
        return Response(
            body,
            media_type="application/pdf",
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": 'inline; filename="evidence.pdf"',
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    return router
