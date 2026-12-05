"""Evidence store on the Docker host's data disk (#1488).

Layout under the root (``IMPORT_WIZARD_EVIDENCE_DIR``; on the host
``/mnt/data2/openbb-evidence``), every directory mode 700:

* ``inbox/<upload_id>.upload``     the uploaded bytes until accept/reject
* ``quarantine/<upload_id>.upload`` + ``.json``  rejected bytes and the reason
* ``originals/<sha256><ext>``      accepted originals, content-addressed,
  written once and made read-only (mode 400)
* ``receipts/<receipt_id>.json``   immutable import receipts (mode 400,
  created with O_EXCL, never rewritten)
* ``staging/<upload_id>.json``     wizard state and staged records

No path ever comes from the client: upload ids are generated here and every
id taken from a request must match :data:`UPLOAD_ID_RE`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SUBDIRS = ("inbox", "quarantine", "originals", "receipts", "staging")
UPLOAD_ID_RE = re.compile(r"^U\d{8}T\d{6}Z-[0-9a-f]{6}$")
RECEIPT_ID_RE = re.compile(r"^[0-9a-f]{64}$")
SHA_RE = RECEIPT_ID_RE
EXT_RE = re.compile(r"^\.(csv|xlsx|zip|pdf|yaml|yml)$")


class StoreError(ValueError):
    """Bad identifier or store state (message carries no file content)."""


def utc_now() -> str:
    """UTC timestamp, second precision, ISO 8601 with Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_upload_id(upload_id: str) -> str:
    """Return ``upload_id`` when it is a store-generated id, else raise."""
    if not isinstance(upload_id, str) or not UPLOAD_ID_RE.match(upload_id):
        raise StoreError("invalid upload id")
    return upload_id


class EvidenceStore:
    """Filesystem evidence store. Thread-safe for one process."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.lock = threading.RLock()

    # -- layout -----------------------------------------------------------
    def ensure(self) -> None:
        """Create the root and sub-directories (mode 700) when missing."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in SUBDIRS:
            path = self.root / name
            path.mkdir(mode=0o700, exist_ok=True)
            os.chmod(path, 0o700)

    def ready(self) -> bool:
        """Whether every sub-directory exists and is writable."""
        return all(
            (self.root / n).is_dir() and os.access(self.root / n, os.W_OK)
            for n in SUBDIRS
        )

    def _dir(self, name: str) -> Path:
        return self.root / name

    # -- ids ----------------------------------------------------------------
    @staticmethod
    def new_upload_id() -> str:
        """Return a fresh, sortable upload id."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return f"U{stamp}-{secrets.token_hex(3)}"

    # -- private file helpers -----------------------------------------------
    @staticmethod
    def _create(path: Path, data: bytes, mode: int = 0o600) -> bool:
        """Create ``path`` exclusively; False when it already exists."""
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, mode)
        return True

    def _replace_json(self, path: Path, payload: dict[str, Any]) -> None:
        tmp = path.with_suffix(f".{secrets.token_hex(4)}.tmp")
        self._create(tmp, json.dumps(payload, indent=1, sort_keys=True).encode())
        os.replace(tmp, path)

    # -- inbox / quarantine ---------------------------------------------------
    def inbox_path(self, upload_id: str) -> Path:
        """Inbox file of an upload."""
        return self._dir("inbox") / f"{check_upload_id(upload_id)}.upload"

    def write_inbox(self, upload_id: str, data: bytes) -> None:
        """Store uploaded bytes in the private inbox (never overwrites)."""
        if not self._create(self.inbox_path(upload_id), data):
            raise StoreError("upload already exists")

    def read_inbox(self, upload_id: str) -> bytes:
        """Bytes of an upload still in the inbox."""
        return self.inbox_path(upload_id).read_bytes()

    def quarantine(self, upload_id: str, reason: str, meta: dict[str, Any]) -> None:
        """Move an upload from the inbox to quarantine with its reason."""
        check_upload_id(upload_id)
        with self.lock:
            src = self.inbox_path(upload_id)
            dest = self._dir("quarantine") / f"{upload_id}.upload"
            if src.exists():
                os.replace(src, dest)
                os.chmod(dest, 0o400)
            record = dict(meta, upload_id=upload_id, reason=reason, at=utc_now())
            self._create(
                self._dir("quarantine") / f"{upload_id}.json",
                json.dumps(record, sort_keys=True).encode(),
                0o400,
            )

    def list_quarantine(self) -> list[dict[str, Any]]:
        """Quarantine records, newest first."""
        items = []
        for path in self._dir("quarantine").glob("*.json"):
            try:
                items.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return sorted(items, key=lambda r: r.get("upload_id", ""), reverse=True)

    # -- originals ------------------------------------------------------------
    def original_path(self, sha256: str, ext: str) -> Path:
        """Content-addressed location of an accepted original."""
        if not SHA_RE.match(sha256) or not EXT_RE.match(ext):
            raise StoreError("invalid original key")
        return self._dir("originals") / f"{sha256}{ext}"

    def has_original(self, sha256: str) -> bool:
        """Whether an original with this hash is already kept."""
        return any(self._dir("originals").glob(f"{sha256}.*"))

    def keep_original(self, upload_id: str, sha256: str, ext: str) -> str:
        """Move the inbox file to ``originals/`` (read-only); return its name.

        When identical bytes are already kept, the inbox copy is dropped
        (same content hash, so no evidence is lost).
        """
        dest = self.original_path(sha256, ext)
        src = self.inbox_path(upload_id)
        with self.lock:
            if dest.exists():
                if src.exists():
                    src.unlink()
            else:
                os.replace(src, dest)
                os.chmod(dest, 0o400)
        return f"originals/{dest.name}"

    # -- receipts -------------------------------------------------------------
    def receipt_path(self, receipt_id: str) -> Path:
        """Location of a receipt."""
        if not RECEIPT_ID_RE.match(receipt_id or ""):
            raise StoreError("invalid receipt id")
        return self._dir("receipts") / f"{receipt_id}.json"

    def write_receipt(self, receipt_id: str, payload: dict[str, Any]) -> bool:
        """Write an immutable receipt; False when one already exists."""
        data = json.dumps(payload, indent=1, sort_keys=True).encode()
        return self._create(self.receipt_path(receipt_id), data, 0o400)

    def read_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        """Return a receipt, or None."""
        path = self.receipt_path(receipt_id)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def list_receipts(self) -> list[dict[str, Any]]:
        """All receipts, newest first."""
        items = []
        for path in self._dir("receipts").glob("*.json"):
            try:
                items.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return sorted(items, key=lambda r: r.get("accepted_at", ""), reverse=True)

    # -- state ----------------------------------------------------------------
    def state_path(self, upload_id: str) -> Path:
        """Staging file of an upload."""
        return self._dir("staging") / f"{check_upload_id(upload_id)}.json"

    def save_state(self, state: dict[str, Any]) -> None:
        """Atomically write an upload's state."""
        with self.lock:
            state["updated_at"] = utc_now()
            self._replace_json(self.state_path(state["upload_id"]), state)

    def load_state(self, upload_id: str) -> dict[str, Any]:
        """Return an upload's state (raises StoreError when unknown)."""
        path = self.state_path(upload_id)
        if not path.exists():
            raise StoreError("unknown upload")
        return json.loads(path.read_text(encoding="utf-8"))

    def list_states(self) -> list[dict[str, Any]]:
        """All upload states, newest first."""
        items = []
        for path in self._dir("staging").glob("U*.json"):
            if not UPLOAD_ID_RE.match(path.stem):
                continue
            try:
                items.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return sorted(items, key=lambda r: r["upload_id"], reverse=True)
