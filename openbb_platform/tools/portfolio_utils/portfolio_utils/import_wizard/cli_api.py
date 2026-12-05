"""JSON routes for the ``openbb-import`` CLI and MCP clients (#1519).

Registered on the import-wizard app, so the token middleware gates them (403
without or with a wrong token, 503 when no token is configured).

* ``GET /api/uploads/{upload_id}/summary``: counts, hashes, masked account
  label and aggregated validation reasons for one upload. Unlike
  ``/w/preview`` it never carries source cells or staged values.
* ``GET /api/templates``: the owner-input document types a template upload
  accepts (``template:<kind>``).
* ``GET /api/templates/{kind}``: a blank copy (CSV header row, or a minimal
  YAML skeleton) generated from the importer's own schema.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse

from .importers import DOC_TYPES
from .masking import digit_count, mask_label
from .owner_config import CSV_KINDS, KIND_SCHEMAS, SCHEMA_VERSION, SECTIONS
from .service import Wizard
from .store import StoreError, check_upload_id

LOG = logging.getLogger(__name__)

OWNER = "owner"
MAX_REASONS = 50
MAX_REASON_LEN = 160
_NUMBER = re.compile(r"\d+")


def safe_text(text: Any) -> str:
    """Server-generated reason text with numbers collapsed and labels masked."""
    out = _NUMBER.sub("N", str(text or ""))[:MAX_REASON_LEN]
    return mask_label(out) if digit_count(out) else out


def template_filename(kind: str) -> str:
    """Blank-copy file name for an owner document type."""
    if kind == "config_yaml":
        return "household_config.yaml"
    return kind.removesuffix("_csv") + ".csv"


def blank_template(kind: str) -> str:
    """Header-only CSV, or a schema_version-only YAML skeleton."""
    if kind in CSV_KINDS:
        return ",".join(KIND_SCHEMAS[CSV_KINDS[kind]]["properties"]) + "\n"
    if kind == "config_yaml":
        lines = [f"schema_version: {SCHEMA_VERSION}"]
        lines += [f"{section}: []" for section in SECTIONS]
        return "\n".join(lines) + "\n"
    raise KeyError(kind)


def upload_summary(state: dict[str, Any]) -> dict[str, Any]:
    """Return counts, hashes and masked labels for one upload (no row contents)."""
    records = state.get("records") or []
    flag_counts: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    clean = 0
    for rec in records:
        flags = rec.get("flags") or []
        kinds = {str(k) for k, _ in flags}
        flag_counts.update(kinds)
        reasons.update(safe_text(t) for _, t in flags)
        if not kinds - {"note"}:
            clean += 1
    counts = {
        str(k): v
        for k, v in (state.get("counts") or {}).items()
        if isinstance(v, int) and not isinstance(v, bool)
    }
    return {
        "upload_id": state.get("upload_id", ""),
        "state": state.get("state", ""),
        "step": state.get("step", ""),
        "institution": state.get("institution", ""),
        "doc_type": state.get("doc_type", ""),
        "account": mask_label(state.get("account_label", "")) or "(not given)",
        "as_of": state.get("as_of", ""),
        "ext": state.get("ext", ""),
        "size": state.get("size", 0),
        "sha256": state.get("sha256", ""),
        "importer": state.get("importer", ""),
        "receipt_id": state.get("receipt_id", ""),
        "rows": len(records),
        "clean_rows": clean,
        "flag_counts": dict(sorted(flag_counts.items())),
        "reasons": dict(reasons.most_common(MAX_REASONS)),
        "counts": counts,
        "duplicate_of": list(state.get("duplicate_of") or []),
        "reason": safe_text(state.get("reason", "")),
        "messages": [safe_text(m) for m in state.get("messages") or []][:20],
        "ready_to_accept": state.get("state") == "blocked",
    }


def register(app: FastAPI, get_wizard: Callable[[], Wizard]) -> None:
    """Add the /api routes (token-gated by the app middleware)."""

    @app.get("/api/uploads/{upload_id}/summary")
    def summary(upload_id: str) -> dict[str, Any]:
        wiz = get_wizard()
        try:
            state = wiz.store.load_state(check_upload_id(upload_id))
        except StoreError as exc:
            raise HTTPException(404, {"message": "unknown upload"}) from exc
        body = upload_summary(state)
        LOG.info("cli summary %s: %d rows", body["upload_id"], body["rows"])
        return body

    @app.get("/api/templates")
    def templates() -> list[dict[str, str]]:
        return [
            {
                "kind": kind,
                "source": f"template:{kind}",
                "label": label,
                "filename": template_filename(kind),
            }
            for kind, label in DOC_TYPES[OWNER].items()
        ]

    @app.get("/api/templates/{kind}")
    def template(kind: str) -> PlainTextResponse:
        if kind not in DOC_TYPES[OWNER]:
            raise HTTPException(404, {"message": "unknown template"})
        try:
            body = blank_template(kind)
        except KeyError as exc:
            raise HTTPException(404, {"message": "no blank copy"}) from exc
        name = template_filename(kind)
        return PlainTextResponse(
            body,
            media_type="text/csv" if name.endswith(".csv") else "application/yaml",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )
