"""Portfolio Manager readouts of the owner configuration (#1493, AC-02).

Six widgets, served by the import-wizard backend (Document Import
connection) behind its bearer-token gate, under ``/pm/config/<view>``:

==================  ================  ==========================================
widget id           view              rows
==================  ================  ==========================================
``pm_pr_profiles``  ``profiles``      risk profiles: mix, drawdown, used by
``pm_pr_assign``    ``assign``        bucket -> profile -> model -> member role
``pm_pr_compare``   ``profiles_mix``  stacked bar of the profile mixes (chart)
``pm_pr_models``    ``models``        model portfolios and their weights
``pm_pr_people``    ``members``       household members (roles only)
``pm_bk_sleeves``   ``sleeves``       sleeves: mandate, model, rule, target
==================  ================  ==========================================

Every view honours ``as_of`` (the version in force at that date applies),
``group_by`` (the PM pivot) and ``household_id``. Every row carries
``config_version``, ``config_as_of`` and ``status``:

* ``ok``: from the version in force;
* ``stale``: that version is older than its ``review_every_days``;
* ``none configured``: the owner defined the kind as an empty list (a real
  zero);
* ``unknown``: no version is in force at that date, or the kind was never
  supplied (values are null, never 0);
* ``unavailable``: the store could not be read.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any

from . import config_store
from .owner_config import DIMENSIONS, role_label

LOG = logging.getLogger("portfolio_utils.import_wizard")

CATEGORY = "Portfolio Manager"
SUB = "Profiles & Models"

PARAMS = [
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
        "paramName": "as_of",
        "label": "As of",
        "type": "date",
        "value": "",
        "show": False,
        "description": "The configuration version in force at this date applies "
        "(empty: today).",
    },
    {
        "paramName": "group_by",
        "label": "Group by",
        "type": "text",
        "value": "goal",
        "show": False,
        "description": "Portfolio Manager pivot (goal, sleeve, account or tag).",
        "options": [{"label": d, "value": d} for d in DIMENSIONS],
    },
]

META_COLUMNS = ("config_version", "config_as_of", "status")


def _col(fld: str, header: str, **kw: Any) -> dict[str, Any]:
    return {"field": fld, "headerName": header, **kw}


def _pct(fld: str, header: str) -> dict[str, Any]:
    return _col(fld, header, cellDataType="number", formatterFn="percent")


_META_DEFS = [
    _col("config_version", "Config version", cellDataType="number", width=90),
    _col("config_as_of", "Config as of", width=110),
    _col("status", "Status", width=110),
]


def _table(
    name: str, desc: str, endpoint: str, w: int, h: int, cols: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "type": "table",
        "endpoint": endpoint,
        "gridData": {"w": w, "h": h},
        "params": PARAMS,
        "data": {"table": {"showAll": True, "columnsDefs": cols + _META_DEFS}},
    }


CONFIG_WIDGETS: dict[str, dict[str, Any]] = {
    "pm_pr_profiles": _table(
        "Risk Profiles",
        "Risk profiles from the owner configuration: equity/bonds/cash mix, "
        "drawdown tolerance and the buckets and goals that use each.",
        "pm/config/profiles",
        40,
        8,
        [
            _col("profile", "Profile"),
            _pct("equity", "Equity"),
            _pct("bonds", "Bonds"),
            _pct("cash", "Cash"),
            _pct("other", "Other"),
            _pct("max_dd", "Drawdown tolerance"),
            _col("used_by", "Used by", width=220),
        ],
    ),
    "pm_pr_assign": _table(
        "Bucket → Profile → Model",
        "Which profile, model portfolio and member role each bucket of the "
        "selected Group-by pivot uses (owner configuration).",
        "pm/config/assign",
        24,
        9,
        [
            _col("bucket", "Bucket"),
            _col("profile", "Profile"),
            _col("model", "Model"),
            _col("member", "Member role"),
        ],
    ),
    "pm_pr_compare": {
        "name": "Profile Mix Comparison",
        "description": "Equity / bonds / cash by risk profile (owner configuration).",
        "type": "chart",
        "endpoint": "pm/config/profiles_mix",
        "gridData": {"w": 16, "h": 9},
        "params": PARAMS,
    },
    "pm_pr_models": _table(
        "Model Portfolios",
        "Model portfolios and their constituent weights (owner configuration).",
        "pm/config/models",
        24,
        8,
        [
            _col("model", "Model"),
            _col("constituents", "Constituents (weight %)", width=260),
            _pct("weights_total", "Weights total"),
            _col("expense", "Expense ratio (%)", cellDataType="number"),
        ],
    ),
    "pm_pr_people": _table(
        "Household Members",
        "Household members by role only (never names), with their buckets "
        "in the selected pivot and how many accounts they own.",
        "pm/config/members",
        16,
        8,
        [
            _col("member", "Member"),
            _col("role", "Role"),
            _col("buckets", "Buckets"),
            _col("accounts", "Accounts", cellDataType="number"),
        ],
    ),
    "pm_bk_sleeves": _table(
        "Strategy Sleeves",
        "Strategy sleeves: mandate, model, rebalancing rule, band and target "
        "weight (owner configuration).",
        "pm/config/sleeves",
        40,
        8,
        [
            _col("sleeve", "Sleeve"),
            _col("mandate", "Mandate"),
            _col("model", "Model"),
            _col("rule", "Rebalance rule"),
            _col("band_pp", "Band (pp)", cellDataType="number"),
            _pct("target_pct", "Target weight"),
        ],
    ),
}

# View -> (kinds it needs, data columns).
VIEW_COLUMNS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "profiles": (
        ("profile",),
        ("profile", "equity", "bonds", "cash", "other", "max_dd", "used_by"),
    ),
    "assign": (("bucket",), ("bucket", "profile", "model", "member")),
    "profiles_mix": (("profile",), ()),
    "models": (("model",), ("model", "constituents", "weights_total", "expense")),
    "members": (("member_role",), ("member", "role", "buckets", "accounts")),
    "sleeves": (
        ("sleeve",),
        ("sleeve", "mandate", "model", "rule", "band_pp", "target_pct"),
    ),
}
VIEWS = tuple(VIEW_COLUMNS)


def widgets_manifest_entries() -> dict[str, dict[str, Any]]:
    """Manifest entries for this backend's widgets.json."""
    return {
        wid: dict(spec, category=CATEGORY, subCategory=SUB, source="owner-config")
        for wid, spec in CONFIG_WIDGETS.items()
    }


def _status_rows(view: str, status: str, meta: dict[str, Any], note: str) -> Any:
    if view == "profiles_mix":
        return _figure([], f"Profile mix: {status} ({note})")
    cols = VIEW_COLUMNS[view][1]
    row: dict[str, Any] = dict.fromkeys(cols)
    row[cols[0]] = f"({note})"
    row.update(meta, status=status)
    return [row]


def _figure(traces: list[dict[str, Any]], title: str) -> dict[str, Any]:
    return {
        "data": traces,
        "layout": {
            "title": {"text": title},
            "barmode": "stack",
            "yaxis": {"title": {"text": "%"}, "range": [0, 100]},
        },
    }


def _resolve_household(target: Any, wanted: str) -> str:
    known = config_store.households(target)
    if wanted in known:
        return wanted
    return known[0] if len(known) == 1 else ""


def parse_as_of(value: str) -> date:
    """Parse the ``as_of`` param (empty: today, UTC); ValueError when not a date."""
    text = (value or "").strip()
    return date.fromisoformat(text[:10]) if text else datetime.now(timezone.utc).date()


def readout(target: Any, view: str, params: dict[str, str]) -> Any:
    """Rows (or a chart) for one view at the params' as_of; never raises on data."""
    if view not in VIEW_COLUMNS:
        raise KeyError(view)
    as_of = parse_as_of(params.get("as_of", ""))
    group_by = (params.get("group_by") or "goal").strip()
    if group_by not in DIMENSIONS:
        raise ValueError("group_by must be one of goal, sleeve, account, tag")
    empty_meta = dict.fromkeys(META_COLUMNS)
    try:
        household = _resolve_household(target, params.get("household_id", ""))
        version = (
            config_store.version_in_force(target, household, as_of.isoformat())
            if household
            else None
        )
        items = config_store.items(target, version["id"]) if version else []
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("owner config unavailable for %s: %s", view, type(exc).__name__)
        return _status_rows(view, "unavailable", empty_meta, "store unavailable")
    if version is None:
        return _status_rows(
            view, "unknown", empty_meta, "no owner configuration in force at this date"
        )
    age = (as_of - date.fromisoformat(version["as_of"])).days
    review = version.get("review_every_days")
    meta = {
        "config_version": version["version_no"],
        "config_as_of": version["as_of"],
        "status": "stale" if review and age > review else "ok",
    }
    needed = VIEW_COLUMNS[view][0]
    if not set(needed) <= set(version["kinds"]):
        return _status_rows(
            view, "unknown", dict(meta), f"{needed[0].replace('_', ' ')} not configured"
        )
    by: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        by.setdefault(item["kind"], []).append(item["payload"])
    out = _BUILDERS[view](by, group_by)
    if view == "profiles_mix":
        out["layout"]["title"][
            "text"
        ] += f" · config v{meta['config_version']} as of {meta['config_as_of']}"
        return out
    if not out:
        return _status_rows(view, "none configured", dict(meta), "none configured")
    LOG.info("owner config %s: %d rows v%s", view, len(out), meta["config_version"])
    return [dict(row, **meta) for row in out]


Rows = list[dict[str, Any]]


def _profiles(by: dict[str, Rows], _group_by: str) -> Rows:
    rows = []
    for prof in by.get("profile", []):
        users = [
            b["name"] for b in by.get("bucket", []) if b.get("profile") == prof["name"]
        ] + [g["name"] for g in by.get("goal", []) if g.get("profile") == prof["name"]]
        mix = prof["mix"]
        rows.append(
            {
                "profile": prof["name"],
                "equity": mix.get("equity"),
                "bonds": mix.get("bonds"),
                "cash": mix.get("cash"),
                "other": mix.get("other"),
                "max_dd": prof.get("max_drawdown_pct"),
                "used_by": ", ".join(sorted(set(users))) or None,
            }
        )
    return rows


def _assign(by: dict[str, Rows], group_by: str) -> Rows:
    goal_profile = {g["name"]: g.get("profile") for g in by.get("goal", [])}
    rows = []
    for bucket in by.get("bucket", []):
        if bucket["dimension"] != group_by:
            continue
        profile = bucket.get("profile")
        if profile is None and group_by == "goal":
            profile = goal_profile.get(bucket["name"])
        rows.append(
            {
                "bucket": bucket["name"],
                "profile": profile,
                "model": bucket.get("model"),
                "member": bucket.get("member_role"),
            }
        )
    return rows


def _profiles_mix(by: dict[str, Rows], _group_by: str) -> dict[str, Any]:
    profiles = by.get("profile", [])
    names = [p["name"] for p in profiles]
    parts = [("equity", "Equity"), ("bonds", "Bonds"), ("cash", "Cash")]
    if any("other" in p["mix"] for p in profiles):
        parts.append(("other", "Other"))
    traces = [
        {
            "type": "bar",
            "x": names,
            "y": [p["mix"].get(key) for p in profiles],
            "name": label,
        }
        for key, label in parts
    ]
    return _figure(traces if profiles else [], "Profile mix (%)")


def _models(by: dict[str, Rows], _group_by: str) -> Rows:
    weights: dict[str, list[dict[str, Any]]] = {}
    for w in by.get("model_weight", []):
        weights.setdefault(w["model"], []).append(w)
    rows = []
    for model in by.get("model", []):
        parts = sorted(weights.get(model["name"], []), key=lambda w: -w["weight_pct"])
        rows.append(
            {
                "model": model["name"],
                "constituents": " · ".join(
                    f"{w['symbol']} {w['weight_pct']:g}" for w in parts
                )
                or None,
                "weights_total": (
                    round(sum(w["weight_pct"] for w in parts), 4) if parts else None
                ),
                "expense": model.get("expense_ratio_pct"),
            }
        )
    return rows


def _members(by: dict[str, Rows], group_by: str) -> Rows:
    rows = []
    for member in by.get("member_role", []):
        label = role_label(member)
        buckets = [
            b["name"]
            for b in by.get("bucket", [])
            if b["dimension"] == group_by and b.get("member_role") == label
        ]
        if group_by == "goal":
            buckets += [
                g["name"]
                for g in by.get("goal", [])
                if label in g.get("member_roles", [])
            ]
        rows.append(
            {
                "member": label,
                "role": member["role"],
                "buckets": ", ".join(sorted(set(buckets))) or None,
                "accounts": (
                    sum(1 for a in by["account"] if a.get("owner_role") == label)
                    if "account" in by
                    else None
                ),
            }
        )
    return rows


def _sleeves(by: dict[str, Rows], _group_by: str) -> Rows:
    target = {
        b["bucket"]: b["target_pct"]
        for b in by.get("target_band", [])
        if b["dimension"] == "sleeve"
    }
    return [
        {
            "sleeve": s["name"],
            "mandate": s.get("mandate"),
            "model": s.get("model"),
            "rule": s.get("rebalance_rule"),
            "band_pp": s.get("band_pp"),
            "target_pct": target.get(s["name"]),
        }
        for s in by.get("sleeve", [])
    ]


_BUILDERS: dict[str, Callable[[dict[str, Rows], str], Any]] = {
    "profiles": _profiles,
    "assign": _assign,
    "profiles_mix": _profiles_mix,
    "models": _models,
    "members": _members,
    "sleeves": _sleeves,
}
