"""Workspace widgets for the import wizard (#1488): manifest, apps.json, renderers.

Workspace mechanisms used (pinned third_party/workspace, no edits there):

* native ``form`` params (POST JSON to this backend with the connection's
  headers) for "Upload" and "Accept / Reject";
* the build-time overlay (deploy/docker/workspace-patches 0002) adds a file
  picker for form inputs carrying the ``importFile`` role (the file is sent
  base64 inside the JSON body) and, for forms with the
  ``includeWidgetParams`` role, adds the widget's current params, so the
  decision applies to the upload selected in the widget;
* an ``html`` widget for the step tracker, ``table`` widgets for the
  preview, history, quarantine and duplicates;
* ``disableRetrievalForCopilot`` on the preview (it shows source rows), so
  the AI sidebar gets the wizard state and accepted facts, never raw rows.
"""

from __future__ import annotations

import html
from typing import Any

from portfolio_utils.pm.widgets import widgets_manifest_entries as pm_widget_entries

from .config_widgets import widgets_manifest_entries as config_widget_entries
from .fidelity_history import staged_summary as history_summary
from .importers import DOC_TYPES, FACT_TABLES, HISTORY_TABLES, INSTITUTION_LABELS
from .intake_widgets import INTAKE_WIDGETS
from .report_routes import REPORT_WIDGETS
from .service import STEPS
from .tax_estimate import widgets_manifest_entries as tax_year_entries
from .tax_lots import widgets_manifest_entries as tax_widget_entries

CATEGORY = "Documents & Review"
UPLOAD_PARAM = {
    "paramName": "upload_id",
    "label": "Upload",
    "type": "endpoint",
    "optionsEndpoint": "options/uploads",
    "value": "",
    "description": "Upload to show (empty: the newest one waiting for review).",
}

_DOC_OPTIONS = [
    {"label": f"{INSTITUTION_LABELS[i]} · {label}", "value": f"{i}:{d}"}
    for i, docs in DOC_TYPES.items()
    for d, label in docs.items()
]

UPLOAD_FORM = {
    "type": "form",
    "paramName": "upload_form",
    "label": "Import a document",
    "description": (
        "1 Choose institution, document type and owner/account. 2 Upload. "
        "Validation, hashing and extraction then run on the server."
    ),
    "endpoint": "upload",
    "method": "POST",
    "inputParams": [
        {
            "paramName": "document",
            "label": "Institution and document type",
            "type": "text",
            "value": "fidelity:positions",
            "options": _DOC_OPTIONS,
        },
        {
            "paramName": "owner",
            "label": "Owner (account_owner)",
            "type": "text",
            "placeholder": "Owner name for new accounts (optional)",
        },
        {
            "paramName": "account_label",
            "label": "Account label (bank, single-account history, stock plan)",
            "type": "text",
            "placeholder": "e.g. Checking 1234 or Stock Plan 5678 (last 4 digits kept)",
        },
        {
            "paramName": "as_of",
            "label": "As of (if the file has no date)",
            "type": "date",
        },
        {
            "paramName": "file",
            "label": "File (.csv, .xlsx, .zip, .pdf, .yaml; max 10 MB)",
            "type": "text",
            "roles": ["importFile"],
        },
        {
            "paramName": "submit",
            "label": "Upload and validate",
            "type": "button",
            "value": True,
        },
    ],
}

DECIDE_FORM = {
    "type": "form",
    "paramName": "decide_form",
    "label": "Review decision",
    "description": "Accept publishes in one transaction and writes a receipt. "
    "Reject moves the file to quarantine.",
    "endpoint": "decide",
    "method": "POST",
    "roles": ["includeWidgetParams"],
    "inputParams": [
        {
            "paramName": "accept",
            "label": "Accept and publish",
            "type": "button",
            "value": True,
        },
        {
            "paramName": "reject",
            "label": "Reject to quarantine",
            "type": "button",
            "value": True,
        },
    ],
}


def _col(field: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": field, "headerName": header, **kw}


ACCOUNT_PARAMS = [
    {
        "paramName": "snapshot_date",
        "label": "As of",
        "description": "Valuation date; data after it is ignored.",
        "type": "date",
        "value": None,
        "optional": True,
        "show": True,
    },
    {
        "paramName": "account",
        "label": "Account",
        "description": "Account from the register; blank for all.",
        "type": "endpoint",
        "optionsEndpoint": "/options/accounts",
        "value": "",
        "optional": True,
    },
]

# Net worth widgets (#1496) follow the context header by its shared names.
NETWORTH_PARAMS = [
    {
        "paramName": "household_id",
        "label": "Household",
        "type": "text",
        "value": "",
        "show": False,
        "description": "Household (set in the context header). A store with one "
        "configured household always shows it.",
    },
    {
        "paramName": "account_scope",
        "label": "Accounts",
        "type": "text",
        "value": "all",
        "show": False,
        "description": "Account scope (set in the context header).",
        "options": [
            {"label": "All approved accounts", "value": "all"},
            {"label": "Taxable only", "value": "taxable"},
            {"label": "Retirement only", "value": "retirement"},
            {"label": "Cash and cards", "value": "cash"},
        ],
    },
    {
        "paramName": "as_of",
        "label": "As of",
        "type": "date",
        "value": "",
        "show": False,
        "description": "Valuation date (empty: today); later data is ignored.",
    },
]

# Header context (#1487): the advisor overlay drives these through the
# Owner / Account / Snapshot date groups, same names as the Portfolio API.
OWNER_PARAM = {
    "paramName": "owner",
    "label": "Owner",
    "description": "Owner (Account_Owner); empty: all owners.",
    "type": "endpoint",
    "optionsEndpoint": "options/owners",
    "value": "",
    "optional": True,
}
ACCOUNT_PARAM = {
    "paramName": "account",
    "label": "Account",
    "description": "Masked account label; empty: every account of the owner.",
    "type": "endpoint",
    "optionsEndpoint": "options/accounts",
    "value": "",
    "optional": True,
}
AS_OF_PARAM = {
    "paramName": "snapshot_date",
    "label": "As of",
    "description": "As-of date (YYYY-MM-DD); empty: today.",
    "type": "date",
    "value": None,
    "optional": True,
}
HOUSEHOLD_PARAM = {
    "paramName": "household_id",
    "label": "Household",
    "description": "Household of the owner configuration (gains budget, TLH "
    "map); a store with one configured household always uses it.",
    "type": "text",
    "value": "",
    "optional": True,
    "show": False,
}
GROUP_BY_PARAM = {
    "paramName": "group_by",
    "label": "Group by",
    "description": "account: one series per account; anything else (goal, "
    "sleeve, tag, empty): per account type (taxable, tax-deferred, Roth, HSA).",
    "type": "text",
    "value": "",
    "optional": True,
}


WIDGETS: dict[str, dict[str, Any]] = {
    "adv_ov_kpis": {
        "name": "Household KPIs",
        "description": "Net worth, liquid cash, invested assets, liabilities and "
        "savings rate for the header's scope and as-of date, with coverage "
        "(which accounts are included, stale or unknown). Unknown is not zero.",
        "type": "metric",
        "endpoint": "advisor/networth/kpis",
        "gridData": {"w": 28, "h": 5},
        "refetchInterval": 60000,
        "params": NETWORTH_PARAMS,
    },
    "adv_ov_networth": {
        "name": "Net Worth Trend",
        "description": "Month-end net worth for the last 12 months. A month with "
        "no fresh data for an account carries its last value forward, flagged "
        "stale; months with no data are gaps, not zero.",
        "type": "chart",
        "endpoint": "advisor/networth/history",
        "gridData": {"w": 20, "h": 10},
        "refetchInterval": 60000,
        "params": NETWORTH_PARAMS,
    },
    "import_wizard": {
        "name": "Import Wizard",
        "description": "Guided document import: choose, upload, validate, hash, "
        "extract, preview, accept. Shows the state of each upload.",
        "type": "html",
        "endpoint": "w/wizard",
        "gridData": {"w": 20, "h": 16},
        "refetchInterval": 5000,
        "params": [UPLOAD_PARAM, UPLOAD_FORM],
    },
    "import_preview": {
        "name": "Import Preview",
        "description": "Staged records next to their source rows, with duplicate, "
        "correction and unmapped-account flags. Accept or reject here.",
        "type": "table",
        "endpoint": "w/preview",
        "gridData": {"w": 20, "h": 16},
        "disableRetrievalForCopilot": True,
        "params": [UPLOAD_PARAM, DECIDE_FORM],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("line", "Line", cellDataType="number", width=70),
                    _col("source", "Source row", width=320),
                    _col("staged", "Staged record", width=260),
                    _col("value", "Value / amount", cellDataType="number"),
                    _col("flags", "Flags", width=260),
                ],
            }
        },
    },
    "import_history": {
        "name": "Import History",
        "description": "Receipts of accepted imports: when, file hash, importer, "
        "target and row counts.",
        "type": "table",
        "endpoint": "w/history",
        "gridData": {"w": 40, "h": 9},
        "refetchInterval": 15000,
        "params": [],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("accepted_at", "Accepted (UTC)"),
                    _col("document", "Document"),
                    _col("period", "Period"),
                    _col("published", "Rows published", cellDataType="number"),
                    _col("skipped", "Duplicates skipped", cellDataType="number"),
                    _col("target", "Target"),
                    _col("importer", "Importer"),
                    _col("file_sha256", "File sha256"),
                    _col("receipt_id", "Receipt"),
                ],
            }
        },
    },
    "adv_acct_kpis": {
        "name": "Account Health",
        "description": "Registered accounts by freshness (fresh, stale, unknown) "
        "and open reconciliation breaks. Unknown is not zero.",
        "type": "metric",
        "endpoint": "advisor/accounts/health",
        "gridData": {"w": 28, "h": 5},
        "refetchInterval": 15000,
        "params": ACCOUNT_PARAMS,
    },
    "adv_ov_coverage": {
        "name": "Coverage & As-of",
        "description": "Which registered accounts feed the totals, how fresh they "
        "are and what the register excludes.",
        "type": "markdown",
        "endpoint": "advisor/accounts/coverage",
        "gridData": {"w": 12, "h": 5},
        "refetchInterval": 15000,
        "params": ACCOUNT_PARAMS,
    },
    "adv_acct_recon": {
        "name": "Reconciliation Issues",
        "description": "Receipts whose statement or export total differs from the "
        "published rows by more than $0.01, with the receipt id as evidence.",
        "type": "table",
        "endpoint": "advisor/accounts/reconciliation",
        "gridData": {"w": 22, "h": 8},
        "refetchInterval": 15000,
        "params": ACCOUNT_PARAMS,
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("account", "Account"),
                    _col("issue", "Issue", width=260),
                    _col("status", "Status"),
                    _col("delta", "Difference", cellDataType="number"),
                    _col("evidence", "Evidence"),
                    _col("next", "Next action", width=220),
                ],
            }
        },
    },
    "adv_acct_refresh_log": {
        "name": "Refresh Log",
        "description": "Import attempts: completed, failed (quarantined), queued, "
        "running or awaiting review.",
        "type": "table",
        "endpoint": "advisor/accounts/refresh_log",
        "gridData": {"w": 18, "h": 8},
        "refetchInterval": 15000,
        "params": [ACCOUNT_PARAMS[1]],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("time", "Time (UTC)"),
                    _col("account", "Account"),
                    _col("state", "State"),
                    _col("detail", "Detail", width=240),
                ],
            }
        },
    },
    "import_quarantine": {
        "name": "Import Quarantine",
        "description": "Files that failed validation or were rejected, with the "
        "reason. Nothing here reached extraction or publishing.",
        "type": "table",
        "endpoint": "w/quarantine",
        "gridData": {"w": 20, "h": 9},
        "refetchInterval": 15000,
        "params": [],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("at", "When (UTC)"),
                    _col("upload_id", "Upload"),
                    _col("step", "Step"),
                    _col("reason", "Reason", width=300),
                    _col("ext", "Type"),
                    _col("size", "Bytes", cellDataType="number"),
                    _col("sha256", "sha256"),
                ],
            }
        },
    },
    "import_duplicates": {
        "name": "Import Duplicates",
        "description": "Exact duplicate files and records already published. "
        "Nothing is deleted automatically.",
        "type": "table",
        "endpoint": "w/duplicates",
        "gridData": {"w": 20, "h": 9},
        "refetchInterval": 15000,
        "params": [],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("upload_id", "Upload"),
                    _col("kind", "Kind"),
                    _col("detail", "Detail", width=280),
                    _col("count", "Records", cellDataType="number"),
                ],
            }
        },
    },
    # Advisor widgets over accepted Fidelity history (#1495, AC-04). They
    # show aggregates and upcoming events, not source rows, so the AI
    # sidebar may read them (#1489).
    "pm_pf_income": {
        "name": "Income (dividends and interest)",
        "description": "Monthly dividend, interest and capital-gain-distribution "
        "income from imported Fidelity account history, by account type (or "
        "account). Months outside the imported history are gaps (unknown), "
        "not zero.",
        "category": "Portfolio Manager",
        "subCategory": "Performance & Attribution",
        "type": "chart",
        "endpoint": "advisor/income/monthly",
        "gridData": {"w": 20, "h": 10},
        "params": [OWNER_PARAM, ACCOUNT_PARAM, AS_OF_PARAM, GROUP_BY_PARAM],
    },
    "adv_plan_vesting": {
        "name": "Vesting Schedule",
        "description": "Upcoming RSU vests and ESPP purchases from the imported "
        "stock-plan export: date, shares and value estimated at the last close "
        "(from the newest positions snapshot). Unknown shares or prices stay "
        "blank with a status.",
        "category": "Personal Financial Advisor",
        "subCategory": "Plans & Goals",
        "type": "table",
        "endpoint": "advisor/equity_comp/vesting",
        "gridData": {"w": 16, "h": 8},
        "params": [OWNER_PARAM, ACCOUNT_PARAM, AS_OF_PARAM],
        "data": {
            "table": {
                "showAll": True,
                "columnsDefs": [
                    _col("event_date", "Date"),
                    _col("event", "Event"),
                    _col("plan", "Plan"),
                    _col("symbol", "Symbol"),
                    _col("shares", "Shares", cellDataType="number"),
                    _col("last_close", "Last close", cellDataType="number"),
                    _col("price_date", "Price date"),
                    _col("est_value", "Est. value (USD)", cellDataType="number"),
                    _col("value_status", "Value"),
                    _col("status", "Status", width=220),
                    _col("account", "Account"),
                ],
            }
        },
    },
}


def widgets_manifest() -> dict[str, Any]:
    """widgets.json for this backend (no private values)."""
    from .evidence_widgets import EVIDENCE_WIDGETS  # noqa: PLC0415

    out = {}
    for wid, spec in {**WIDGETS, **INTAKE_WIDGETS, **EVIDENCE_WIDGETS}.items():
        entry = dict(
            spec,
            category=spec.get("category", CATEGORY),
            subCategory=spec.get("subCategory", "Import"),
            source="import-wizard",
        )
        out[wid] = entry
    # Advisor reports (#1516, part a): report list and input manifest.
    out.update(
        {
            wid: dict(spec, source="import-wizard")
            for wid, spec in REPORT_WIDGETS.items()
        }
    )
    # Owner configuration readouts (#1493): Portfolio Manager widgets.
    out.update(config_widget_entries())
    # Bucket rollup views (#1500, AC-09): Portfolio Manager widgets.
    out.update(pm_widget_entries())
    # Tax lots and harvesting (#1506): Portfolio Manager widgets.
    tax = tax_widget_entries(
        [OWNER_PARAM, ACCOUNT_PARAM, AS_OF_PARAM, HOUSEHOLD_PARAM, GROUP_BY_PARAM]
    )
    out.update({wid: dict(spec, source="import-wizard") for wid, spec in tax.items()})
    # Tax year status, estimate and contributions (#1505): advisor widgets.
    year = tax_year_entries([OWNER_PARAM, ACCOUNT_PARAM, AS_OF_PARAM, HOUSEHOLD_PARAM])
    out.update({wid: dict(spec, source="import-wizard") for wid, spec in year.items()})
    return out


def apps_manifest() -> list[dict[str, Any]]:
    """Return no apps: the wizard lives in the advisor app (#1487, #1488).

    The Personal Financial Advisor app's Documents & Review tab places these
    widgets (deploy/docker/advisor-demo, apps.py), linked by its own "Upload"
    group, so this backend no longer serves a separate "Document Import" app.
    """
    return []


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

STATE_TONE = {
    "queued": "info",
    "running": "info",
    "blocked": "warn",
    "failed": "bad",
    "rejected": "bad",
    "completed": "ok",
}
STEP_LABELS = {
    "choose": "Choose",
    "upload": "Upload",
    "validate": "Validate",
    "hash": "Hash & duplicates",
    "extract": "Extract",
    "preview": "Preview",
    "accept": "Accept",
}
STATE_TEXT = {
    "queued": "Queued: waiting to be validated",
    "running": "Running: validating and extracting",
    "blocked": "Waiting for your review",
    "failed": "Failed: moved to quarantine",
    "rejected": "Rejected: moved to quarantine",
    "completed": "Completed: published with a receipt",
}

_CSS = """
<style>
.iw{font:13px/1.45 system-ui,sans-serif;color:inherit;padding:2px 4px}
.iw h3{font-size:14px;margin:0 0 8px}
.iw .kpis{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.iw .kpi{flex:1 1 90px;border:1px solid rgba(127,127,127,.35);border-radius:8px;padding:6px 8px}
.iw .kpi b{display:block;font-size:18px}
.iw .kpi span{font-size:11px;opacity:.75}
.iw ol.steps{list-style:none;display:flex;gap:4px;padding:0;margin:8px 0;flex-wrap:wrap}
.iw ol.steps li{flex:1 1 70px;text-align:center;font-size:11px;padding:6px 2px;border-radius:6px;
 border:1px solid rgba(127,127,127,.35);opacity:.6}
.iw ol.steps li.done{background:rgba(46,160,67,.18);border-color:rgba(46,160,67,.6);opacity:1}
.iw ol.steps li.active{background:rgba(56,132,255,.18);border-color:rgba(56,132,255,.8);opacity:1;font-weight:600}
.iw ol.steps li.blocked{background:rgba(212,160,23,.2);border-color:rgba(212,160,23,.8);opacity:1;font-weight:600}
.iw ol.steps li.failed{background:rgba(220,60,60,.18);border-color:rgba(220,60,60,.8);opacity:1;font-weight:600}
.iw .chip{display:inline-block;padding:1px 8px;border-radius:10px;font-size:11px;font-weight:600}
.iw .ok{background:rgba(46,160,67,.2)} .iw .warn{background:rgba(212,160,23,.25)}
.iw .bad{background:rgba(220,60,60,.22)} .iw .info{background:rgba(56,132,255,.2)}
.iw table{border-collapse:collapse;width:100%;font-size:12px}
.iw td,.iw th{border-bottom:1px solid rgba(127,127,127,.25);padding:3px 4px;text-align:left}
.iw .note{font-size:11px;opacity:.75;margin-top:8px}
.iw ul.msgs{margin:4px 0 0 16px;padding:0}
</style>
"""


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _step_classes(state: dict[str, Any] | None) -> list[str]:
    if state is None:
        return ["active"] + [""] * (len(STEPS) - 1)
    current = state.get("step", "upload")
    idx = STEPS.index(current) if current in STEPS else 1
    status = state.get("state", "queued")
    out = []
    for i, _ in enumerate(STEPS):
        if status == "completed" or i < idx:
            out.append("done")
        elif i == idx:
            out.append(
                {"failed": "failed", "rejected": "failed", "blocked": "blocked"}.get(
                    status, "active"
                )
            )
        else:
            out.append("")
    return out


def render_wizard(states: list[dict[str, Any]], selected: dict[str, Any] | None) -> str:
    """Step tracker, KPIs and recent uploads (counts and states only)."""
    count = {k: sum(1 for s in states if s["state"] == k) for k in STATE_TONE}
    dup = sum(
        1 for s in states if s.get("exact_duplicate") or s["counts"].get("duplicates")
    )
    kpis = [
        ("Waiting for review", count["blocked"]),
        ("Queued / running", count["queued"] + count["running"]),
        ("Quarantined", count["failed"] + count["rejected"]),
        ("With duplicates", dup),
        ("Completed", count["completed"]),
    ]
    parts = [_CSS, '<div class="iw">', "<h3>Document import</h3>", '<div class="kpis">']
    parts += [f'<div class="kpi"><b>{v}</b><span>{_e(k)}</span></div>' for k, v in kpis]
    parts.append("</div>")
    steps = "".join(
        f'<li class="{c}">{i + 1}. {_e(STEP_LABELS[s])}</li>'
        for i, (s, c) in enumerate(zip(STEPS, _step_classes(selected)))
    )
    parts.append(f'<ol class="steps">{steps}</ol>')
    if selected is None:
        parts.append(
            "<p>No upload selected. Use <b>Open Form</b> above: choose the "
            "institution and document type, the owner (and an account label for "
            "bank files), pick the file and press <b>Upload and validate</b>.</p>"
        )
    else:
        tone = STATE_TONE.get(selected["state"], "info")
        doc = DOC_TYPES[selected["institution"]][selected["doc_type"]]
        parts.append(
            f'<p><span class="chip {tone}">{_e(selected["state"])}</span> '
            f'<b>{_e(selected["upload_id"])}</b> · '
            f'{_e(INSTITUTION_LABELS[selected["institution"]])} {_e(doc)}<br>'
            f'{_e(STATE_TEXT.get(selected["state"], ""))}</p>'
        )
        facts = [
            ("sha256", (selected.get("sha256") or "pending")[:16] + "…"),
            ("size", f'{selected["size"]} bytes'),
        ]
        facts += [
            (k.replace("_", " "), v) for k, v in selected.get("counts", {}).items()
        ]
        if selected.get("reason"):
            facts.append(("reason", selected["reason"]))
        if selected.get("receipt_id"):
            facts.append(("receipt", selected["receipt_id"][:16] + "…"))
        parts.append(
            "<table>"
            + "".join(f"<tr><th>{_e(k)}</th><td>{_e(v)}</td></tr>" for k, v in facts)
            + "</table>"
        )
        if selected.get("messages"):
            parts.append(
                '<ul class="msgs">'
                + "".join(f"<li>{_e(m)}</li>" for m in selected["messages"])
                + "</ul>"
            )
        if selected["state"] == "blocked":
            parts.append(
                '<p class="note">Review the rows in <b>Import Preview</b>, then use '
                "its <b>Open Form</b> to accept or reject.</p>"
            )
    recent = states[:8]
    if recent:
        rows = "".join(
            f'<tr><td>{_e(s["upload_id"])}</td>'
            f'<td>{_e(INSTITUTION_LABELS[s["institution"]])} · {_e(s["doc_type"])}</td>'
            f'<td><span class="chip {STATE_TONE.get(s["state"], "info")}">'
            f'{_e(s["state"])}</span></td><td>{_e(STEP_LABELS.get(s["step"], s["step"]))}</td></tr>'
            for s in recent
        )
        parts.append(
            '<h3 style="margin-top:10px">Recent uploads</h3><table><tr><th>Upload</th>'
            f"<th>Document</th><th>State</th><th>Step</th></tr>{rows}</table>"
        )
    parts.append(
        '<p class="note">Raw files stay on the data host and are read only by the '
        "importers. The AI sidebar sees this status and accepted receipts, not the "
        "file contents.</p></div>"
    )
    return "".join(parts)


def _staged_summary(values: dict[str, Any], table: str = "") -> tuple[str, Any]:
    if table in HISTORY_TABLES:
        return history_summary(table, values)
    if "kind" in values and "payload" in values:  # owner configuration item
        return f'{values["kind"]} · {values["key"]}', None
    if "symbol" in values:
        text = (
            f'{values["account_name"]} · {values["symbol"]} · qty {values["quantity"]}'
            + (f' · acquired {values["acquired"]}' if values.get("acquired") else "")
            + f' · as of {str(values["snapshot_date"])[:10]}'
        )
        return text, values["current_value"]
    text = (
        f'{values["account_name"]} · {values["posted_date"]} · '
        f'{values["description"] or values["payee"]}'
    )
    return text, float(values["amount"])


def preview_rows(state: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Preview table rows: source row beside the staged record and its flags."""
    if state is None:
        return []
    if not state.get("records"):
        return [
            {
                "line": 0,
                "source": f'({state.get("kind", state["ext"])} file)',
                "staged": STATE_TEXT.get(state["state"], state["state"]),
                "value": None,
                "flags": state.get("reason", "")
                or "; ".join(state.get("messages", [])),
            }
        ]
    rows = []
    for rec in state["records"]:
        staged, value = _staged_summary(rec["values"], rec.get("table", ""))
        rows.append(
            {
                "line": rec["line"],
                "source": " | ".join(rec["source"]),
                "staged": staged,
                "value": value,
                "flags": "; ".join(f"{k}: {t}" for k, t in rec["flags"]) or "ok",
            }
        )
    return rows


def history_rows(receipts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Receipt rows (no owner names, no file contents)."""
    rows = []
    for r in receipts:
        tables = r.get("tables", {})
        facts = [tables.get(t, {}) for t in FACT_TABLES]
        published = sum(t.get("inserted", 0) for t in facts)
        skipped = sum(t.get("skipped_duplicate", 0) for t in facts)
        period = r.get("period") or {}
        rows.append(
            {
                "accepted_at": r.get("accepted_at", ""),
                "document": f'{INSTITUTION_LABELS.get(r.get("institution"), "?")} · '
                f'{r.get("doc_type", "")}',
                "period": (
                    f'{period.get("start", "")} – {period.get("end", "")}'
                    if period
                    else ""
                ),
                "published": published,
                "skipped": skipped,
                "target": r.get("target", ""),
                "importer": f'{r.get("importer", "")} {r.get("importer_version", "")}',
                "file_sha256": r.get("file_sha256", "")[:16] + "…",
                "receipt_id": r.get("receipt_id", "")[:16] + "…",
            }
        )
    return rows


def quarantine_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Quarantine rows (reasons never contain file content)."""
    return [
        {
            "at": q.get("at", ""),
            "upload_id": q.get("upload_id", ""),
            "step": q.get("step", ""),
            "reason": q.get("reason", ""),
            "ext": q.get("ext", ""),
            "size": q.get("size", 0),
            "sha256": (q.get("sha256") or "")[:16] + ("…" if q.get("sha256") else ""),
        }
        for q in items
    ]


def duplicate_rows(states: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Exact-duplicate files and records already published."""
    rows = []
    for s in states:
        if s.get("exact_duplicate"):
            rows.append(
                {
                    "upload_id": s["upload_id"],
                    "kind": "exact file",
                    "detail": "same sha256 as "
                    + (", ".join(s.get("duplicate_of") or []) or "a kept original"),
                    "count": s["counts"].get("staged", 0),
                }
            )
        if s["counts"].get("duplicates"):
            rows.append(
                {
                    "upload_id": s["upload_id"],
                    "kind": "records",
                    "detail": "records already published or repeated in the file",
                    "count": s["counts"]["duplicates"],
                }
            )
    return rows
