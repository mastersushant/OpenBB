"""Advisor sidebar agent over the FULL view context (#1489).

``ADVISOR_AGENT_MODE=live`` (the default) answers with a real model through the
owner's LiteLLM proxy (``llm.py``); there is no other hosted fallback, so a
proxy failure shows an error, never canned text. ``ADVISOR_AGENT_MODE=mock``
keeps the canned answers for tests and offline demos, clearly labelled
"DEMO (mock) assistant".

Workspace POSTs a QueryRequest (openbb-ai shape) to ``/v1/query`` and reads
Server-Sent Events back. The owner decided the assistant sees everything the
user sees, so the agent uses Workspace's native widget-data mechanism:

1. First round (last message is the human question): the agent reads the
   current app, tab and every widget in view (all params, current values) and
   emits ``copilotFunctionCall`` ``get_widget_data`` for those widgets. The
   view summary rides along in ``extra_state``; Workspace drops the tool round
   from the follow-up when ``extra_state`` is empty, and it does not resend
   ``workspace_state`` on follow-ups.
2. Second round (last message is the ``tool`` result): Workspace sends back
   each widget's data, values included. The agent answers from it and echoes
   exactly what it received in the "Context sent to assistant" block.

Privacy note: because the full data reaches the agent, the real model route
must be local or explicitly approved by the owner, with no hosted fallback for
private data. The owner approved the LiteLLM proxy route only.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterator
from typing import Any

from . import data, llm, prompts
from .registry import PARAM_SPECS
from .safe_markdown import MarkdownSanitizer
from .widgets import REGISTRY

AGENT_ID = "advisor_demo_agent"
WIDGET_DATA_FUNCTIONS = ("get_widget_data", "get_extra_widget_data")
# Widgets the agent never requests, even when in view: the import preview shows
# source rows from an uploaded file (it also sets disableRetrievalForCopilot).
# The agent sees the wizard's state, history and receipts instead (#1488).
NO_RETRIEVAL = frozenset({"import_preview", "adv_doc_evidence"})
SHARED_KEYS = (
    "household_id",
    "account_scope",
    "as_of",
    "scenario",
    "symbol",
    "group_by",
)
CONTEXT_BAR = "adv_context_bar"
MOCK_BANNER = "**DEMO (mock) assistant**: canned answer, no AI model was called.\n\n"


def agent_mode() -> str:
    """``mock`` only when explicitly set; anything else is the live model."""
    mode = os.environ.get("ADVISOR_AGENT_MODE", "").strip().lower()
    return "mock" if mode == "mock" else "live"


def agents_manifest() -> dict[str, Any]:
    """Return the ``agents.json`` descriptor (names the mock mode loudly)."""
    if agent_mode() == "mock":
        name = "Advisor Assistant (DEMO mock)"
        description = (
            "DEMO (mock) assistant: canned text and citations over the current "
            "app, tab and widget data. It never calls a language model."
        )
    else:
        name = "Advisor Assistant"
        description = (
            "Read-only advisor assistant. It receives the current app, tab, "
            "context header and the full data of every widget in view, answers "
            "with the owner's LiteLLM model and cites the widgets it used. "
            "Placeholder widgets are labelled MOCK."
        )
    return {
        AGENT_ID: {
            "name": name,
            "description": description,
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
    """Every param of a widget with its current (else default) value."""
    out: dict[str, Any] = {}
    for param in widget.get("params") or []:
        name = param.get("name")
        if not name:
            continue
        value = param.get("current_value")
        if value is None:
            value = param.get("default_value")
        out[name] = value
    return out


def header_context(
    primary: list[dict[str, Any]],
    in_view: list[dict[str, Any]],
    everything: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return the context header's current values (the single shared source).

    The header writes the app's linked parameter groups; the context bar (on
    every tab, carrying every header param) and the other mocks served here
    are the widgets linked to those groups. Real widgets from other backends
    are never read for shared context: their params may be stale defaults
    (a ticker param still on its own default, a widget on a hidden tab).
    The rendered context bar comes first, then other linked mocks in view.
    """

    def rank(widget: dict[str, Any]) -> int | None:
        wid = widget.get("widget_id")
        if wid not in REGISTRY:
            return None
        bar = wid == CONTEXT_BAR
        if widget in in_view:
            return 0 if bar else 2
        if widget in primary:
            return 1 if bar else 3
        return 4 if bar else 5

    ranked = sorted(
        (r, i, w)
        for i, w in enumerate(primary + in_view + everything)
        if (r := rank(w)) is not None
    )
    shared: dict[str, Any] = {}
    for _rank, _i, widget in ranked:
        for key in SHARED_KEYS:
            if key not in shared and widget["params"].get(key) not in (None, ""):
                shared[key] = widget["params"][key]
    for key in SHARED_KEYS:
        # Group-by exists only in Portfolio Manager; never invent it elsewhere.
        if key != "group_by":
            shared.setdefault(key, PARAM_SPECS[key]["value"])
    return shared


def view_context(request: dict[str, Any]) -> dict[str, Any]:
    """Summarise the app, tab, shared context and widgets in view."""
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

    shared = header_context(primary_b, in_view, secondary_b)
    # Fetch every requested widget on the header's values, so a real widget
    # with a stale param (e.g. a ticker still on its default) cannot disagree.
    for widget in primary_b + secondary_b:
        for key, value in shared.items():
            if key in widget["params"]:
                widget["params"][key] = value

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


def _code_block(text: str, lang: str = "json") -> str:
    """Fence ``text`` so that no backtick run inside it can close the block."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text}\n{fence}\n"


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


def _targets(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Widgets whose data the agent asks for: explicit selection, else the tab.

    A selection is exclusive: the tab's other widgets (which may hold real
    account data) are not fetched when the user picked widgets for the chat.
    """
    seen: set[str] = set()
    out = []
    for widget in ctx["primary_widgets"] or ctx["widgets_in_view"]:
        key = widget["uuid"] or str(widget["widget_id"])
        if key in seen or not widget.get("widget_id") or not widget.get("origin"):
            continue
        if widget["widget_id"] in NO_RETRIEVAL:
            continue
        seen.add(key)
        out.append(widget)
    return out


def _function_call(ctx: dict[str, Any], question: str) -> dict[str, Any]:
    targets = _targets(ctx)
    return {
        "function": "get_widget_data",
        "input_arguments": {
            "data_sources": [
                {
                    "widget_uuid": w["uuid"] or None,
                    "origin": w["origin"],
                    "id": w["widget_id"],
                    "input_args": w["params"],
                }
                for w in targets
            ]
        },
        # Non-empty extra_state keeps the tool round in the follow-up request
        # and carries the view summary (workspace_state is not resent).
        "extra_state": {
            "advisor_view": {
                "app": ctx["app"],
                "tab": ctx["tab"],
                "shared_context": ctx["shared_context"],
                "widgets": targets,
                "question": question,
            }
        },
    }


def _decode(content: Any) -> Any:
    """Parse JSON widget content where possible; keep text verbatim otherwise."""
    if isinstance(content, str):
        try:
            return json.loads(content)
        except ValueError:
            return content
    return content


def _received(tool_message: dict[str, Any]) -> list[dict[str, Any]]:
    """Pair each requested widget with the data Workspace returned for it."""
    view = (tool_message.get("extra_state") or {}).get("advisor_view") or {}
    sources = (tool_message.get("input_arguments") or {}).get("data_sources") or []
    widgets = {
        (w.get("uuid") or w.get("widget_id")): w for w in view.get("widgets") or []
    }
    out = []
    for i, raw in enumerate(tool_message.get("data") or []):
        source = sources[i] if i < len(sources) else {}
        meta = widgets.get(source.get("widget_uuid") or source.get("id")) or {}
        result = raw if isinstance(raw, dict) else {"content": raw}
        if "items" in result:
            values = [
                _decode(item.get("content", item.get("url")))
                for item in result["items"] or []
            ]
            payload: Any = values[0] if len(values) == 1 else values
        else:
            payload = {
                "error": result.get("error_type"),
                "detail": result.get("content"),
            }
        out.append(
            {
                "widget_id": source.get("id") or meta.get("widget_id"),
                "name": meta.get("name"),
                "uuid": source.get("widget_uuid") or meta.get("uuid") or "",
                "origin": source.get("origin") or meta.get("origin"),
                "params": source.get("input_args") or meta.get("params") or {},
                "data": payload,
            }
        )
    return out


def _find_metric(received: list[dict[str, Any]], label_part: str) -> str | None:
    for widget in received:
        rows = widget["data"] if isinstance(widget["data"], list) else []
        for row in rows:
            if (
                isinstance(row, dict)
                and label_part.lower() in str(row.get("label", "")).lower()
            ):
                return str(row.get("value"))
    return None


def _canned_answer(
    view: dict[str, Any], received: list[dict[str, Any]], question: str
) -> list[str]:
    shared = view.get("shared_context") or {}
    household_id = shared.get("household_id", data.DEFAULT_HOUSEHOLD)
    household = data.HOUSEHOLDS.get(household_id, household_id)
    scenario = data.SCENARIOS.get(shared.get("scenario"), shared.get("scenario"))
    names = ", ".join(f"`{w['widget_id']}`" for w in received[:8]) or "none"
    lines = [
        f"You're on **{view.get('app')} > {view.get('tab')}** for Household: "
        f"**{household}**, as of **{shared.get('as_of')}** (scope: "
        f"{shared.get('account_scope')}, scenario: {scenario}, symbol: "
        f"{shared.get('symbol')}).\n\n",
        f"I received the full data of {len(received)} widgets: {names}.\n\n",
    ]
    q = question.lower()
    if "concentrat" in q or "hhi" in q or "risk" in q:
        hhi = _find_metric(received, "HHI")
        top = _find_metric(received, "largest")
        lines.append(
            "Demo answer, read from the widget values I was sent: "
            f"HHI **{hhi or 'not in view'}**, largest position **{top or 'not in view'}**. "
            "Check the EXMP tax lots before any sale: 2 lots are missing basis.\n\n"
        )
    elif "net worth" in q or "changed" in q:
        net = _find_metric(received, "Net worth")
        lines.append(
            f"Demo answer: reconciled net worth in view is **{net or 'not in view'}** "
            "(value taken from the Household KPIs widget data I received).\n\n"
        )
    elif "tax" in q:
        lines.append(
            "Demo answer: the 2026 estimate is a bounded range, not a filing-ready "
            "figure. Two inputs are missing (HSA statement, RSU vest basis), so the "
            "estimate is marked incomplete.\n\n"
        )
    elif "drift" in q or "bucket" in q or "rebalanc" in q:
        lines.append(
            "Demo answer: buckets are grouped by "
            f"**{shared.get('group_by', 'goal')}**; the Drift Alerts widget lists "
            "the groups outside their ±5 pp band. Rebalancing is a preview only.\n\n"
        )
    elif "paper" in q or "signal" in q or "regime" in q or "ibkr" in q:
        lines.append(
            "Demo answer: trading here is PAPER only. Batches need your approval, "
            "and the live IBKR account is a read-only mirror; I cannot place, "
            "modify or cancel orders.\n\n"
        )
    else:
        lines.append(
            "Demo answer: this is a canned response. The real assistant answers from "
            "the values below, cites each number back to its widget and says what is "
            "missing or stale.\n\n"
        )
    sent = {
        "app": view.get("app"),
        "tab": view.get("tab"),
        "shared_context": shared,
        "widgets": received,
    }
    lines.append(
        "**Context sent to assistant** (exactly what Workspace sent, values "
        "included):\n\n" + _code_block(json.dumps(sent, indent=1, default=str)) + "\n"
    )
    tab_prompts = prompts.prompts_for(view.get("app"), view.get("tab"))
    lines.append(
        "**Questions for this tab:** "
        + " · ".join(f"_{p}_" for p in tab_prompts)
        + "\n\n"
    )
    lines.append(
        "Model route: a real model must be local or owner-approved; there is no "
        "hosted fallback for private data. Read-only actions I could take: open a "
        "cited widget, open the evidence page, compare scenarios, draft a report "
        "preview. I cannot approve, export, trade or change settings."
    )
    return lines


def _suggestions(view: dict[str, Any]) -> str:
    """Suggest the current tab's prompts (every tab of every app has some)."""
    return _sse(
        "copilotPromptSuggestions",
        {"suggestions": prompts.prompts_for(view.get("app"), view.get("tab"))},
    )


def _answer(tool_message: dict[str, Any], request: dict[str, Any]) -> Iterator[str]:
    if agent_mode() != "mock":
        yield from _live_answer(tool_message, request)
        return
    view = (tool_message.get("extra_state") or {}).get("advisor_view") or {}
    received = _received(tool_message)
    question = view.get("question") or _last_human_text(request)
    yield _sse(
        "copilotStatusUpdate",
        {
            "eventType": "INFO",
            "message": f"DEMO (mock) assistant: received data for {len(received)} "
            "widgets (no LLM call)",
            "group": "reasoning",
        },
    )
    yield _sse("copilotMessageChunk", {"delta": MOCK_BANNER})
    for chunk in _canned_answer(view, received, question):
        yield _sse("copilotMessageChunk", {"delta": chunk})
    if received:
        yield _sse(
            "copilotCitationCollection",
            {"citations": [_citation(w) for w in received[:5]]},
        )
    yield _suggestions(view)


def _error_frames(message: str) -> Iterator[str]:
    """Show a clear failure in the sidebar; never canned text as an answer."""
    text = f"The AI assistant is unavailable: {message}. No answer was generated."
    yield _sse(
        "copilotStatusUpdate",
        {"eventType": "ERROR", "message": text, "group": "reasoning"},
    )
    yield _sse("copilotMessageChunk", {"delta": f"**Error:** {text}"})


def _live_citations(
    order: list[str], by_id: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Workspace citation objects for the validated ids, numbered as cited."""
    citations = []
    for i, wid in enumerate(order, start=1):
        cite = _citation(by_id[wid])
        cite["details"] = [{"cited_as": f"[{i}]", **(by_id[wid].get("params") or {})}]
        citations.append(cite)
    return citations


def _live_answer(
    tool_message: dict[str, Any], request: dict[str, Any]
) -> Iterator[str]:
    """Stream a real model answer through the LiteLLM proxy (no fallback)."""
    view = (tool_message.get("extra_state") or {}).get("advisor_view") or {}
    received = _received(tool_message)
    question = _last_human_text(request) or view.get("question") or ""
    cfg = llm.load_config()
    context = llm.build_context(view, received, NO_RETRIEVAL, cfg)
    messages = llm.build_messages(context, question, request.get("messages") or [])
    by_id: dict[str, dict[str, Any]] = {}
    for widget in received:
        wid = str(widget.get("widget_id") or "")
        if wid and wid not in NO_RETRIEVAL:
            by_id.setdefault(wid, widget)
    n_mock = sum(1 for w in context["widgets"] if w["status"] == "MOCK")
    yield _sse(
        "copilotStatusUpdate",
        {
            "eventType": "INFO",
            "message": f"Asking {cfg.model} with data from "
            f"{len(context['widgets'])} widgets ({n_mock} MOCK)",
            "group": "reasoning",
        },
    )
    rewriter = llm.CitationRewriter(list(by_id))
    # PR #1491 F3: no images, raw HTML or off-site links from the model.
    sanitizer = MarkdownSanitizer()
    stats = llm.CallStats(model=cfg.model)
    failure = ""
    try:
        for delta in llm.stream_chat(messages, cfg, stats):
            text = sanitizer.feed(rewriter.feed(delta))
            if text:
                yield _sse("copilotMessageChunk", {"delta": text})
    except llm.LLMError as exc:
        failure = llm.redact(str(exc), cfg.api_key)
    stats.log()
    tail = sanitizer.feed(rewriter.flush()) + sanitizer.flush()
    if tail:
        yield _sse("copilotMessageChunk", {"delta": tail})
    if failure:
        yield from _error_frames(failure)
        return
    notes = []
    if rewriter.invalid:
        notes.append(
            f"{rewriter.invalid} citation(s) to widgets that were not in the "
            "context were removed."
        )
    if any("truncated" in w for w in context["widgets"]):
        notes.append("Some widget data was truncated to fit the model's budget.")
    footer = "\n\n" + " ".join(f"_{n}_" for n in notes) if notes else ""
    footer += (
        "\n\n**Context sent to assistant** (as sent to the model):\n\n"
        + _code_block(json.dumps(context, indent=1, default=str))
    )
    yield _sse("copilotMessageChunk", {"delta": footer})
    if rewriter.order:
        yield _sse(
            "copilotCitationCollection",
            {"citations": _live_citations(rewriter.order, by_id)},
        )
    yield _suggestions(view)


def stream_answer(request: dict[str, Any]) -> Iterator[str]:
    """Yield SSE frames for one query (request data, then answer)."""
    messages = request.get("messages") or []
    last = messages[-1] if messages else {}
    if last.get("role") == "tool" and last.get("function") in WIDGET_DATA_FUNCTIONS:
        yield from _answer(last, request)
        return
    ctx = view_context(request)
    question = _last_human_text(request)
    call = _function_call(ctx, question)
    n = len(call["input_arguments"]["data_sources"])
    yield _sse(
        "copilotStatusUpdate",
        {
            "eventType": "INFO",
            "message": f"Requesting full data for {n} widgets on {ctx['tab']}",
            "group": "reasoning",
        },
    )
    if n:
        yield _sse("copilotFunctionCall", call)
        return
    empty = {"extra_state": call["extra_state"], "data": []}
    yield from _answer(empty, request)
