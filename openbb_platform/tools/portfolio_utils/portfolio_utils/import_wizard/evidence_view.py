"""Field review and evidence viewer for imported documents (#1499, AC-08).

Two views over the import-wizard evidence store (no new storage):

* :func:`review_rows`: one row per staged/accepted field with its value, review
  state, confidence and a ``pdf_anchor``. Rows carry NO source row, so the AI
  sidebar can read this widget (field name, value, state, anchor).
* :func:`evidence_pdf`: the evidence behind an anchor. A stored PDF original is
  streamed unchanged. For CSV/XLSX (v1 extracts tabular files only) the
  "evidence" is the source row, rendered as a small PDF "source row view" whose
  highlight box is derived from the same layout constants as the anchor, so
  the click-a-field-to-page behaviour of the Workspace overlay works for both.
  That widget is ``disableRetrievalForCopilot`` (raw rows / documents).

Security: documents are addressed only by content hash (64 hex). A request
never carries a path; the lookup scans the store's own receipts/states and
rebuilds the path with :meth:`EvidenceStore.original_path`. Logs carry counts,
ids and hashes only.
"""

from __future__ import annotations

import logging
import math
import re
from decimal import Decimal
from typing import Any

from .masking import is_masked_ok
from .store import SHA_RE, EvidenceStore, StoreError, check_upload_id

LOG = logging.getLogger("portfolio_utils.import_wizard")

# Page geometry (US Letter, PDF points, top-left origin for boxes).
PAGE_W, PAGE_H = 612, 792
MARGIN_X, FIRST_BASELINE, LINE_H, FONT_SIZE = 40, 96, 18, 9
CHAR_W = 0.52  # Helvetica average advance as a fraction of the font size
LINES_PER_PAGE = 36
MAX_PAGES = 30
LINE_CHARS = 100
MAX_REVIEW_ROWS = 500

# Percentage points (Workspace's "percent" formatter appends % without
# multiplying): deterministic extraction is 100% (1.0).
CONFIDENCE_DETERMINISTIC = 100.0
VIEWABLE_STATES = ("blocked", "completed")

REVIEW_STATE = {
    "blocked": "Staged: awaiting review",
    "completed": "Accepted",
    "rejected": "Rejected",
}

_HIDDEN_FIELDS = frozenset({"source_line", "import_receipt_id"})
_DIGIT = re.compile(r"\d")  # same digit class as .masking

# Only these may show more than 4 digits, and only in their strict form:
# numbers whose integer part has at most 8 digits, and ISO dates/times.
MAX_NUMBER_INT_DIGITS = 8
_NUMERIC_FIELDS = frozenset(
    {
        "amount",
        "running_balance",
        "quantity",
        "current_value",
        "cost_basis_total",
        "avg_cost_basis",
        "total_gain_loss",
        "pct_gain_loss",
    }
)
_DATE_VALUE = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$")
# Decimal text with a fractional part (the BofA importer stores amounts as
# ``str(Decimal)``), held to the same integer-digit cap as real numbers. Text
# without a decimal point is indistinguishable from an account number, so it
# gets no exemption.
_DECIMAL_TEXT = re.compile(r"^-?\d+\.\d+$")


def mask_text(text: Any) -> str:
    """Mask a string that leaves this module (account-number safe).

    AC-02 :mod:`.masking` semantics with NO exemptions: digits are counted over
    the WHOLE string with separators removed, and a string with more than 4 is
    replaced by ``****NNNN`` (last four). Dates and amounts are exempted only
    by :func:`_shown`, per field, from typed values.
    """
    value = "" if text is None else str(text)
    if is_masked_ok(value):
        return value
    return f"****{''.join(_DIGIT.findall(value))[-4:]}"


def mask_cell(text: Any) -> str:
    """Mask one source cell or label (same rule as :func:`mask_text`)."""
    return mask_text(text)


def _is_date_field(field: str) -> bool:
    return field.endswith("_date") or field == "acquired"


def _number(value: Any) -> int | float | Decimal | None:
    """Return a real number (never ``bool``) or parsed decimal text, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return value
    if isinstance(value, str) and _DECIMAL_TEXT.match(value.strip()):
        return Decimal(value.strip())
    return None


def _small_number_text(number: int | float | Decimal) -> str | None:
    """Display text when the integer part has <= 8 digits, else None."""
    if isinstance(number, float) and not math.isfinite(number):
        return None
    if isinstance(number, Decimal) and not number.is_finite():
        return None
    if len(str(abs(int(number)))) > MAX_NUMBER_INT_DIGITS:
        return None
    if isinstance(number, float):
        return f"{number:.4f}".rstrip("0").rstrip(".")
    return str(number)


def _shown(field: str, value: Any) -> str:
    if value is None or value == "":
        return ""
    if field in _NUMERIC_FIELDS:
        number = _number(value)
        if number is not None:
            text = _small_number_text(number)
            if text is not None:
                return text
    if _is_date_field(field) and isinstance(value, str) and _DATE_VALUE.match(value):
        return value
    return mask_text(value)


# -- anchors ----------------------------------------------------------------
def line_box(line_on_page: int, text: str) -> dict[str, float]:
    """Top-left-origin box around one rendered line."""
    baseline = FIRST_BASELINE + (line_on_page - 1) * LINE_H
    return {
        "x0": MARGIN_X - 4,
        "top": baseline - FONT_SIZE - 3,
        "x1": round(min(MARGIN_X + len(text) * FONT_SIZE * CHAR_W + 4, PAGE_W - 8), 1),
        "bottom": baseline + 5,
    }


def build_anchor(sha256: str, page: int, box: dict[str, float] | None = None) -> str:
    """``<sha256>#page=N[&box=x0,top,x1,bottom]`` (overlay pdfAnchor format)."""
    out = f"{sha256}#page={page}"
    if box:
        coords = ",".join(f"{box[k]:g}" for k in ("x0", "top", "x1", "bottom"))
        out += f"&box={coords}"
    return out


def doc_of(value: str) -> str:
    """Content hash named by a ``doc`` or ``pdf_anchor`` value, else ``""``."""
    head = (value or "").partition("#")[0].strip().lower()
    return head if SHA_RE.match(head) else ""


# -- source row view layout -------------------------------------------------
def _row_text(record: dict[str, Any]) -> str:
    cells = " | ".join(mask_cell(c) for c in record.get("source", []))
    text = f"L{record.get('line', '?')}: {cells}"
    return text[:LINE_CHARS]


def _location(index: int) -> tuple[int, int]:
    """(page, line on page) of the ``index``-th record, both 1-based."""
    return index // LINES_PER_PAGE + 1, index % LINES_PER_PAGE + 1


def _records(state: dict[str, Any]) -> list[dict[str, Any]]:
    return list(state.get("records") or [])[: LINES_PER_PAGE * MAX_PAGES]


# -- store lookups (content-addressed only) -----------------------------------
def _state_for(store: EvidenceStore, sha256: str) -> dict[str, Any] | None:
    """Newest viewable upload state for this content hash."""
    for state in store.list_states():
        if state.get("sha256") == sha256 and state.get("state") in VIEWABLE_STATES:
            return state
    return None


def _receipt_for(store: EvidenceStore, sha256: str) -> dict[str, Any] | None:
    for receipt in store.list_receipts():
        if receipt.get("file_sha256") == sha256:
            return receipt
    return None


def select_state(store: EvidenceStore, upload_id: str) -> dict[str, Any] | None:
    """Upload to review: the named one, else the newest viewable one."""
    if (upload_id or "").strip():
        try:
            state = store.load_state(check_upload_id(upload_id.strip()))
        except StoreError:
            return None
        return state if state.get("state") in VIEWABLE_STATES else None
    for state in store.list_states():
        if state.get("state") in VIEWABLE_STATES:
            return state
    return None


# -- field review -----------------------------------------------------------
def review_rows(store: EvidenceStore, upload_id: str) -> list[dict[str, Any]]:
    """Field-review table rows (no source rows; AI-readable)."""
    state = select_state(store, upload_id)
    if state is None:
        return []
    sha = state.get("sha256", "")
    review_state = REVIEW_STATE.get(state.get("state", ""), state.get("state", ""))
    records = _records(state)
    doc = state["upload_id"]
    if not records:
        # PDF (or archive) original: kept as evidence, no extracted fields yet.
        return [
            {
                "doc": doc,
                "line": None,
                "field": "(original kept; fields are not extracted from "
                f"{state.get('ext', 'this file')} files yet)",
                "accepted": "",
                "state": (
                    "Original only"
                    if state.get("state") == "completed"
                    else review_state
                ),
                "confidence": None,
                "anchor": "original, no field anchor",
                "pdf_anchor": build_anchor(sha, 1) if sha else "",
            }
        ]
    rows: list[dict[str, Any]] = []
    for index, rec in enumerate(records):
        page, on_page = _location(index)
        anchor = build_anchor(sha, page, line_box(on_page, _row_text(rec)))
        flags = rec.get("flags") or []
        for field, value in rec["values"].items():
            if field in _HIDDEN_FIELDS:
                continue
            shown = _shown(field, value)
            if shown == "":
                continue
            rows.append(
                {
                    "doc": doc,
                    "line": rec.get("line"),
                    "field": field,
                    "accepted": shown,
                    "state": review_state
                    + (f" ({len(flags)} flag(s))" if flags else ""),
                    "confidence": CONFIDENCE_DETERMINISTIC,
                    "anchor": f"source row {rec.get('line')}",
                    "pdf_anchor": anchor,
                }
            )
            if len(rows) >= MAX_REVIEW_ROWS:
                LOG.info("field review %s truncated at %d rows", doc, len(rows))
                return rows
    LOG.info("field review %s: %d rows", doc, len(rows))
    return rows


# -- evidence ---------------------------------------------------------------
class EvidenceMissing(LookupError):
    """No viewable evidence for the requested content hash."""


def _escape(text: str) -> str:
    safe = text.encode("latin-1", "replace").decode("latin-1")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf(pages: list[list[str]], footer: str) -> bytes:
    """Tiny dependency-free PDF writer (Helvetica text pages)."""
    n_pages = len(pages)
    objs: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids = []
    for i, lines in enumerate(pages):
        page_no, content_no = 4 + 2 * i, 5 + 2 * i
        kids.append(f"{page_no} 0 R")
        ops = ["BT", f"/F1 {FONT_SIZE} Tf"]
        for n, text in enumerate(lines, start=1):
            if text:
                y = PAGE_H - (FIRST_BASELINE + (n - 1) * LINE_H)
                ops.append(f"1 0 0 1 {MARGIN_X} {y} Tm ({_escape(text)}) Tj")
        ops.append(
            f"/F1 8 Tf 1 0 0 1 {MARGIN_X} 40 Tm "
            f"({_escape(f'{footer} - page {i + 1} of {n_pages}')}) Tj"
        )
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_no} 0 R >>".encode()
        )
        objs.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
        )
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {n_pages} >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def notice_pdf(message: str) -> bytes:
    """One-page notice (nothing selected / not viewable yet)."""
    return _pdf([[message]], "evidence viewer")


def source_row_pdf(state: dict[str, Any]) -> bytes:
    """Source rows of a tabular upload, one line per staged record."""
    records = _records(state)
    pages: list[list[str]] = []
    for start in range(0, len(records), LINES_PER_PAGE):
        pages.append([_row_text(r) for r in records[start : start + LINES_PER_PAGE]])
    status = REVIEW_STATE.get(state.get("state", ""), "")
    return _pdf(pages or [["(no staged rows)"]], f"Source rows - {status}")


def evidence_pdf(store: EvidenceStore, doc_or_anchor: str) -> bytes:
    """PDF bytes for a content hash (or an anchor starting with one).

    * accepted ``.pdf`` original: the stored bytes, unchanged;
    * tabular upload (staged or accepted): the source row view;
    * anything else (no hash, unknown hash, archive original): a notice page,
      or :class:`EvidenceMissing` for a well-formed hash the store does not
      know. Never touches a path taken from the request.
    """
    sha = doc_of(doc_or_anchor)
    if not sha:
        return notice_pdf("Select a field in Field Review to see its source.")
    receipt = _receipt_for(store, sha)
    if receipt and receipt.get("file_ext") == ".pdf":
        try:
            path = store.original_path(sha, ".pdf")
            data = path.read_bytes()
        except (StoreError, OSError) as exc:
            raise EvidenceMissing("original not available") from exc
        LOG.info("evidence served sha256=%s bytes=%d", sha, len(data))
        return data
    state = _state_for(store, sha)
    if state is not None and state.get("records"):
        return source_row_pdf(state)
    if receipt is not None or state is not None:
        return notice_pdf("Original kept in the evidence store; not viewable here.")
    raise EvidenceMissing("unknown document")
