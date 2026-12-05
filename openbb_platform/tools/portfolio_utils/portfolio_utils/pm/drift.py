"""Portfolio Manager allocation, drift and asset location (#1501, AC-10).

Built on the AC-09 rollup (:func:`rollup.load` + :func:`rollup.build`, so the
weights, statuses and masking are the rollup's own) and the asset-class
classifier (:mod:`portfolio_utils.pm.asset_class`). Views, served under
``/pm/<view>`` (and ``/advisor/target_drift``) by the import-wizard backend:

=====================  =================================================
``allocation_matrix``  table: pivot group x asset class (money), Total row
``asset_location``     table: account tax bucket x asset class, Total row
``drift``              table: bucket weight vs its AC-02 ``target_band``
``drift_bands``        chart: drift (pp) per bucket against its band
``target_drift``       chart: household asset-class mix vs the owner's
                       ``asset_class_targets`` (rows: :func:`target_drift`)
=====================  =================================================

Semantics:

* Every matrix row's class cells sum to the row total, and the group rows sum
  to the Total row (the rollup's known total). A fund nobody classified shows
  in the ``unclassified`` column, never as equity.
* Unknown values stay ``None`` (a row with only unknown values has no cells);
  ``status`` is the rollup's data status (ok, stale, unknown, unavailable) and
  ``classification`` says whether the fund data was read (ok), had nothing
  (unknown) or could not be read (unavailable).
* A band is the owner's ``band_pp``; without one it is
  :data:`DEFAULT_BAND_PP` and ``band_source`` is ``default``. The household
  mix (``target_drift``) has no drift (``unknown``) while fund data is
  ``unavailable`` or the unclassified share is wider than the band; a smaller
  unclassified share still gives drift, with a note of its pp. Drift is listed
  out-of-band first, largest absolute drift first; buckets without a target
  come last as ``no target``.
* Group names leave through :func:`rollup.mask_label`; logs carry counts only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any

from .asset_class import (
    CLASSES,
    COLUMNS,
    UNCLASSIFIED,
    Classifier,
    FundData,
    fund_data_from_env,
)
from .rollup import (
    TAX_LABELS,
    Holding,
    Inputs,
    Rollup,
    build,
    check_dimension,
    check_scope,
    load,
    mask_label,
    worst,
)

LOG = logging.getLogger("portfolio_utils.pm")

DEFAULT_BAND_PP = 5.0
TOTAL_ROW = "Total"
VIEWS = (
    "allocation_matrix",
    "drift",
    "drift_bands",
    "asset_location",
    "target_drift",
)
_RANK = {"out of band": 0, "in band": 1, "unknown": 2, "no target": 3}


def _as_of(value: str) -> str:
    text = (value or "").strip()
    day = date.fromisoformat(text[:10]) if text else datetime.now(timezone.utc).date()
    return day.isoformat()


def _classifier(inputs: Inputs, data: FundData | None) -> Classifier:
    overrides = {
        str(o["symbol"]): str(o["asset_class"])
        for o in inputs.config.get("asset_class_override", [])
        if o.get("symbol") and o.get("asset_class")
    }
    return Classifier(overrides, data)


# -- allocation matrix -------------------------------------------------------------
def _cells(
    members: list[Holding], clf: Classifier
) -> tuple[dict[str, float], list[str]]:
    cells = dict.fromkeys(COLUMNS, 0.0)
    statuses = []
    for h in members:
        got = clf.classify(h.symbol, h.asset_class)
        statuses.append(got.status)
        if h.value is None:
            continue
        for cls, share in got.shares:
            cells[cls] += h.value * share
    return cells, statuses


def matrix(
    result: Rollup, clf: Classifier, label: Callable[[str], str] | None = None
) -> list[dict[str, Any]]:
    """Rows of the pivot x asset-class matrix, then a Total row (money)."""
    label = label or (lambda name: mask_label(name) or "")
    meta = result.meta()
    if not result.holdings:
        return [
            {"group": f"(no holdings: {result.status})", "total": None}
            | dict.fromkeys(COLUMNS)
            | {"unknown_values": 0, "classification": "ok"}
            | meta
        ]
    rows, sums, every = [], dict.fromkeys(COLUMNS, 0.0), []
    for group in result.all_groups():
        members = [
            h for h in result.holdings if h.bucket(result.group_by) == group.name
        ]
        cells, statuses = _cells(members, clf)
        every += statuses
        for col in COLUMNS:
            sums[col] += cells[col]
        known = group.value is not None
        rows.append(
            {"group": label(group.name), "group_key": group.name}
            | {col: round(cells[col], 2) if known else None for col in COLUMNS}
            | {
                "total": group.value,
                "unknown_values": group.unknown_values,
                "classification": worst(statuses),
            }
            | meta
            | {"status": worst([group.status, result.config_status])}
        )
    rows.append(
        {"group": TOTAL_ROW, "group_key": TOTAL_ROW}
        | {
            col: round(sums[col], 2) if result.total_value is not None else None
            for col in COLUMNS
        }
        | {
            "total": result.total_value,
            "unknown_values": sum(g.unknown_values for g in result.all_groups()),
            "classification": worst(every),
        }
        | meta
    )
    for row in rows:
        row.pop("group_key", None)
    return rows


def asset_location(result: Rollup, clf: Classifier) -> list[dict[str, Any]]:
    """Return the matrix on the account tax-type pivot, labelled by tax bucket."""
    by_tax = result if result.group_by == "account" else result.pivot("account")
    rows = matrix(
        by_tax, clf, lambda name: TAX_LABELS.get(name) or mask_label(name) or ""
    )
    return [{"tax_bucket": r.pop("group")} | r for r in rows]


# -- drift ---------------------------------------------------------------------------
def _band(row: dict[str, Any], band: dict[str, Any] | None) -> dict[str, Any]:
    """Fill target/band/drift fields; ``actual``/``target`` are fractions."""
    if band is None:
        return row | {
            "target": None,
            "drift_pp": None,
            "band_pp": None,
            "band_source": None,
            "band_status": "no target",
        }
    target = float(band["target_pct"]) / 100
    own = band.get("band_pp")
    band_pp = float(own) if own is not None else DEFAULT_BAND_PP
    actual = row["actual"]
    drift = round((actual - target) * 100, 2) if actual is not None else None
    state = "unknown"
    if drift is not None:
        state = "out of band" if abs(drift) > band_pp else "in band"
    return row | {
        "target": round(target, 6),
        "drift_pp": drift,
        "band_pp": band_pp,
        "band_source": "owner" if own is not None else "default",
        "band_status": state,
    }


def _sort(rows: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda r: (_RANK[r["band_status"]], -abs(r["drift_pp"] or 0.0), r[name]),
    )


def drift_rows(result: Rollup, config: dict[str, list[dict[str, Any]]]) -> list[dict]:
    """Bucket weight vs its ``target_band`` on the rollup's pivot (sorted)."""
    bands = {
        str(b["bucket"]): b
        for b in config.get("target_band", [])
        if b.get("dimension") == result.group_by
    }
    groups = {g.name: g for g in result.all_groups()}
    total = result.total_value
    meta = result.meta()
    rows = []
    for name in dict.fromkeys([*bands, *groups]):
        group = groups.get(name)
        if group is not None:
            actual, status = group.weight, worst([group.status, result.config_status])
        else:  # a target with no holdings: a real 0 only when the total is known
            actual, status = (0.0 if total else None), result.status
        row = {"group": mask_label(name) or "", "actual": actual} | meta
        rows.append(_band(row, bands.get(name)) | {"status": status})
    return _sort(rows, "group")


def _drift_bands(rows: list[dict[str, Any]], result: Rollup) -> dict[str, Any]:
    shown = [r for r in rows if r["drift_pp"] is not None]
    groups = [r["group"] for r in shown]
    traces: list[dict[str, Any]] = [
        {
            "type": "bar",
            "orientation": "h",
            "y": groups,
            "x": [r["drift_pp"] for r in shown],
            "name": "Drift (pp)",
            "text": [r["band_status"] for r in shown],
        }
    ]
    for sign, name in ((1, "Band +"), (-1, "Band −")):
        traces.append(
            {
                "type": "scatter",
                "mode": "markers",
                "y": groups,
                "x": [sign * r["band_pp"] for r in shown],
                "name": name,
                "marker": {"symbol": "line-ns-open", "size": 14},
            }
        )
    out = sum(1 for r in shown if r["band_status"] == "out of band")
    title = (
        f"Drift (pp) vs band · {out} out of band · positions "
        f"{result.positions_as_of or 'none'} · {result.status}"
    )
    if not shown:
        title = f"No drift to show (no targets or no holdings) · {result.status}"
    return {
        "data": traces,
        "layout": {"title": {"text": title}, "xaxis": {"ticksuffix": " pp"}},
    }


# -- household asset-class mix --------------------------------------------------------
def _target_doc(result: Rollup, inputs: Inputs, clf: Classifier) -> dict[str, Any]:
    cells, statuses = _cells(result.holdings, clf)
    total = result.total_value
    targets = {
        str(t["asset_class"]): t for t in inputs.config.get("asset_class_target", [])
    }
    classification = worst(statuses)
    unclassified = cells[UNCLASSIFIED] / total if total else None
    share_pp = (unclassified or 0.0) * 100
    unclassified_pp = round(share_pp, 1)
    rows = []
    computed = False
    for cls in COLUMNS:
        if cls == UNCLASSIFIED and cells[cls] <= 0 and cls not in targets:
            continue
        actual = round(cells[cls] / total, 6) if total else None
        row = {"asset_class": cls, "actual": actual, "value": round(cells[cls], 2)}
        if total is None:
            row["value"] = None
        row = _band(row, targets.get(cls))
        band_pp = row["band_pp"]
        if isinstance(band_pp, float):
            if classification == "unavailable" or share_pp > band_pp:
                # The mix itself is uncertain: no drift, so no false alert.
                row |= {"drift_pp": None, "band_status": "unknown"}
            else:
                computed = True
        rows.append(row)
    notes = list(result.notes)
    if computed and unclassified_pp > 0:
        notes.append(
            f"{unclassified_pp} pp unclassified (within band): drift computed "
            "without it"
        )
    if not targets:
        notes.append(
            "no asset_class_targets configured: import asset_class_targets.csv"
        )
    return {
        "as_of": result.as_of,
        "status": result.status,
        "classification": classification,
        "total_value": total,
        "rows": _sort(rows, "asset_class"),
        "notes": notes,
    } | result.meta()


def _target_figure(doc: dict[str, Any]) -> dict[str, Any]:
    rows = sorted(doc["rows"], key=lambda r: COLUMNS.index(r["asset_class"]))
    names = [r["asset_class"] for r in rows]

    def pct(value: float | None) -> float | None:
        return round(value * 100, 2) if value is not None else None

    traces = [
        {"type": "bar", "x": names, "y": [pct(r["actual"]) for r in rows]},
        {"type": "bar", "x": names, "y": [pct(r["target"]) for r in rows]},
    ]
    traces[0]["name"], traces[1]["name"] = "Current %", "Target %"
    out = [
        f"{r['asset_class']} {r['drift_pp']:+.1f} pp"
        for r in doc["rows"]
        if r["band_status"] == "out of band"
    ]
    flag = ("out of band: " + ", ".join(out)) if out else "all within band"
    if all(r["band_status"] == "no target" for r in doc["rows"]):
        flag = "no targets configured"
    return {
        "data": traces,
        "layout": {
            "title": {"text": f"Allocation drift ({flag}) · {doc['status']}"},
            "barmode": "group",
            "yaxis": {"ticksuffix": "%"},
        },
    }


# -- entry points -------------------------------------------------------------------
def compute(
    target: Any, params: dict[str, str], group_by: str | None = None
) -> tuple[Inputs, Rollup]:
    """Load the inputs and roll them up on the params' pivot and scope."""
    dim = check_dimension(group_by or params.get("group_by", ""))
    scope = check_scope(params.get("account_scope", ""))
    inputs = load(
        target,
        as_of=_as_of(params.get("as_of", "")),
        household_id=params.get("household_id", ""),
    )
    return inputs, build(inputs, dim, scope)


def target_drift(
    target: Any, params: dict[str, str], data: FundData | None = None
) -> dict[str, Any]:
    """Household asset-class mix vs ``asset_class_targets`` (AI context rows)."""
    inputs, result = compute(target, params)
    data = data if data is not None else fund_data_from_env()
    return _target_doc(result, inputs, _classifier(inputs, data))


def render(
    target: Any, view: str, params: dict[str, str], data: FundData | None = None
) -> Any:
    """Output of one view. KeyError: unknown view; ValueError: bad params."""
    if view not in VIEWS:
        raise KeyError(view)
    inputs, result = compute(target, params)
    out: Any
    if view in ("drift", "drift_bands"):
        rows = drift_rows(result, inputs.config)
        LOG.info(
            "pm drift %s: %d groups, %d out of band",
            result.group_by,
            len(rows),
            sum(1 for r in rows if r["band_status"] == "out of band"),
        )
        return rows if view == "drift" else _drift_bands(rows, result)
    data = data if data is not None else fund_data_from_env()
    clf = _classifier(inputs, data)
    if view == "allocation_matrix":
        out = matrix(result, clf)
    elif view == "asset_location":
        out = asset_location(result, clf)
    else:
        out = _target_figure(_target_doc(result, inputs, clf))
    unclassified = sum(
        1
        for h in result.holdings
        if clf.classify(h.symbol, h.asset_class).shares[0][0] == UNCLASSIFIED
    )
    LOG.info(
        "pm %s: %d holdings, %d unclassified, classes %d",
        view,
        len(result.holdings),
        unclassified,
        len(CLASSES),
    )
    return out
