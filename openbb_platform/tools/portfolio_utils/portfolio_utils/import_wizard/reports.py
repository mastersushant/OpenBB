"""Advisor reports: input manifests and the report list (#1516, AC-25 part a).

An **input manifest** says, for one advisor view at an as-of date, which owner
inputs and documents feed it:

* ``owner_config``: the AC-02 configuration version in force (version id,
  content hash, effective date);
* ``account_register``: the AC-01 account register (row count, hash over the
  masked rows);
* ``expected_documents``: the AC-07 expected-document register (intake view);
* ``document``: each accepted import receipt (AC-07) of the document types the
  view reads, superseded corrections left out.

Rows carry ids, hashes, dates and masked labels only: never values, owner
names or file contents. Each row has a status: ``included``, ``missing`` (the
source was read and has nothing), ``unknown`` (it cannot be decided, e.g. no
household chosen among several) or ``unavailable`` (the source could not be
read). Never a silent zero.

A **report run** freezes one manifest (``record_run``) in
``advisor_report_run`` / ``advisor_report_input`` (DDL in
``migrate_report_runs``). The routes only read. Approvals, the export preview
and any export are part (b) of #1516 and gated by the owner (#1373).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from . import advisor_accounts, config_store
from .intake import (
    RegisterError,
    accepted_documents,
    chains,
    doc_name,
    load_register,
    register_path,
)
from .masking import mask_label
from .migrate_report_runs import INPUT_TABLE, RUN_TABLE
from .publish import SqlTarget
from .store import EvidenceStore

LOG = logging.getLogger("portfolio_utils.import_wizard")

INCLUDED, MISSING, UNKNOWN, UNAVAILABLE = (
    "included",
    "missing",
    "unknown",
    "unavailable",
)
STATE_GENERATED = "generated"

# Report types the owner asked for in #1516 (monthly review, CPA package);
# the quarterly portfolio review mirrors the advisor mock. Owner input.
REPORT_TYPES: dict[str, str] = {
    "monthly_review": "Monthly review",
    "portfolio_review": "Portfolio review",
    "cpa_package": "CPA package",
}

_BALANCE_DOCS = frozenset({"positions", "lots", "checking", "savings", "credit_card"})


class View(NamedTuple):
    """An advisor view: its label, widgets and the inputs it reads."""

    label: str
    widgets: tuple[str, ...]
    doc_types: frozenset[str]
    config: bool = True
    register: bool = False
    expected: bool = False


VIEWS: dict[str, View] = {
    "networth": View(
        "Net worth & balances",
        ("adv_ov_kpis", "adv_ov_networth"),
        _BALANCE_DOCS,
        register=True,
    ),
    "accounts": View(
        "Accounts & reconciliation",
        ("adv_acct_kpis", "adv_ov_coverage", "adv_acct_recon", "adv_acct_refresh_log"),
        _BALANCE_DOCS,
        register=True,
    ),
    "allocation": View(
        "Allocation & drift",
        ("pm_ov_drift", "pm_al_matrix", "pm_al_bands", "pm_bk_location"),
        frozenset({"positions", "lots"}),
    ),
    "tax": View(
        "Tax lots & harvesting",
        ("pm_tx_kpis", "pm_tx_tlh"),
        frozenset({"lots", "realized_gains", "unrealized_lots", "activity"}),
    ),
    "income": View(
        "Income & equity compensation",
        ("pm_pf_income", "adv_plan_vesting"),
        frozenset({"activity", "stock_plan"}),
        config=False,
    ),
    "intake": View(
        "Documents & intake",
        ("adv_doc_kpis", "adv_doc_queue", "adv_doc_missing", "adv_doc_lineage"),
        _BALANCE_DOCS
        | {"activity", "realized_gains", "unrealized_lots", "stock_plan"}
        | {"statement_pdf"},
        config=False,
        expected=True,
    ),
}

_HOUSEHOLD = re.compile(r"^[\w.-]{0,40}$")
_REPORT_ID = re.compile(r"^RPT-[\w.-]{1,76}$")
COLUMNS = ("input_kind", "input_id", "label", "as_of", "sha256", "status")


def _row(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    kind: str, input_id: str, label: str, as_of: str, sha: str, status: str
) -> dict[str, Any]:
    return dict(zip(COLUMNS, (kind, input_id, mask_label(label), as_of, sha, status)))


def row_unavailable(kind: str, label: str) -> dict[str, Any]:
    """One honest row when a source cannot be read."""
    return _row(kind, "", label, "", "", UNAVAILABLE)


def _sha(payload: Any) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _check(view: str, household: str) -> View:
    if view not in VIEWS:
        raise ValueError("unknown view")
    if not _HOUSEHOLD.match(household or ""):
        raise ValueError("household id must be a short slug")
    return VIEWS[view]


# -- manifest atoms ------------------------------------------------------------
class Household(NamedTuple):
    """The household a manifest reads, resolved once per manifest.

    ``status`` is ``included`` when one is picked; else ``unknown`` (several
    configured, none chosen), ``missing`` (none configured, or the one asked
    for is not configured) or ``unavailable`` (the config store is unreadable).
    ``configured`` says whether any household has a configuration.
    """

    pick: str
    status: str
    configured: bool


def resolve_household(target: SqlTarget, household: str) -> Household:
    """Pick the household asked for, else the only one configured."""
    try:
        known = config_store.households(target)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.info("reports: config store unreadable (%s)", type(exc).__name__)
        return Household("", UNAVAILABLE, False)
    if household in known:
        return Household(household, INCLUDED, True)
    if not household and len(known) == 1:
        return Household(known[0], INCLUDED, True)
    if not known:
        return Household("", MISSING, False)
    return Household("", MISSING if household else UNKNOWN, True)


def _config_rows(target: SqlTarget, hh: Household, as_of: str) -> dict[str, Any]:
    """Return the config version row of the resolved household."""
    kind = "owner_config"
    if hh.status == UNAVAILABLE:
        return _row(kind, "", "Owner configuration", "", "", UNAVAILABLE)
    if hh.status == UNKNOWN:
        return _row(kind, "", "Household not chosen", "", "", UNKNOWN)
    if not hh.pick:
        return _row(kind, "", "No owner configuration", "", "", MISSING)
    try:
        version = config_store.version_in_force(target, hh.pick, as_of)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.info("reports: config store unreadable (%s)", type(exc).__name__)
        return _row(kind, "", "Owner configuration", "", "", UNAVAILABLE)
    if version is None:
        return _row(kind, "", "No version in force", "", "", MISSING)
    return _row(
        kind,
        f"{hh.pick} v{version['version_no']}",
        f"Owner configuration ({version['item_count']} items)",
        version["as_of"],
        str(version["content_sha256"]),
        INCLUDED,
    )


def _register_row(target: SqlTarget, hh: Household, as_of: str) -> dict[str, Any]:
    kind = "account_register"
    # Households are configured but none is picked: the register cannot be
    # chosen either. The legacy table is only for a store with no households.
    if hh.configured and not hh.pick:
        note = "household not chosen" if hh.status == UNKNOWN else "no such household"
        return _row(kind, "", f"Account register ({note})", "", "", hh.status)
    rows = advisor_accounts.register_rows(target, date.fromisoformat(as_of), hh.pick)
    if rows is None:
        return _row(kind, "", "Account register", "", "", UNAVAILABLE)
    if not rows:
        return _row(kind, "", "Account register (no accounts)", "", "", MISSING)
    masked = [[mask_label(str(r[0])), *(str(v) for v in r[1:])] for r in rows]
    sha = _sha(masked)
    label = f"Account register ({len(rows)} accounts)"
    return _row(kind, f"register:{sha[:12]}", label, "", sha, INCLUDED)


def _expected_row(store: EvidenceStore) -> dict[str, Any]:
    kind = "expected_documents"
    path = register_path(Path(store.root), dict(os.environ))
    try:
        items = load_register(path)
        if items is None:
            return _row(kind, "", "Expected-document register", "", "", MISSING)
        data = path.read_bytes()
        stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except (RegisterError, OSError):
        return _row(kind, "", "Expected-document register", "", "", UNAVAILABLE)
    sha = hashlib.sha256(data).hexdigest()
    label = f"Expected-document register ({len(items)} rows)"
    return _row(
        kind, f"expected:{sha[:12]}", label, stamp.date().isoformat(), sha, INCLUDED
    )


def _document_rows(
    store: EvidenceStore, view: View, owner: str, as_of: str
) -> list[dict[str, Any]]:
    kind = "document"
    try:
        docs = accepted_documents(store)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.info("reports: receipts unreadable (%s)", type(exc).__name__)
        return [_row(kind, "", "Accepted documents", "", "", UNAVAILABLE)]
    eligible = [
        d
        for d in docs
        if d["institution"] != "owner"
        and d["doc_type"] in view.doc_types
        and (not owner or not d["owner"] or d["owner"] == owner)
        and d["accepted_at"][:10] <= as_of
    ]
    superseded = {
        d["receipt_id"] for chain in chains(eligible).values() for d in chain[:-1]
    }
    out = []
    for d in eligible:
        if d["receipt_id"] in superseded:
            continue
        name = doc_name(d["institution"], d["doc_type"])
        label = f"{name} · {d['account']}" if d["account"] else name
        day = d["period_end"] or d["accepted_at"][:10]
        out.append(_row(kind, d["receipt_id"], label, day, d["sha256"], INCLUDED))
    return out or [_row(kind, "", "No accepted documents", "", "", MISSING)]


def live_manifest(
    store: EvidenceStore,
    target: SqlTarget,
    view: str,
    *,
    household: str = "",
    owner: str = "",
    as_of: str = "",
) -> list[dict[str, Any]]:
    """List the inputs that feed ``view`` at ``as_of`` (ISO date; blank: today)."""
    spec = _check(view, household)
    day = as_of or datetime.now(timezone.utc).date().isoformat()
    date.fromisoformat(day)
    rows: list[dict[str, Any]] = []
    if spec.config or spec.register:
        hh = resolve_household(target, household)
        if spec.config:
            rows.append(_config_rows(target, hh, day))
        if spec.register:
            rows.append(_register_row(target, hh, day))
    if spec.expected:
        rows.append(_expected_row(store))
    rows += _document_rows(store, spec, owner.strip()[:64], day)
    return rows


# -- report runs -------------------------------------------------------------
def record_run(  # pylint: disable=too-many-arguments
    store: EvidenceStore,
    target: SqlTarget,
    *,
    view: str,
    report_type: str,
    household: str = "",
    owner: str = "",
    as_of: str = "",
) -> str:
    """Freeze the manifest of ``view`` as a report run; return its report id.

    Idempotent: the id derives from the manifest hash, so recording the same
    inputs again returns the existing run.
    """
    if report_type not in REPORT_TYPES:
        raise ValueError("unknown report type")
    day = as_of or datetime.now(timezone.utc).date().isoformat()
    rows = live_manifest(
        store, target, view, household=household, owner=owner, as_of=day
    )
    sha = _sha([report_type, view, household, day, rows])
    report_id = f"RPT-{day}-{view}-{sha[:8]}"
    unresolved = sum(r["status"] != INCLUDED for r in rows)
    conn = target.connect()
    try:
        cur = target.cursor(conn)
        cur.execute(
            f"SELECT report_id FROM {RUN_TABLE} WHERE report_id = %s",  # noqa: S608
            (report_id,),
        )
        if cur.fetchall():
            return report_id
        cur.execute(
            f"INSERT INTO {RUN_TABLE} (report_id, report_type, view_id, "  # noqa: S608
            "household, as_of, created_at, state, input_count, unresolved_count, "
            "manifest_sha256) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                report_id,
                report_type,
                view,
                household,
                day,
                datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                STATE_GENERATED,
                len(rows),
                unresolved,
                sha,
            ),
        )
        for seq, r in enumerate(rows):
            cur.execute(
                f"INSERT INTO {INPUT_TABLE} (report_id, seq, input_kind, "  # noqa: S608
                "input_id, label, as_of, sha256, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (report_id, seq, *(r[c] for c in COLUMNS)),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    LOG.info("reports: run recorded, %d inputs, %d unresolved", len(rows), unresolved)
    return report_id


def _title(report_type: str, view: str, as_of: str) -> str:
    kind = REPORT_TYPES.get(report_type, report_type)
    spec = VIEWS.get(view)
    return f"{kind} · {spec.label if spec else view} ({as_of})"


def report_rows(target: SqlTarget, household: str = "") -> list[dict[str, Any]]:
    """List generated report runs, newest first; one ``unavailable`` row on error."""
    sql = (
        f"SELECT report_id, report_type, view_id, household, as_of, created_at, "  # noqa: S608
        f"state, input_count, unresolved_count FROM {RUN_TABLE}"
    )
    params: tuple = ()
    if household:
        sql += " WHERE household = %s"
        params = (household[:40],)
    try:
        found = target.read_rows(sql + " ORDER BY as_of DESC, created_at DESC", params)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.info("reports: run store unreadable (%s)", type(exc).__name__)
        return [
            {
                "report_id": "",
                "title": "Report store unavailable",
                "report_type": "",
                "view": "",
                "as_of": "",
                "inputs": None,
                "unresolved": None,
                "state": UNAVAILABLE,
                "created": "",
            }
        ]
    return [
        {
            "report_id": str(rid),
            "title": _title(str(rtype), str(view), str(day)[:10]),
            "report_type": str(rtype),
            "view": str(view),
            "as_of": str(day)[:10],
            "inputs": int(n),
            "unresolved": int(bad),
            "state": str(state),
            "created": str(created)[:19],
        }
        for rid, rtype, view, _hh, day, created, state, n, bad in found
    ]


def frozen_manifest(target: SqlTarget, report_id: str) -> list[dict[str, Any]] | None:
    """Return the inputs recorded for ``report_id``; ``None`` when there is no such run."""
    if not _REPORT_ID.match(report_id or ""):
        return None
    runs = target.read_rows(
        f"SELECT report_id FROM {RUN_TABLE} WHERE report_id = %s",  # noqa: S608
        (report_id,),
    )
    if not runs:
        return None
    rows = target.read_rows(
        f"SELECT {', '.join(COLUMNS)} FROM {INPUT_TABLE} "  # noqa: S608
        "WHERE report_id = %s ORDER BY seq",
        (report_id,),
    )
    return [dict(zip(COLUMNS, (str(v) for v in r))) for r in rows]
