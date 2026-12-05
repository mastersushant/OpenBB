"""Wizard orchestration: upload -> validate -> hash -> extract -> preview -> accept.

States (owner's async-feedback principle): ``queued`` (in the inbox),
``running`` (validating / extracting), ``blocked`` (waiting for the owner's
review), ``failed`` (quarantined or an internal error), ``completed``
(accepted, receipt written) and ``rejected`` (owner rejected; quarantined).

Logging rule: ids, states, counts and sha256 hashes only.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from . import IMPORTER_VERSION, config_store, owner_config
from .config_store import ConfigPublishError
from .fidelity_history import extract
from .importers import (
    BANK_TABLE,
    DOC_TYPES,
    DUPLICATE,
    HISTORY_TABLES,
    POSITIONS_TABLE,
    UNMAPPED,
    Context,
    account_key,
    importer_name,
    position_key,
    split_account_label,
)
from .publish import BANK_COLUMNS, HISTORY_COLUMNS, PublishError, SqlTarget
from .store import EvidenceStore, StoreError, check_upload_id, utc_now
from .validate import Limits, Validated, safe_extension, validate

LOG = logging.getLogger("portfolio_utils.import_wizard")

STEPS = (
    "choose",
    "upload",
    "validate",
    "hash",
    "extract",
    "preview",
    "accept",
)
ACTOR = "workspace-import-connection"
_TEXT_FIELD = re.compile(r"^[\w .,'&/()#*-]{0,64}$")
# Tables whose account comes from the file's (masked) account number.
_MASKED_ACCOUNT_TABLES = frozenset({POSITIONS_TABLE, *HISTORY_TABLES})
# Date that places a staged record in the receipt's period, per table.
_PERIOD_FIELDS = (
    "posted_date",
    "trade_date",
    "date_sold",
    "event_date",
    "snapshot_date",
    "grant_date",
)


def _iso_day(value: Any) -> str:
    """``YYYY-MM-DD`` for a parsable date value, else ``""`` (empty/None/garbage)."""
    try:
        return date.fromisoformat(str(value or "")[:10]).isoformat()
    except ValueError:
        return ""


class WizardError(ValueError):
    """A request the wizard refuses (message is safe to show)."""


@dataclass(frozen=True)
class UploadRequest:
    """Owner choices plus the uploaded bytes."""

    institution: str
    doc_type: str
    filename: str
    data: bytes
    owner: str = ""
    account_label: str = ""
    as_of: date | None = None


def receipt_id_for(sha256: str, importer: str) -> str:
    """Idempotency key: one receipt per (file content, importer, version)."""
    return hashlib.sha256(
        f"{sha256}|{importer}|{IMPORTER_VERSION}".encode()
    ).hexdigest()


def _clean(text: str, name: str) -> str:
    text = (text or "").strip()
    if not _TEXT_FIELD.match(text):
        raise WizardError(f"{name} has unsupported characters or is too long")
    return text


class Wizard:
    """The import wizard over an evidence store and a publish target."""

    def __init__(
        self, store: EvidenceStore, target: SqlTarget, limits: Limits | None = None
    ) -> None:
        self.store = store
        self.target = target
        self.limits = limits or Limits()

    # -- steps 1-2 ----------------------------------------------------------
    def submit(self, req: UploadRequest) -> str:
        """Store the upload in the inbox and queue it; returns the upload id."""
        if req.institution not in DOC_TYPES:
            raise WizardError("choose a supported institution")
        if req.doc_type not in DOC_TYPES[req.institution]:
            raise WizardError("choose a document type for that institution")
        owner = _clean(req.owner, "owner")
        label = _clean(req.account_label, "account label")
        if len(req.data) > self.limits.max_bytes:
            raise WizardError(
                f"file larger than the {self.limits.max_bytes} byte limit"
            )
        upload_id = self.store.new_upload_id()
        self.store.write_inbox(upload_id, req.data)
        state = {
            "upload_id": upload_id,
            "created_at": utc_now(),
            "state": "queued",
            "step": "upload",
            "institution": req.institution,
            "doc_type": req.doc_type,
            "owner": owner,
            "account_label": label,
            "as_of": req.as_of.isoformat() if req.as_of else "",
            "ext": safe_extension(req.filename),
            "size": len(req.data),
            "sha256": "",
            "messages": [],
            "records": [],
            "counts": {},
            "duplicate_of": [],
            "receipt_id": "",
        }
        self.store.save_state(state)
        LOG.info("upload %s queued (%d bytes)", upload_id, len(req.data))
        return upload_id

    # -- steps 3-6 ------------------------------------------------------------
    def process(self, upload_id: str) -> dict[str, Any]:
        """Validate, hash, detect duplicates, extract and stage for review."""
        state = self.store.load_state(upload_id)
        if state["state"] != "queued":
            return state
        try:
            return self._process(state)
        except Exception as exc:  # pylint: disable=broad-except
            LOG.error("upload %s failed: %s", upload_id, type(exc).__name__)
            state.update(state="failed", step="extract")
            state["messages"].append(f"internal error ({type(exc).__name__})")
            self.store.save_state(state)
            return state

    def _quarantine(self, state: dict[str, Any], step: str, reason: str) -> dict:
        self.store.quarantine(
            state["upload_id"],
            reason,
            {
                "sha256": state["sha256"],
                "size": state["size"],
                "ext": state["ext"],
                "institution": state["institution"],
                "doc_type": state["doc_type"],
                "step": step,
            },
        )
        state.update(state="failed", step=step, quarantined=True, reason=reason)
        self.store.save_state(state)
        LOG.info("upload %s quarantined at %s", state["upload_id"], step)
        return state

    def _process(self, state: dict[str, Any]) -> dict[str, Any]:
        upload_id = state["upload_id"]
        state.update(state="running", step="validate")
        self.store.save_state(state)
        data = self.store.read_inbox(upload_id)
        state["sha256"] = hashlib.sha256(data).hexdigest()
        checked = validate(data, f"upload{state['ext']}", self.limits)
        del data
        if not checked.ok:
            return self._quarantine(state, "validate", checked.reason)
        state["kind"] = checked.kind
        state["encoding"] = checked.encoding
        state["messages"].extend(checked.warnings)

        # Step 4: exact duplicates by content hash; never deleted.
        state["step"] = "hash"
        dups = [
            s["upload_id"]
            for s in self.store.list_states()
            if s.get("sha256") == state["sha256"] and s["upload_id"] != upload_id
        ]
        if dups or self.store.has_original(state["sha256"]):
            state["duplicate_of"] = dups
            state["exact_duplicate"] = True
            state["messages"].append("exact duplicate of an earlier upload")
        LOG.info("upload %s hashed sha256=%s", upload_id, state["sha256"])

        state["step"] = "extract"
        self.store.save_state(state)
        if checked.kind == "pdf":
            if state["doc_type"] != "statement_pdf":
                return self._quarantine(
                    state, "extract", "PDF uploaded for a tabular document type"
                )
            state["importer"] = importer_name(state["institution"], "statement_pdf")
            state["counts"] = {"staged": 0}
            return self._ready(state)
        if state["institution"] == owner_config.OWNER:
            return self._stage_config(state, checked)
        if checked.kind == "yaml":
            return self._quarantine(
                state, "extract", "YAML is accepted only for owner configuration"
            )
        if state["doc_type"] == "statement_pdf":
            return self._quarantine(state, "extract", "statement type expects a PDF")
        ctx = Context(
            institution=state["institution"],
            doc_type=state["doc_type"],
            owner=state["owner"],
            account_label=state["account_label"],
            as_of=date.fromisoformat(state["as_of"]) if state["as_of"] else None,
        )
        result = extract(checked.rows, ctx)
        if result.problem:
            return self._quarantine(state, "extract", result.problem)
        state["importer"] = result.importer
        state["reconciliation"] = result.reconciliation
        state["messages"].extend(result.notes)
        self._flag_against_target(state, result)
        state["records"] = [
            {
                "line": r.line,
                "source": r.source,
                "table": r.table,
                "values": r.values,
                "flags": [list(f) for f in r.flags],
            }
            for r in result.records
        ]
        state["counts"] = {
            "staged": len(result.records),
            "skipped_rows": result.skipped_rows,
            "flagged": sum(1 for r in result.records if r.flags),
            "duplicates": sum(
                1 for r in result.records if any(k == DUPLICATE for k, _ in r.flags)
            ),
            "unmapped": sum(
                1 for r in result.records if any(k == UNMAPPED for k, _ in r.flags)
            ),
        }
        return self._ready(state)

    def _config_household(self) -> str:
        known = config_store.households(self.target)
        return known[0] if len(known) == 1 else owner_config.DEFAULT_HOUSEHOLD

    def _stage_config(self, state: dict[str, Any], checked: Validated) -> dict:
        """Owner configuration (#1493): validate, diff against the newest version."""
        ctx = Context(
            institution=state["institution"],
            doc_type=state["doc_type"],
            as_of=date.fromisoformat(state["as_of"]) if state["as_of"] else None,
        )
        result = owner_config.extract_config(state["doc_type"], checked, ctx)
        if result.problem:
            return self._quarantine(state, "extract", result.problem)
        cfg = dict(result.config)
        new = [r.values for r in result.records]
        try:
            household = cfg.get("household") or self._config_household()
            base_version, base = config_store.latest_items(self.target, household)
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("config target unavailable: %s", type(exc).__name__)
            state["messages"].append(
                "publish target unavailable: carried-over items not checked"
            )
            household = cfg.get("household") or owner_config.DEFAULT_HOUSEHOLD
            base_version, base = None, []
        problem = owner_config.check_merged(
            owner_config.merge(base, cfg["covered"], new)
        )
        if problem:
            return self._quarantine(state, "extract", problem)
        status, removed = owner_config.diff(base, cfg["covered"], new)
        for rec, flag in zip(result.records, status):
            rec.flags.insert(0, (flag, f"{flag} compared with the current version"))
        if not cfg.get("as_of"):
            cfg["as_of"] = datetime.now(timezone.utc).date().isoformat()
            state["messages"].append("as-of not given: the upload date applies")
        if "review_every_days" not in cfg and base_version:
            cfg["review_every_days"] = base_version.get("review_every_days")
        if removed:
            state["messages"].append(f"{removed} items removed from the covered kinds")
        state["importer"] = result.importer
        state["config"] = {
            "household": household,
            "as_of": cfg["as_of"],
            "review_every_days": cfg.get("review_every_days"),
            "covered": cfg["covered"],
        }
        state["records"] = [
            {
                "line": r.line,
                "source": r.source,
                "table": r.table,
                "values": r.values,
                "flags": [list(f) for f in r.flags],
            }
            for r in result.records
        ]
        state["counts"] = {
            "staged": len(result.records),
            "skipped_rows": result.skipped_rows,
            **{k: status.count(k) for k in ("new", "changed", "unchanged")},
            "removed": removed,
        }
        return self._ready(state)

    def _publish_config(self, state: dict[str, Any], receipt_id: str) -> dict:
        cfg = state["config"]
        try:
            return config_store.publish_config(
                self.target,
                household=cfg["household"],
                as_of=cfg["as_of"],
                review_every_days=cfg.get("review_every_days"),
                covered=cfg["covered"],
                new_items=[r["values"] for r in state["records"]],
                receipt_id=receipt_id,
                source_sha256=state["sha256"],
            )
        except ConfigPublishError as exc:
            state["messages"].append(str(exc))
            self.store.save_state(state)
            LOG.error("upload %s config publish failed", state["upload_id"])
            raise WizardError(str(exc)) from exc

    def _ready(self, state: dict[str, Any]) -> dict[str, Any]:
        state.update(state="blocked", step="preview")
        self.store.save_state(state)
        LOG.info(
            "upload %s staged: %s",
            state["upload_id"],
            {k: v for k, v in state["counts"].items()},
        )
        return state

    def _flag_against_target(self, state: dict[str, Any], result: Any) -> None:
        """Map accounts to owners and flag rows already in the target."""
        try:
            owners = self.target.account_owners()
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("target unavailable for mapping: %s", type(exc).__name__)
            state["messages"].append("publish target unavailable: mapping not checked")
            owners = []
        by_key: dict[tuple[str, str], tuple[str, str]] = {}
        by_name: dict[str, str] = {}
        for account_name, owner in owners:
            name, number = split_account_label(account_name)
            by_key[account_key(name, number)] = (account_name, owner)
            by_name[account_name] = owner
        links: dict[str, str] = {}
        for rec in result.records:
            values = rec.values
            info = result.accounts.get(values["account_name"], {})
            match = (
                by_key.get(account_key(info["name"], info["masked"]))
                if rec.table in _MASKED_ACCOUNT_TABLES and info.get("masked")
                else None
            )
            if match is None and values["account_name"] in by_name:
                match = (values["account_name"], by_name[values["account_name"]])
            if match:
                values["account_name"] = match[0]
                if state["owner"] and match[1] != state["owner"]:
                    rec.flags.append(
                        ("note", "account already mapped to a different owner")
                    )
            elif state["owner"]:
                links[values["account_name"]] = state["owner"]
                rec.flags.append(("note", "new account; mapped to the chosen owner"))
            else:
                rec.flags.append((UNMAPPED, "account has no owner mapping"))
        state["owner_links"] = sorted(links.items())
        snapshots = sorted(
            {
                str(r.values["snapshot_date"])
                for r in result.records
                if r.table == POSITIONS_TABLE
            }
        )
        fps = [
            r.values["txn_fingerprint"] for r in result.records if r.table == BANK_TABLE
        ]
        try:
            present, present_fps = self.target.existing(snapshots, fps)
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("target unavailable for duplicates: %s", type(exc).__name__)
            state["messages"].append(
                "publish target unavailable: duplicates not checked"
            )
            return
        for rec in result.records:
            if rec.table == POSITIONS_TABLE and position_key(rec.values) in present:
                rec.flags.append((DUPLICATE, "position already published"))
            if rec.table == BANK_TABLE and rec.values["txn_fingerprint"] in present_fps:
                rec.flags.append((DUPLICATE, "transaction already published"))
        self._flag_published_history(state, result)

    def _flag_published_history(self, state: dict[str, Any], result: Any) -> None:
        """Flag history rows whose fingerprint is already in the target."""
        for table in HISTORY_TABLES:
            recs = [r for r in result.records if r.table == table]
            if not recs:
                continue
            try:
                present = self.target.existing_history(
                    table, [r.values["fingerprint"] for r in recs]
                )
            except Exception as exc:  # pylint: disable=broad-except
                LOG.warning(
                    "target unavailable for %s duplicates: %s",
                    table,
                    type(exc).__name__,
                )
                state["messages"].append(
                    f"publish target unavailable for {table}: duplicates not checked"
                )
                continue
            for rec in recs:
                if rec.values["fingerprint"] in present and not any(
                    k == DUPLICATE for k, _ in rec.flags
                ):
                    rec.flags.append((DUPLICATE, "row already published"))

    # -- step 7 ---------------------------------------------------------------
    def latest_pending(self) -> str:
        """Newest upload waiting for review, or ``""``."""
        for state in self.store.list_states():
            if state["state"] == "blocked":
                return state["upload_id"]
        return ""

    def accept(self, upload_id: str) -> dict[str, Any]:
        """Publish in one transaction, write the receipt, keep the original."""
        check_upload_id(upload_id)
        with self.store.lock:
            state = self.store.load_state(upload_id)
            if state["state"] == "completed":
                return self.store.read_receipt(state["receipt_id"]) or {}
            if state["state"] != "blocked":
                raise WizardError(f"upload is {state['state']}, not awaiting review")
            data = self.store.read_inbox(upload_id)
            if hashlib.sha256(data).hexdigest() != state["sha256"]:
                raise WizardError("inbox file changed since validation")
            receipt_id = receipt_id_for(state["sha256"], state["importer"])
            existing = self.store.read_receipt(receipt_id)
            if existing is not None:
                state["messages"].append(
                    "already imported by an earlier accept; nothing published again"
                )
                state["original"] = self.store.keep_original(
                    upload_id, state["sha256"], state["ext"]
                )
                return self._complete(state, receipt_id, existing)
            if state.get("config"):
                counts = self._publish_config(state, receipt_id)
            else:
                counts = self._publish_facts(state, receipt_id)
            # Receipt before moving the original: if anything fails after the
            # commit, the retry re-publishes nothing (rows are skipped as
            # already present) and then writes the receipt.
            original = f"originals/{self.store.original_path(state['sha256'], state['ext']).name}"
            receipt = self._receipt(state, receipt_id, counts, original)
            if not self.store.write_receipt(receipt_id, receipt):
                receipt = self.store.read_receipt(receipt_id) or receipt
            state["original"] = self.store.keep_original(
                upload_id, state["sha256"], state["ext"]
            )
            return self._complete(state, receipt_id, receipt)

    def _publish_facts(self, state: dict[str, Any], receipt_id: str) -> dict:
        positions, bank, history = self._publishable(state, receipt_id)
        try:
            return self.target.publish(
                positions,
                bank,
                [tuple(x) for x in state.get("owner_links", [])],
                history,
            )
        except PublishError as exc:
            state["messages"].append(str(exc))
            self.store.save_state(state)
            LOG.error("upload %s publish failed", state["upload_id"])
            raise WizardError(str(exc)) from exc

    def _publishable(
        self, state: dict[str, Any], receipt_id: str
    ) -> tuple[
        list[dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]]
    ]:
        positions: list[dict[str, Any]] = []
        bank: list[dict[str, Any]] = []
        history: dict[str, list[dict[str, Any]]] = {}
        for rec in state["records"]:
            kinds = {k for k, _ in rec["flags"]}
            texts = " ".join(t for _, t in rec["flags"])
            if "will not publish" in texts:
                continue
            if DUPLICATE in kinds:
                continue  # already present (or repeated in the file)
            if rec["table"] == POSITIONS_TABLE:
                positions.append(rec["values"])
                continue
            row = dict(
                rec["values"],
                source_file_sha256=state["sha256"],
                source_line=rec["line"],
                import_receipt_id=receipt_id,
                importer=state["importer"],
                importer_version=IMPORTER_VERSION,
            )
            if rec["table"] == BANK_TABLE:
                bank.append({c: row.get(c) for c in BANK_COLUMNS})
            else:
                cols = HISTORY_COLUMNS[rec["table"]]
                history.setdefault(rec["table"], []).append(
                    {c: row.get(c) for c in cols}
                )
        return positions, bank, history

    def _receipt(
        self,
        state: dict[str, Any],
        receipt_id: str,
        counts: dict[str, Any],
        original: str,
    ) -> dict[str, Any]:
        dates = sorted(
            day
            for day in (
                _iso_day(
                    next(
                        (r["values"][f] for f in _PERIOD_FIELDS if r["values"].get(f)),
                        "",
                    )
                )
                for r in state["records"]
            )
            if day
        )
        if state.get("config"):
            dates = [state["config"]["as_of"]]
        recon = state.get("reconciliation") or {}
        if recon.get("period_start") and recon.get("period_end"):
            period = {"start": recon["period_start"], "end": recon["period_end"]}
        elif dates:
            period = {"start": dates[0], "end": dates[-1]}
        else:
            period = {}
        return {
            "receipt_id": receipt_id,
            "upload_id": state["upload_id"],
            "actor": ACTOR,
            "owner": state["owner"],
            "accepted_at": utc_now(),
            "file_sha256": state["sha256"],
            "file_size": state["size"],
            "file_ext": state["ext"],
            "institution": state["institution"],
            "doc_type": state["doc_type"],
            "importer": state["importer"],
            "importer_version": IMPORTER_VERSION,
            "target": self.target.name,
            "tables": counts,
            "row_counts": dict(state["counts"]),
            "period": period,
            # Config uploads (#1493) carry no account_name; facts always do.
            "accounts": sorted(
                {
                    str(r["values"]["account_name"])
                    for r in state["records"]
                    if r["values"].get("account_name")
                }
            ),
            "reconciliation": state.get("reconciliation") or {},
            "original": original,
        }

    def _complete(
        self, state: dict[str, Any], receipt_id: str, receipt: dict[str, Any]
    ) -> dict[str, Any]:
        state.update(state="completed", step="accept", receipt_id=receipt_id)
        self.store.save_state(state)
        LOG.info(
            "upload %s completed receipt=%s sha256=%s",
            state["upload_id"],
            receipt_id,
            state["sha256"],
        )
        return receipt

    def reject(self, upload_id: str) -> dict[str, Any]:
        """Owner rejected at review: quarantine the file with that reason."""
        check_upload_id(upload_id)
        with self.store.lock:
            state = self.store.load_state(upload_id)
            if state["state"] != "blocked":
                raise WizardError(f"upload is {state['state']}, not awaiting review")
            self.store.quarantine(
                upload_id,
                "rejected by the owner at review",
                {
                    "sha256": state["sha256"],
                    "size": state["size"],
                    "ext": state["ext"],
                    "institution": state["institution"],
                    "doc_type": state["doc_type"],
                    "step": "preview",
                },
            )
            state.update(state="rejected", step="preview", quarantined=True)
            state["reason"] = "rejected by the owner at review"
            self.store.save_state(state)
        LOG.info("upload %s rejected", upload_id)
        return state


__all__ = [
    "STEPS",
    "StoreError",
    "UploadRequest",
    "Wizard",
    "WizardError",
    "receipt_id_for",
]
