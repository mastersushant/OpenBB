"""Synthetic sample PDFs with known field coordinates (no real documents).

Each document is a few pages of plain Helvetica text built with a tiny
dependency-free PDF writer. Every extracted review field points at one text
line, and its highlight box is computed from the same layout constants that
place the text, so ``FIELD_BOXES`` always matches the rendered page.

Coordinates are PDF points on a US-Letter page (612 x 792), measured from the
TOP-LEFT corner (``x0``, ``top``, ``x1``, ``bottom``), which is what the
Workspace PDF viewer's highlight boxes use.
"""

from __future__ import annotations

from functools import cache
from typing import Any

PAGE_W, PAGE_H = 612, 792
MARGIN_X, FIRST_BASELINE, LINE_H, FONT_SIZE = 72, 96, 18, 11
# Helvetica average advance width as a fraction of the font size; good enough
# for a highlight box that frames a short line of text.
CHAR_W = 0.52

# doc_id -> (title, [page lines]); a line's number (L1...) is its index + 1.
DOCS: dict[str, tuple[str, list[list[str]]]] = {
    "DOC-0104": (
        "ESPP purchase confirmation (SYNTHETIC)",
        [
            [
                "EXAMPLE CORP EMPLOYEE STOCK PURCHASE PLAN",
                "Purchase confirmation - SYNTHETIC DEMO DOCUMENT",
                "Participant: Demo Family member (fictional)",
                "Plan account: DEMO-ESPP-01",
                "",
                "Offering period: 12/01/2022 - 05/31/2023",
                "Grant date: 12/01/2022",
                "",
                "Purchase summary",
                "--------------------------------------------",
                "",
                "Purchase date: 05/31/2023",
                "",
                "Shares purchased: 160.0000",
                "Purchase price: $52.36",
                "",
                "FMV at grant: $61.6? (smudged)",
                "FMV at purchase: $63.02",
            ],
            [
                "Plan terms (page 2 of 2)",
                "",
                "Plan discount: 15%",
                "Lookback: lower of grant or purchase FMV",
                "",
                "This is a synthetic document generated for a UX demo.",
            ],
        ],
    ),
    "DOC-0106": (
        "Form 1099-DIV CORRECTED (SYNTHETIC)",
        [
            [
                "FORM 1099-DIV (2025)  [X] CORRECTED - SYNTHETIC DEMO",
                "Payer: Example Brokerage (fictional)",
                "Recipient: Demo Family (fictional)",
                "Account: DEMO-TAX-01",
                "",
                "1a Total ordinary dividends: $2,410.77",
                "1b Qualified dividends: $1,874.05",
                "2a Total capital gain distr.: $312.40",
            ]
        ],
    ),
}

DEFAULT_DOC = "DOC-0104"

# Review rows: (doc, field, page, line number) -> highlight box.
FIELD_LINES: list[tuple[str, str, int, int]] = [
    ("DOC-0104", "Purchase date", 1, 12),
    ("DOC-0104", "Shares purchased", 1, 14),
    ("DOC-0104", "Purchase price", 1, 15),
    ("DOC-0104", "FMV at grant", 1, 17),
    ("DOC-0104", "Plan discount", 2, 3),
    ("DOC-0106", "Qualified dividends", 1, 7),
]


def line_box(doc_id: str, page: int, line: int) -> dict[str, float]:
    """Top-left-origin box around one text line of a synthetic document."""
    text = DOCS[doc_id][1][page - 1][line - 1]
    baseline = FIRST_BASELINE + (line - 1) * LINE_H
    return {
        "x0": MARGIN_X - 4,
        "top": baseline - FONT_SIZE - 3,
        "x1": round(MARGIN_X + len(text) * FONT_SIZE * CHAR_W + 4, 1),
        "bottom": baseline + 5,
    }


def field_boxes() -> list[dict[str, Any]]:
    """Every review field with its page and highlight box."""
    return [
        {"doc": d, "field": f, "page": p, "line": n, **line_box(d, p, n)}
        for d, f, p, n in FIELD_LINES
    ]


def anchor(doc_id: str, field: str) -> str:
    """``pdf_anchor`` value for a review field: ``DOC#page=N&box=x0,top,x1,bottom``.

    The patched Workspace PDF viewer (deploy/docker/workspace-patches) reads
    the fragment to open the page and draw the highlight; the backend reads
    the part before ``#`` to pick the document.
    """
    for box in field_boxes():
        if box["doc"] == doc_id and box["field"] == field:
            coords = ",".join(f"{box[k]:g}" for k in ("x0", "top", "x1", "bottom"))
            return f"{doc_id}#page={box['page']}&box={coords}"
    return f"{doc_id}#page=1"


def parse_anchor(value: str) -> dict[str, Any]:
    """Parse a ``pdf_anchor``; unknown or empty values fall back to DOC-0104 p.1."""
    doc, _, frag = (value or "").partition("#")
    doc = doc if doc in DOCS else DEFAULT_DOC
    parts = dict(p.split("=", 1) for p in frag.split("&") if "=" in p)
    try:
        page = max(1, int(parts.get("page", "1")))
    except ValueError:
        page = 1
    return {"doc": doc, "page": min(page, len(DOCS[doc][1])), "box": parts.get("box")}


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _page_stream(lines: list[str], footer: str) -> bytes:
    ops = ["BT", f"/F1 {FONT_SIZE} Tf"]
    for n, text in enumerate(lines, start=1):
        if text:
            y = PAGE_H - (FIRST_BASELINE + (n - 1) * LINE_H)
            ops.append(f"1 0 0 1 {MARGIN_X} {y} Tm ({_escape(text)}) Tj")
    ops.append(f"/F1 8 Tf 1 0 0 1 {MARGIN_X} 40 Tm ({_escape(footer)}) Tj")
    ops.append("ET")
    return "\n".join(ops).encode("latin-1")


@cache
def build_pdf(doc_id: str) -> bytes:
    """Build the synthetic PDF for ``doc_id`` (KeyError when unknown)."""
    title, pages = DOCS[doc_id]
    n_pages = len(pages)
    # Object numbers: 1 catalog, 2 pages, 3 font, then (page, content) pairs.
    objs: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # pages, filled below
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids = []
    for i, lines in enumerate(pages):
        page_no, content_no = 4 + 2 * i, 5 + 2 * i
        kids.append(f"{page_no} 0 R")
        footer = f"{doc_id} - {title} - page {i + 1} of {n_pages}"
        stream = _page_stream(lines, footer)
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
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R "
        f"/Info << /Title ({_escape(title)}) >> >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)
