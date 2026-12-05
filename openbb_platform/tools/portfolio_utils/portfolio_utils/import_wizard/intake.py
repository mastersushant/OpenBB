"""Document intake register over the evidence store (#1498, AC-07).

Read-only views derived from what the wizard already keeps in the evidence
store (``staging/`` states, ``receipts/``, ``quarantine/``): the queue, its
KPIs, correction lineage and the missing-document checklist. No DDL, no
writes, and never file contents: ids, states, masked account labels, counts
and short hashes only.

Document status (disjoint, so the KPIs add up):

* ``queued``        in the inbox or being validated
* ``needs review``  staged, waiting for the owner's decision
* ``duplicate``     exact duplicate of an earlier upload (never deleted)
* ``quarantined``   failed validation or rejected at review
* ``correction``    accepted and supersedes an earlier accepted version of
  the same document (same institution, type, non-empty account last 4 and
  the same full period, start and end)
* ``accepted``      accepted, not (or no longer reported as) a correction

Missing checklist: driven by the owner's expected-document register
(``expected_documents.csv``, template in
``deploy/docker/advisor-templates/``). A standalone file rather than a new
``kind`` in the versioned owner-config store (#1493): that store is a
database table family created by migration and not on this branch's base.
Unknown is never shown as zero: with no register the checklist answers
``unavailable``.
"""

from __future__ import annotations

import csv
import logging
import re
from calendar import monthrange
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .importers import DOC_TYPES, INSTITUTION_LABELS
from .masking import is_masked_ok, mask_label
from .store import EvidenceStore

LOG = logging.getLogger("portfolio_utils.import_wizard")

EXPECTED_DOCS_ENV = "IMPORT_WIZARD_EXPECTED_DOCS_FILE"
EXPECTED_DOCS_NAME = "expected_documents.csv"
CADENCES = ("monthly", "quarterly", "annual")
PRIORITIES = ("high", "medium", "low")
_LOOKBACK = {"monthly": 3, "quarterly": 2, "annual": 1}
REGISTER_COLUMNS = (
    "institution",
    "doc_type",
    "account_last4",
    "cadence",
    "owner",
    "start",
    "blocks",
    "priority",
)
_LAST4 = re.compile(r"^\d{4}$")
MAX_REGISTER_BYTES = 256 * 1024
MAX_CELL_CHARS = 200
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
# Same character set as the wizard's owner field (service._TEXT_FIELD).
_OWNER = re.compile(r"^[\w .,'&/()#*-]{0,64}$")
_BLOCKS = re.compile(r"^[\w .,'&/()#:;-]{0,160}$")


def _last4(label: str) -> str:
    digits = re.sub(r"\D", "", label or "")
    return digits[-4:] if len(digits) >= 4 else ""


def doc_name(institution: str, doc_type: str) -> str:
    """Human name of a document type, e.g. ``Bank of America · Checking``."""
    label = DOC_TYPES.get(institution, {}).get(doc_type, doc_type)
    return f"{INSTITUTION_LABELS.get(institution, institution)} · " + label.split(" (")[
        0
    ].replace(" transactions", "")


def _owner_ok(owner: str, wanted: str) -> bool:
    """Owner filter: blank on either side never hides a document."""
    return not wanted or not owner or owner == wanted


def _month(day: str) -> str:
    return (day or "")[:7]


def _doc_key(rec: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        rec["institution"],
        rec["doc_type"],
        rec["last4"],
        rec["period_start"],
        rec["period_end"],
    )


def _period_label(start: str, end: str) -> str:
    """``YYYY-MM`` for a one-month period, else ``start – end``."""
    if _month(start) == _month(end):
        return _month(end)
    return f"{start} – {end}"


def _receipt_docs(store: EvidenceStore) -> list[dict[str, Any]]:
    """Return accepted documents (one per receipt), oldest first."""
    by_receipt: dict[str, dict[str, Any]] = {}
    for state in store.list_states():
        rid = state.get("receipt_id")
        if state.get("state") == "completed" and rid:
            by_receipt.setdefault(rid, state)
    docs = []
    for rec in store.list_receipts():
        state = by_receipt.get(rec.get("receipt_id", ""), {})
        period = rec.get("period") or {}
        label = state.get("account_label", "")
        docs.append(
            {
                "receipt_id": rec.get("receipt_id", ""),
                "upload_id": rec.get("upload_id", ""),
                "institution": rec.get("institution", ""),
                "doc_type": rec.get("doc_type", ""),
                "owner": rec.get("owner", ""),
                "account": mask_label(label),
                "last4": _last4(label),
                "period_start": str(period.get("start", ""))[:10],
                "period_end": str(period.get("end", ""))[:10],
                "accepted_at": rec.get("accepted_at", ""),
                "sha256": rec.get("file_sha256", ""),
                "facts": (rec.get("row_counts") or {}).get("staged"),
                "actor": rec.get("actor", ""),
            }
        )
    return sorted(docs, key=lambda d: (d["accepted_at"], _written(store, d)))


def accepted_documents(store: EvidenceStore) -> list[dict[str, Any]]:
    """Return accepted documents (one per receipt, masked account), oldest first."""
    return _receipt_docs(store)


def _written(store: EvidenceStore, doc: dict[str, Any]) -> int:
    """Receipt file write time (ns): orders receipts accepted in one second."""
    try:
        return store.receipt_path(doc["receipt_id"]).stat().st_mtime_ns
    except (OSError, ValueError):
        return 0


def chains(docs: list[dict[str, Any]]) -> dict[tuple, list[dict[str, Any]]]:
    """Correction chains: accepted versions per document key (>= 2 files).

    Positive evidence only: a document chains when its account last 4 is
    known and its full period (start and end) matches; an unknown account or
    a different period is never treated as a correction.
    """
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for doc in docs:
        if not (doc["last4"] and doc["period_start"] and doc["period_end"]):
            continue
        group = groups.setdefault(_doc_key(doc), [])
        if all(d["sha256"] != doc["sha256"] for d in group):
            group.append(doc)
    return {k: v for k, v in groups.items() if len(v) > 1}


def _status(state: dict[str, Any], corrections: set[str]) -> str:
    st = state.get("state", "")
    if st == "completed":
        if state.get("receipt_id") in corrections and not state.get("exact_duplicate"):
            return "correction"
        return "duplicate" if state.get("exact_duplicate") else "accepted"
    if st in ("failed", "rejected") or state.get("quarantined"):
        return "quarantined"
    if state.get("exact_duplicate"):
        return "duplicate"
    return "needs review" if st == "blocked" else "queued"


def queue_rows(store: EvidenceStore, owner: str = "") -> list[dict[str, Any]]:
    """One row per upload, newest first (no file contents, masked accounts)."""
    docs = _receipt_docs(store)
    corrections = {d["receipt_id"] for ch in chains(docs).values() for d in ch[1:]}
    periods = {d["receipt_id"]: d for d in docs}
    rows: list[dict[str, Any]] = []
    for s in store.list_states():
        if not _owner_ok(s.get("owner", ""), owner):
            continue
        done = periods.get(s.get("receipt_id", ""), {})
        start, end = done.get("period_start", ""), done.get("period_end", "")
        status = _status(s, corrections)
        rows.append(
            {
                "upload_id": s["upload_id"],
                "institution": INSTITUTION_LABELS.get(s.get("institution", ""), "?"),
                "doc_type": s.get("doc_type", ""),
                "account": mask_label(s.get("account_label", "")) or "(not given)",
                "period": f"{start} – {end}" if start else s.get("as_of") or "unknown",
                "status": status,
                "received": s.get("created_at", ""),
                "note": (
                    (s.get("reason") or "")[:120]
                    if status == "quarantined"
                    else (
                        (
                            "same file as "
                            + ", ".join(s.get("duplicate_of") or ["a kept original"])
                        )
                        if status == "duplicate"
                        else ""
                    )
                ),
            }
        )
    LOG.info("intake queue: %d rows", len(rows))
    return rows


def kpi_cards(
    store: EvidenceStore, owner: str = "", as_of: date | None = None
) -> list[dict[str, Any]]:
    """Return counts per status (a zero is real: the store was read)."""
    rows = queue_rows(store, owner)
    count = {s: sum(1 for r in rows if r["status"] == s) for s in _STATUSES}
    year = (as_of or datetime.now(timezone.utc).date()).year
    accepted_year = sum(
        1
        for r in rows
        if r["status"] in ("accepted", "correction") and r["received"][:4] == str(year)
    )
    return [
        {"label": "Inbox", "value": count["queued"]},
        {"label": "Needs review", "value": count["needs review"]},
        {"label": "Possible duplicates", "value": count["duplicate"]},
        {"label": "Quarantined", "value": count["quarantined"]},
        {"label": "Corrections", "value": count["correction"]},
        {"label": f"Accepted ({year})", "value": accepted_year},
    ]


_STATUSES = (
    "queued",
    "needs review",
    "duplicate",
    "quarantined",
    "correction",
    "accepted",
)


def lineage_rows(store: EvidenceStore, owner: str = "") -> list[dict[str, Any]]:
    """Correction links v1->v2: superseding receipt, fact counts, acceptor."""
    rows: list[dict[str, Any]] = []
    for key, chain in chains(_receipt_docs(store)).items():
        if not all(_owner_ok(d["owner"], owner) for d in chain):
            continue
        for n, (old, new) in enumerate(zip(chain, chain[1:]), start=1):
            rows.append(
                {
                    "document": f"{doc_name(key[0], key[1])} {chain[0]['account']}".strip(),
                    "period": _period_label(key[3], key[4]),
                    "version": f"v{n} → v{n + 1}",
                    "superseded_receipt": old["receipt_id"][:16] + "…",
                    "superseding_receipt": new["receipt_id"][:16] + "…",
                    "old_facts": old["facts"],
                    "new_facts": new["facts"],
                    "accepted_by": new["actor"] or "unknown",
                    "accepted_at": new["accepted_at"],
                }
            )
    return sorted(rows, key=lambda r: r["accepted_at"], reverse=True)


# -- missing-document checklist ----------------------------------------------
class RegisterError(ValueError):
    """The expected-document register is unreadable or invalid."""


def register_path(root: Path, env: dict[str, str]) -> Path:
    """Where the owner's expected-document register is read from."""
    override = env.get(EXPECTED_DOCS_ENV, "").strip()
    return Path(override) if override else root / EXPECTED_DOCS_NAME


def load_register(path: Path) -> list[dict[str, str]] | None:
    """Parse the register; ``None`` when absent. Raises on bad content."""
    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        if size > MAX_REGISTER_BYTES:
            raise RegisterError(f"register too large (over {MAX_REGISTER_BYTES} bytes)")
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise RegisterError("expected-document register unreadable") from exc
    except UnicodeDecodeError as exc:
        raise RegisterError("register is not UTF-8 text") from exc
    lines = [
        ln
        for ln in text.splitlines(keepends=True)
        if ln.strip() and not ln.startswith("#")
    ]
    try:
        return _parse_register(csv.DictReader(lines))
    except csv.Error as exc:
        raise RegisterError("register is not valid CSV") from exc


def _parse_register(reader: csv.DictReader) -> list[dict[str, str]]:
    if set(REGISTER_COLUMNS) - set(reader.fieldnames or ()):
        raise RegisterError("register is missing columns: use the template")
    items = []
    for n, raw in enumerate(reader, start=2):
        cells = {k: raw.get(k) or "" for k in REGISTER_COLUMNS}
        problem = _cell_problem(cells)
        row = {k: v.strip() for k, v in cells.items()}
        problem = problem or _register_problem(row)
        if problem:
            raise RegisterError(f"register line {n}: {problem}")
        items.append(row)
    return items


def _cell_problem(cells: dict[str, str]) -> str:
    """Length cap and spreadsheet-formula guard, on the raw (unstripped) cell."""
    for name, value in cells.items():
        if len(value) > MAX_CELL_CHARS:
            return f"{name} is too long (over {MAX_CELL_CHARS} characters)"
        if value.startswith(_FORMULA_START) or value.strip().startswith(_FORMULA_START):
            return f"{name} looks like a spreadsheet formula"
    return ""


def _register_problem(row: dict[str, str]) -> str:
    if row["doc_type"] not in DOC_TYPES.get(row["institution"], {}):
        return "unknown institution or doc_type"
    if row["cadence"] not in CADENCES:
        return "cadence must be monthly, quarterly or annual"
    if row["account_last4"] and not _LAST4.match(row["account_last4"]):
        return "account_last4 must be exactly 4 digits"
    if not _OWNER.match(row["owner"]) or not is_masked_ok(row["owner"]):
        return "owner has unsupported characters or is too long"
    if not _BLOCKS.match(row["blocks"]):
        return "blocks has unsupported characters or is too long"
    if not is_masked_ok(row["blocks"]):
        return "blocks must not carry an account number (more than 4 digits)"
    if row["priority"] and row["priority"] not in PRIORITIES:
        return "priority must be high, medium or low"
    if row["start"]:
        try:
            date.fromisoformat(row["start"])
        except ValueError:
            return "start is not a date (YYYY-MM-DD)"
    return ""


def _periods(
    cadence: str, as_of: date, start: date | None
) -> list[tuple[str, date, date]]:
    """Due periods (ended before ``as_of``), newest first, within lookback."""
    out: list[tuple[str, date, date]] = []
    year, month = as_of.year, as_of.month
    step = {"monthly": 1, "quarterly": 3, "annual": 12}[cadence]
    while len(out) < _LOOKBACK[cadence] + 1 and year >= 2000:
        if cadence == "monthly":
            first, last_m = month, month
        elif cadence == "quarterly":
            first = (month - 1) // 3 * 3 + 1
            last_m = first + 2
        else:
            first, last_m = 1, 12
        begin = date(year, first, 1)
        end = date(year, last_m, monthrange(year, last_m)[1])
        if end < as_of and (start is None or end >= start):
            label = (
                f"{year}-{first:02d}"
                if cadence == "monthly"
                else (
                    f"{year}-Q{(first - 1) // 3 + 1}"
                    if cadence == "quarterly"
                    else str(year)
                )
            )
            out.append((label, begin, end))
        month -= step
        while month < 1:
            month += 12
            year -= 1
    return out[: _LOOKBACK[cadence]]


def _covers(doc: dict[str, Any], begin: date, end: date) -> bool:
    try:
        d_start = date.fromisoformat(doc["period_start"])
        d_end = date.fromisoformat(doc["period_end"])
    except ValueError:
        return False
    return begin <= d_end <= end or (d_start <= begin and d_end >= end)


def unavailable_row(reason: str) -> dict[str, Any]:
    """Single honest row when the checklist cannot be computed."""
    return {
        "document": reason,
        "account": "",
        "period": "",
        "due": "",
        "days_overdue": None,
        "blocks": "",
        "priority": "",
        "status": "unavailable",
    }


def missing_rows(
    store: EvidenceStore,
    register: list[dict[str, str]] | None,
    owner: str = "",
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """Return expected documents with no accepted document for the period."""
    if register is None:
        return [unavailable_row("Expected-document register not configured")]
    today = as_of or datetime.now(timezone.utc).date()
    docs = _receipt_docs(store)
    rows: list[dict[str, Any]] = []
    for item in register:
        if not _owner_ok(item["owner"], owner):
            continue
        start = date.fromisoformat(item["start"]) if item["start"] else None
        candidates = [
            d
            for d in docs
            if d["institution"] == item["institution"]
            and d["doc_type"] == item["doc_type"]
            and (not item["account_last4"] or d["last4"] == item["account_last4"])
            and _owner_ok(d["owner"], item["owner"])
        ]
        for label, begin, end in _periods(item["cadence"], today, start):
            if any(_covers(d, begin, end) for d in candidates):
                continue
            rows.append(
                {
                    "document": doc_name(item["institution"], item["doc_type"]),
                    "account": (
                        f"****{item['account_last4']}"
                        if item["account_last4"]
                        else "(any account)"
                    ),
                    "period": label,
                    "due": end.isoformat(),
                    "days_overdue": (today - end).days,
                    "blocks": item["blocks"] or "(not stated)",
                    "priority": item["priority"] or "medium",
                    "status": "missing",
                }
            )
    rank = {p: i for i, p in enumerate(PRIORITIES)}
    rows.sort(key=lambda r: (rank[str(r["priority"])], -(r["days_overdue"] or 0)))
    LOG.info("missing checklist: %d rows", len(rows))
    return rows
