"""Mock advisor agent: canned, context-echo answers. It never calls an LLM.

Workspace POSTs a QueryRequest (openbb-ai shape) to ``/v1/query`` and reads
Server-Sent Events back. This module reduces that request to the *approved
context* (explicit IDs and parameter values only), then streams an answer that
echoes that context, cites the widgets it was given and proposes read-only
follow-ups. Widget data values are never requested from the client.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

from . import data

AGENT_ID = "advisor_demo_agent"

# Parameters the real agent would be allowed to receive. Anything else in a
# widget's params (free text, amounts) is dropped before it is echoed.
APPROVED_PARAMS = (
    "household_id",
    "account_scope",
    "as_of",
    "scenario",
    "symbol",
    "doc_id",
    "report_id",
    "view",
    "hide_amounts",
)


def agents_manifest() -> dict[str, Any]:
    """Return the ``agents.json`` descriptor."""
    return {
        AGENT_ID: {
            "name": "Advisor Assistant (demo)",
            "description": (
                "Mock assistant for the Personal Financial Advisor demo. It "
                "receives the current app, tab, shared context and the widget "
                "IDs in view, and answers with canned context-aware text and "
                "citations. It never calls a language model and never receives "
                "widget values."
            ),
            "image": "",
            "endpoints": {"query": "/v1/query"},
            "features": {
                "streaming": True,
                "widget-dashboard-select": True,
                "widget-dashboard-search": True,
                "file-upload": False,
                "mcp-tools": False,
            },
        }
    }


def _widget_params(widget: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for param in widget.get("params") or []:
        name = param.get("name")
        if name not in APPROVED_PARAMS:
            continue
        value = param.get("current_value")
        if value is None:
            value = param.get("default_value")
        out[name] = value
    return out


def approved_context(request: dict[str, Any]) -> dict[str, Any]:
    """Reduce a QueryRequest to the approved, ID-only context."""
    state = request.get("workspace_state") or {}
    dash = state.get("current_dashboard_info") or {}
    widgets = request.get("widgets") or {}
    primary = widgets.get("primary") or []
    secondary = widgets.get("secondary") or []
    current_tab = dash.get("current_tab_id") or ""
    tab_widget_uuids: set[str] = set()
    for tab in dash.get("tabs") or []:
        if tab.get("tab_id") == current_tab:
            tab_widget_uuids = {
                str(w.get("widget_uuid")) for w in tab.get("widgets") or []
            }

    def brief(widget: dict[str, Any]) -> dict[str, Any]:
        return {
            "widget_id": widget.get("widget_id"),
            "name": widget.get("name"),
            "uuid": str(widget.get("uuid") or ""),
            "origin": widget.get("origin"),
            "params": _widget_params(widget),
        }

    primary_b = [brief(w) for w in primary]
    secondary_b = [brief(w) for w in secondary]
    in_view = [
        w for w in secondary_b if not tab_widget_uuids or w["uuid"] in tab_widget_uuids
    ]

    shared: dict[str, Any] = {}
    for widget in primary_b + in_view + secondary_b:
        for key in ("household_id", "account_scope", "as_of", "scenario", "symbol"):
            if key not in shared and widget["params"].get(key) not in (None, ""):
                shared[key] = widget["params"][key]
    shared.setdefault("household_id", data.DEFAULT_HOUSEHOLD)
    shared.setdefault("as_of", data.DEFAULT_AS_OF)
    shared.setdefault("scenario", "baseline")
    shared.setdefault("account_scope", "all")

    tab_names = {
        str(t.get("tab_id")): t.get("tab_name") or t.get("tab_id")
        for t in dash.get("tabs") or []
    }
    tab = dash.get("current_tab_name") or tab_names.get(current_tab) or current_tab
    return {
        "app": dash.get("name") or "(unknown app)",
        "tab": tab or "(unknown tab)",
        "shared_context": shared,
        "primary_widgets": primary_b,
        "widgets_in_view": in_view,
        "dashboard_widget_count": len(secondary_b),
        "timezone": request.get("timezone", "UTC"),
    }


def _last_human_text(request: dict[str, Any]) -> str:
    for message in reversed(request.get("messages") or []):
        if message.get("role") == "human" and isinstance(message.get("content"), str):
            return message["content"]
    return ""


def _sse(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


def _citation(widget: dict[str, Any]) -> dict[str, Any]:
    source: dict[str, Any] = {
        "type": "widget",
        "origin": widget.get("origin"),
        "widget_id": widget.get("widget_id"),
        "name": widget.get("name"),
        "metadata": {"input_args": widget.get("params") or {}},
    }
    if widget.get("uuid"):
        source["uuid"] = widget["uuid"]
    return {
        "id": str(uuid.uuid4()),
        "source_info": source,
        "details": [{"cited_as": "demo evidence link", **(widget.get("params") or {})}],
    }


def _canned_answer(ctx: dict[str, Any], question: str) -> list[str]:
    shared = ctx["shared_context"]
    household = data.HOUSEHOLDS.get(shared["household_id"], shared["household_id"])
    scenario = data.SCENARIOS.get(shared["scenario"], shared["scenario"])
    focus = ctx["primary_widgets"] or ctx["widgets_in_view"]
    names = ", ".join(f"`{w['widget_id']}`" for w in focus[:6]) or "none"
    lines = [
        f"You're on **{ctx['app']} > {ctx['tab']}** for Household: **{household}**, "
        f"as of **{shared['as_of']}** (scope: {shared['account_scope']}, "
        f"scenario: {scenario}).\n\n",
        f"{len(ctx['widgets_in_view'])} widgets in view; "
        f"{len(ctx['primary_widgets'])} explicitly selected. Focus: {names}.\n\n",
    ]
    q = question.lower()
    if "concentration" in q or "hhi" in q or "risk" in q:
        values = {h[0]: h[3] * h[5] for h in data.HOLDINGS}
        total = sum(values.values())
        hhi = sum((v / total) ** 2 for v in values.values())
        top = max(values, key=values.__getitem__)
        lines.append(
            f"Demo answer: the synthetic book's HHI is {hhi:.3f}. The largest line is "
            f"{top} at {values[top] / total:.1%} (a diversified fund); the largest "
            f"single stock is EXMP (employer) at {values['EXMP'] / total:.1%}. "
            "Technology is 41% against a 35% soft limit. Check the EXMP tax lots before "
            "any sale: 2 lots are missing basis. (Canned text built from the demo "
            "server's own fixture, not from values sent by the browser.)\n\n"
        )
    elif "tax" in q:
        lines.append(
            "Demo answer: the 2026 estimate is a bounded range, not a filing-ready figure. "
            "Two inputs are missing (HSA statement, RSU vest basis), so the estimate is "
            "marked incomplete.\n\n"
        )
    else:
        lines.append(
            "Demo answer: this is a canned response. In the real assistant I would answer "
            "from reviewed facts only, cite each number back to its widget, report or "
            "evidence page, and say what is missing or stale.\n\n"
        )
    lines.append(
        "**Context sent to assistant** (IDs and approved parameters only, no values):\n\n"
        f"```json\n{json.dumps(_redacted_summary(ctx), indent=2)}\n```\n\n"
    )
    lines.append(
        "Read-only actions I could take: open a cited widget, open the evidence page, "
        "compare scenarios, draft a report preview. I cannot approve, export, trade or "
        "change settings."
    )
    return lines


def _redacted_summary(ctx: dict[str, Any]) -> dict[str, Any]:
    return {
        "app": ctx["app"],
        "tab": ctx["tab"],
        "shared_context": ctx["shared_context"],
        "widgets_in_view": [w["widget_id"] for w in ctx["widgets_in_view"]],
        "primary_widgets": [
            {"widget_id": w["widget_id"], "params": w["params"]}
            for w in ctx["primary_widgets"]
        ],
    }


def stream_answer(request: dict[str, Any]) -> Iterator[str]:
    """Yield SSE frames for one query."""
    ctx = approved_context(request)
    yield _sse(
        "copilotStatusUpdate",
        {
            "eventType": "INFO",
            "message": "Received approved context (no widget values, no LLM call)",
            "group": "reasoning",
            "details": [
                {
                    "app": ctx["app"],
                    "tab": ctx["tab"],
                    **{k: str(v) for k, v in ctx["shared_context"].items()},
                    "widgets_in_view": str(len(ctx["widgets_in_view"])),
                }
            ],
        },
    )
    for chunk in _canned_answer(ctx, _last_human_text(request)):
        yield _sse("copilotMessageChunk", {"delta": chunk})
    cited = (ctx["primary_widgets"] or ctx["widgets_in_view"])[:5]
    if cited:
        yield _sse(
            "copilotCitationCollection",
            {"citations": [_citation(w) for w in cited]},
        )
    yield _sse(
        "copilotPromptSuggestions",
        {
            "suggestions": [
                "What changed in net worth this month?",
                "How concentrated is the portfolio?",
                "What is missing for the 2026 tax estimate?",
            ]
        },
    )
