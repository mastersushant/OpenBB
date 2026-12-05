"""Widget registry and shared helpers for the advisor UX demo."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import data, pdfs

Params = dict[str, str]
Renderer = Callable[[Params], Any]

CATEGORY = "Advisor Demo (synthetic)"
HIDDEN = "•••"

# --- parameter specs -----------------------------------------------------
PARAM_SPECS: dict[str, dict[str, Any]] = {
    "household_id": {
        "paramName": "household_id",
        "label": "Household",
        "type": "text",
        "value": data.DEFAULT_HOUSEHOLD,
        "description": "Household scope (synthetic). Shared across the app.",
        "options": [{"label": v, "value": k} for k, v in data.HOUSEHOLDS.items()],
    },
    "account_scope": {
        "paramName": "account_scope",
        "label": "Accounts",
        "type": "text",
        "value": "all",
        "description": "Approved-account scope. Shared across the app.",
        "options": [{"label": v, "value": k} for k, v in data.ACCOUNT_SCOPES.items()],
    },
    "as_of": {
        "paramName": "as_of",
        "label": "As of",
        "type": "date",
        "value": data.DEFAULT_AS_OF,
        "description": "Valuation date. Shared across the app.",
    },
    "scenario": {
        "paramName": "scenario",
        "label": "Scenario",
        "type": "text",
        "value": "baseline",
        "description": "Baseline uses reviewed facts only; others are hypothetical.",
        "options": [{"label": v, "value": k} for k, v in data.SCENARIOS.items()],
    },
    "hide_amounts": {
        "paramName": "hide_amounts",
        "label": "Amounts",
        "type": "text",
        "value": "show",
        "description": "Presentation-only masking of currency amounts (not authorization).",
        "options": [
            {"label": "Show amounts", "value": "show"},
            {"label": "Hide amounts", "value": "hide"},
        ],
    },
    "symbol": {
        "paramName": "symbol",
        "label": "Symbol",
        "type": "text",
        "value": "NVDA",
        "description": "Ticker for research and drill-through (synthetic data).",
        "options": [
            {"label": s, "value": s}
            for s in ("NVDA", "EXMP", "MSFT", "VTI", "JPM", "XOM", "JNJ")
        ],
    },
    "group_by": {
        "paramName": "group_by",
        "label": "Group by",
        "type": "text",
        "value": "goal",
        "description": "Portfolio Manager pivot: how buckets roll up (goal, "
        "strategy sleeve, account/tax bucket or tag). Set in the context header.",
        "options": [
            {"label": "Goal", "value": "goal"},
            {"label": "Strategy sleeve", "value": "sleeve"},
            {"label": "Account / tax bucket", "value": "account"},
            {"label": "Tag", "value": "tag"},
        ],
    },
    "pdf_anchor": {
        "paramName": "pdf_anchor",
        "label": "Evidence anchor",
        "type": "text",
        "value": pdfs.anchor(pdfs.DEFAULT_DOC, pdfs.FIELD_LINES[0][1]),
        "description": "Document, page and highlight box of the selected review "
        "field (set by clicking a field in Field Review).",
        "show": False,
    },
}

# Shared context (household, scope, as-of, scenario, amounts) is set once in
# the app's context header (deploy/docker/workspace-patches), never in a widget
# header: every widget declares the params hidden and the app's parameter
# groups link them to the header.
# Every widget served here is a synthetic placeholder for a view that has no
# real widget yet, except the chrome (the context & trust bar).
MOCK_TITLE = "MOCK — not built yet"
# Chrome is navigation or policy text, not data: the context & trust bar, the
# app links and the Trading Accounts / paper-only guards.
CHROME = {"adv_context_bar", "nav_apps", "nav_pf_pm", "ti_paper_guard", "pm_tr_guard"}
# Real stack-status widgets served by this backend (#1515 AC-24): read-only
# /ops/settings/* views of the deployed stack, so no MOCK title.
LIVE = {"adv_set_access", "adv_set_models", "adv_set_backup", "ops_feedback"}

CTX = ("household_id", "account_scope", "as_of", "scenario", "hide_amounts")
# Portfolio Manager widgets also honour the header's Group-by pivot.
CTX_PM = (*CTX, "group_by")
CTX_SYM = (*CTX, "symbol")


@dataclass
class Widget:
    """One demo widget: its manifest entry and its synthetic renderer."""

    id: str
    name: str
    type: str
    description: str
    w: int
    h: int
    render_fn: Renderer
    params: tuple[str, ...] = CTX
    sub_category: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def manifest(self) -> dict[str, Any]:
        """Return this widget's widgets.json entry."""
        entry: dict[str, Any] = {
            "name": (
                self.name if self.id in CHROME | LIVE else f"{MOCK_TITLE} · {self.name}"
            ),
            "description": self.description,
            "category": CATEGORY,
            "subCategory": self.sub_category,
            "type": self.type,
            "endpoint": f"w/{self.id}",
            "gridData": {"w": self.w, "h": self.h},
            "source": (
                "advisor-demo (stack status)"
                if self.id in LIVE
                else "advisor-demo (synthetic)"
            ),
            "params": [self._param(p) for p in self.params],
        }
        if self.type == "chart":
            entry["raw"] = False
        entry.update(self.extra)
        return entry

    def _param(self, name: str) -> dict[str, Any]:
        """Param spec; shared context is edited only in the context header."""
        spec = dict(PARAM_SPECS[name])
        if name in CTX_PM or self.id in CHROME:
            spec["show"] = False
        return spec

    def render(self, params: Params) -> Any:
        """Render with defaults filled in for missing params."""
        merged = {p: str(PARAM_SPECS[p]["value"]) for p in self.params}
        merged.update({k: v for k, v in params.items() if v not in (None, "")})
        result = self.render_fn(merged)
        pct_fields = [
            c["field"]
            for c in self.extra.get("data", {}).get("table", {}).get("columnsDefs", [])
            if c.get("formatterFn") == "percent"
        ]
        if pct_fields and isinstance(result, list):
            # Workspace's "percent" formatter appends % without scaling.
            for row in result:
                for fld in pct_fields:
                    if isinstance(row.get(fld), (int, float)):
                        row[fld] = round(row[fld] * 100, 2)
        return result


REGISTRY: dict[str, Widget] = {}

# Metric tiles wrap onto a second row when more than three cards share a
# widget (and at tablet widths), so they need room for two rows of label +
# value + delta; at h=5 the second row showed labels without values.
METRIC_MIN_H = 9


def widget(
    wid: str,
    name: str,
    wtype: str,
    w: int,
    h: int,
    *,
    desc: str,
    sub: str,
    params: tuple[str, ...] = CTX,
    columns: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> Callable[[Renderer], Renderer]:
    """Register a renderer as a widget."""

    def deco(fn: Renderer) -> Renderer:
        if wid in REGISTRY:
            raise ValueError(f"duplicate widget id {wid}")
        more = dict(extra or {})
        if columns is not None:
            more["data"] = {"table": {"showAll": True, "columnsDefs": columns}}
        height = max(h, METRIC_MIN_H) if wtype == "metric" else h
        REGISTRY[wid] = Widget(wid, name, wtype, desc, w, height, fn, params, sub, more)
        return fn

    return deco


# --- value helpers -------------------------------------------------------
def hidden(p: Params) -> bool:
    """Return True when the presentation-only hide-amounts toggle is on."""
    return p.get("hide_amounts") == "hide"


def money(value: float | None, p: Params, digits: int = 0) -> str:
    """Format a currency amount; distinguishes unknown (None) from zero."""
    if value is None:
        return "unknown"
    if hidden(p):
        return HIDDEN
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.{digits}f}"


def amt(value: float | None, p: Params) -> float | str | None:
    """Numeric cell value, or the hidden marker."""
    if value is None:
        return None
    return HIDDEN if hidden(p) else round(value, 2)


def col(field_: str, header: str, kind: str = "text", **kw: Any) -> dict[str, Any]:
    """AG Grid column definition."""
    spec: dict[str, Any] = {"field": field_, "headerName": header}
    if kind == "money":
        spec.update({"cellDataType": "number", "formatterFn": "int"})
    elif kind == "num":
        spec.update({"cellDataType": "number"})
    elif kind == "pct":
        spec.update({"cellDataType": "number", "formatterFn": "percent"})
    elif kind == "date":
        spec.update({"cellDataType": "date"})
    else:
        spec.update({"cellDataType": "text"})
    spec.update(kw)
    return spec


def household_name(p: Params) -> str:
    """Display name of the selected household."""
    return data.HOUSEHOLDS.get(p.get("household_id", ""), "Unknown household")


def sparse(p: Params) -> bool:
    """Return True for the sparse household (shows empty/unknown states)."""
    return p.get("household_id") == "demo-single"


def scale(p: Params) -> float:
    """Scope multiplier so switching account scope visibly changes numbers."""
    return {"all": 1.0, "taxable": 0.52, "retirement": 0.71, "cash": 0.06}.get(
        p.get("account_scope", "all"), 1.0
    )


PALETTE = ["#2a6fdb", "#e07b39", "#3aa676", "#8a5cd1", "#c94f6d", "#7d8b99", "#d1a93a"]


def figure(traces: list[dict[str, Any]], title: str, **layout: Any) -> dict[str, Any]:
    """Build Plotly figure JSON with a neutral, readable layout."""
    base: dict[str, Any] = {
        "title": {"text": title, "font": {"size": 13}},
        "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
        "legend": {"orientation": "h", "y": -0.2},
        "paper_bgcolor": "rgba(0,0,0,0)",
        "plot_bgcolor": "rgba(0,0,0,0)",
        "colorway": PALETTE,
        "annotations": [
            {
                "text": "synthetic demo",
                "xref": "paper",
                "yref": "paper",
                "x": 1,
                "y": 1.08,
                "showarrow": False,
                "font": {"size": 10, "color": "#7d8b99"},
            }
        ],
    }
    base.update(layout)
    return {"data": traces, "layout": base}


def metric(label: str, value: Any, delta: Any = None) -> dict[str, Any]:
    """One metric card."""
    card: dict[str, Any] = {"label": label, "value": value}
    if delta is not None:
        card["delta"] = delta
    return card
