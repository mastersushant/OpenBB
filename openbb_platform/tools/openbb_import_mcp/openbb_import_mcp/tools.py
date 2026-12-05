"""Privacy-preserving tool logic for the import wizard MCP server (#1520).

Every result is built from an explicit field whitelist: counts, hashes,
statuses, validation/quarantine reasons and masked labels. Rows, raw values
and file text never leave this module, even when the gateway sends them.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from openbb_import_client.client import (
    SOURCES,
    TEMPLATE_PREFIX,
    ImportClient,
    ValidationError,
    load_config,
    mask_label,
)

ENV_ALLOWED_DIRS = "OPENBB_IMPORT_ALLOWED_DIRS"
MAX_TEXT = 200
MAX_ITEMS = 500
UPLOAD_WAIT_SECONDS = 30.0

# Field kinds. "id": opaque identifiers and hashes, kept only when they match
# _ID; "plain": server metadata (states, dates, document names), length-capped;
# "label": free text that may carry account numbers, masked. Anything not
# listed is dropped.
SUMMARY_FIELDS = {
    "upload_id": "id",
    "state": "plain",
    "institution": "plain",
    "doc_type": "plain",
    "account": "label",
    "sha256": "id",
    "importer": "plain",
    "rows": "count",
    "clean_rows": "count",
    "flag_counts": "counts",
    "reasons": "counts",
    "counts": "counts",
    "reason": "label",
    "messages": "labels",
    "ready_to_accept": "flag",
}
STATUS_FIELDS = {
    "upload_id": "id",
    "institution": "plain",
    "doc_type": "plain",
    "account": "label",
    "period": "plain",
    "status": "plain",
    "received": "plain",
    "note": "label",
}
RECEIPT_FIELDS = {
    "accepted_at": "plain",
    "document": "plain",
    "period": "plain",
    "published": "count",
    "skipped": "count",
    "target": "plain",
    "importer": "plain",
    "file_sha256": "id",
    "receipt_id": "id",
}
TEMPLATE_FIELDS = {
    "kind": "id",
    "source": "id",
    "label": "label",
    "filename": "id",
}
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}…?$")


class LocalReason(ValidationError):
    """A refusal raised by this package with a fixed, literal reason.

    Only subclasses of this class may show their text to the model; the text
    must never be built from gateway responses or file contents.
    """


class PathNotAllowed(LocalReason):
    """The upload path is outside the operator's allowlist."""


class PreviewRequired(LocalReason):
    """Accept was attempted without a passing preview."""


class UploadChanged(LocalReason):
    """The upload changed after its preview."""


# ---- sanitisers --------------------------------------------------------------


def _text(value: Any) -> str:
    """Return a masked, length-capped string (numbers in labels are masked)."""
    return mask_label(str(value if value is not None else ""))[:MAX_TEXT]


def _plain(value: Any) -> str:
    return str(value if value is not None else "")[:MAX_TEXT]


def _ident(value: Any) -> str:
    text = str(value if value is not None else "")
    return text if _ID.match(text) else ""


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _count_map(value: Any) -> dict[str, int | float]:
    """Keep only ``{masked label: number}`` pairs."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, int | float] = {}
    for key, raw in list(value.items())[:MAX_ITEMS]:
        num = _number(raw)
        if num is not None:
            out[_text(key)] = num
    return out


def _field(kind: str, value: Any) -> Any:  # noqa: PLR0911
    if kind == "id":
        return _ident(value)
    if kind == "plain":
        return _plain(value)
    if kind == "label":
        return _text(value)
    if kind == "count":
        return _number(value)
    if kind == "counts":
        return _count_map(value)
    if kind == "labels":
        return [_text(m) for m in value[:MAX_ITEMS]] if isinstance(value, list) else []
    return value is True  # "flag"


def _pick(row: Mapping[str, Any], fields: Mapping[str, str]) -> dict[str, Any]:
    """Whitelisted copy of ``row``; unknown fields are dropped."""
    return {
        name: _field(kind, row[name]) for name, kind in fields.items() if name in row
    }


def sanitise_summary(body: Mapping[str, Any]) -> dict[str, Any]:
    """Whitelisted copy of an upload summary (no rows, no raw values)."""
    out = _pick(body, SUMMARY_FIELDS)
    out["ready_to_accept"] = body.get("ready_to_accept") is True
    return out


def sanitise_rows(rows: Any, fields: Mapping[str, str]) -> list[dict[str, Any]]:
    """Whitelisted copies of list rows."""
    if not isinstance(rows, list):
        return []
    return [_pick(r, fields) for r in rows[:MAX_ITEMS] if isinstance(r, dict)]


# ---- path allowlist ----------------------------------------------------------


def allowed_roots(env: Mapping[str, str]) -> list[Path]:
    """Return the resolved, existing folders in ``OPENBB_IMPORT_ALLOWED_DIRS``."""
    roots = []
    for raw in (env.get(ENV_ALLOWED_DIRS) or "").split(os.pathsep):
        part = raw.strip()
        if not part or not Path(part).is_absolute():
            continue
        try:
            root = Path(part).resolve(strict=True)
        except OSError:
            continue
        if root.is_dir():
            roots.append(root)
    return roots


def resolve_allowed_path(path: str, env: Mapping[str, str]) -> Path:
    """Return the real path of ``path`` when it is a file inside the allowlist.

    Refuses relative paths and any ``..`` component outright, then resolves
    symlinks and junctions and requires the *real* path to sit under a
    resolved allowed folder, so a link pointing out of the allowlist fails.
    """
    roots = allowed_roots(env)
    if not roots:
        raise PathNotAllowed(f"no allowed folders configured; set {ENV_ALLOWED_DIRS}")
    raw = Path(path or "")
    if not path or not raw.is_absolute():
        raise PathNotAllowed("path must be absolute and inside the allowed folders")
    if ".." in raw.parts:
        raise PathNotAllowed("path traversal ('..') is not allowed")
    try:
        real = raw.resolve(strict=True)
    except OSError:
        raise PathNotAllowed("file not found in the allowed folders") from None
    if not any(real == root or real.is_relative_to(root) for root in roots):
        raise PathNotAllowed("path is outside the allowed folders")
    if not real.is_file():
        raise PathNotAllowed("path is not a file in the allowed folders")
    return real


# ---- tools -------------------------------------------------------------------


class ImportTools:
    """The seven MCP tools, over :class:`ImportClient`.

    ``previewed`` records uploads whose preview passed validation in this
    session; :meth:`accept` refuses anything else.
    """

    def __init__(
        self,
        client_factory: Callable[[], ImportClient] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._env = os.environ if env is None else env
        self._factory = client_factory or (
            lambda: ImportClient(load_config(env=self._env))
        )
        self.previewed: dict[str, str] = {}

    def sources(self) -> dict[str, Any]:
        """Supported ``source`` values (no network call)."""
        return {
            "sources": [
                {"source": name, "document": doc} for name, doc in SOURCES.items()
            ],
            "template_source": f"{TEMPLATE_PREFIX}<kind>",
            "explicit_source": "institution:doc_type",
        }

    def upload(self, path: str, source: str) -> dict[str, Any]:
        """Upload an allowlisted file and return its validation summary."""
        real = resolve_allowed_path(path, self._env)
        client = self._factory()
        upload_id = client.upload(real, source)
        return sanitise_summary(client.wait(upload_id, timeout=UPLOAD_WAIT_SECONDS))

    def status(self, upload_id: str | None = None) -> dict[str, Any]:
        """One upload's summary, or every upload (masked accounts)."""
        client = self._factory()
        if upload_id:
            return sanitise_summary(client.summary(upload_id))
        return {"uploads": sanitise_rows(client.status(), STATUS_FIELDS)}

    def preview_summary(self, upload_id: str) -> dict[str, Any]:
        """Return counts, hash, reasons and masked labels; arm :meth:`accept`."""
        out = sanitise_summary(self._factory().summary(upload_id))
        uid = out.get("upload_id", "")
        if out["ready_to_accept"] and uid:
            self.previewed[uid] = out.get("sha256", "")
        else:
            self.previewed.pop(uid, None)
        return out

    def accept(self, upload_id: str) -> dict[str, Any]:
        """Accept a previewed upload that passed validation (state-changing)."""
        uid = (upload_id or "").strip()
        if uid not in self.previewed:
            raise PreviewRequired(
                "run import_preview_summary first: only an upload whose preview "
                "passed validation can be accepted"
            )
        client = self._factory()
        current = sanitise_summary(client.summary(uid))
        if current.get("sha256", "") != self.previewed[uid]:
            self.previewed.pop(uid, None)
            raise UploadChanged("upload changed since its preview; preview again")
        res = client.accept(uid)
        self.previewed.pop(uid, None)
        return {
            "upload_id": _ident(res.get("upload_id", uid)),
            "state": "accepted",
            "sha256": _ident(res.get("sha256", "")),
        }

    def templates(self) -> dict[str, Any]:
        """Owner-input templates (``template:<kind>``), metadata only."""
        return {
            "templates": sanitise_rows(self._factory().templates(), TEMPLATE_FIELDS)
        }

    def receipts(self) -> dict[str, Any]:
        """Accepted-upload receipts (counts and hash prefixes)."""
        return {"receipts": sanitise_rows(self._factory().receipts(), RECEIPT_FIELDS)}
