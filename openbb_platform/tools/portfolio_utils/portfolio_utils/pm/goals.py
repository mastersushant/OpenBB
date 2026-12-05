"""Goals, funding progress and Monte Carlo projections (#1504, AC-13).

PROJECTIONS, NOT ADVICE (:data:`projection.DISCLAIMER`).

Inputs, all read through the import wizard's publish target at ``as_of``:

* the owner's ``goal`` items (AC-02): target amount and date, priority,
  ``funding_buckets`` (goal-pivot buckets; default: the bucket named like the
  goal), ``funding_assets`` (AC-05 ``manual_balance`` asset labels),
  ``monthly_contribution``, ``profile`` and ``retirement``;
* the goal-pivot bucket values of the AC-09 rollup (header account scope);
* the owner's ``market_assumption`` items over the labelled defaults of
  :mod:`portfolio_utils.pm.projection`;
* the goal's asset-class mix: its profile, else the household
  ``asset_class_targets``.

Views, served under ``/advisor/<view>`` and ``/pm/<view>`` by the import-wizard
backend (token-gated):

=========================  ====================  ==================================
view                       widget                output
=========================  ====================  ==================================
``goals``                  ``adv_plan_goals``    table: one row per goal
``goal_progress``          ``adv_plan_goal_chart`` chart: funded % per goal
``retirement_projection``  ``adv_plan_retirement`` chart: fan of the retirement goal
``goal_fan``               ``pm_bk_fan``         chart: fan of one goal (``goal``)
``goal_success``           ``pm_rk_mc``          chart: P(success) per goal
=========================  ====================  ==================================

Semantics: a goal with no funding bucket holding anything and no linked
asset is ``unfunded / unknown`` (value null, never 0). Missing inputs
(target date, allocation, an unknown value) give ``cannot project`` with the
reason; a goal without a target amount gets bands but no success
probability. A goal with no planned contribution is projected with none and
says so (``contribution_source``). Names leave through the shared masking
helper; logs carry counts only.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from portfolio_utils.import_wizard.masking import mask_label

from . import projection
from .projection import CannotProject
from .rollup import Group, Inputs, Rollup, build, check_scope, load, worst

LOG = logging.getLogger("portfolio_utils.pm")

VIEWS = (
    "goals",
    "goal_progress",
    "retirement_projection",
    "goal_fan",
    "goal_success",
)
MAX_GOALS = 20
ON_TRACK_PROBABILITY = 0.75
AT_RISK_PROBABILITY = 0.5
MANUAL_CADENCE_DAYS = 366
UNFUNDED = "unfunded / unknown"
CANNOT = "cannot project"
NOT_ADVICE = "Projection, not advice"


@dataclass
class GoalResult:  # pylint: disable=too-many-instance-attributes
    """Funding and projection of one goal (``name`` is masked)."""

    name: str
    priority: int | None
    target_amount: float | None
    target_date: str | None
    retirement: bool
    monthly_contribution: float
    contribution_source: str
    current: float | None = None
    funded_pct: float | None = None
    data_status: str = "unknown"
    status: str = CANNOT
    reason: str = ""
    mix_source: str | None = None
    proj: projection.Projection | None = None
    notes: list[str] = field(default_factory=list)

    def row(self, meta: dict[str, Any]) -> dict[str, Any]:
        """JSON-ready table row (the AI sees these)."""
        horizon = self.proj.at_horizon() if self.proj else {}
        p = self.proj.success_probability if self.proj else None
        return {
            "goal": self.name,
            "priority": self.priority,
            "target": self.target_amount,
            "target_date": self.target_date,
            "current": self.current,
            "funded_pct": self.funded_pct,
            "monthly_contribution": self.monthly_contribution,
            "contribution_source": self.contribution_source,
            "horizon_months": self.proj.months if self.proj else None,
            "p10": horizon.get("p10"),
            "p50": horizon.get("p50"),
            "p90": horizon.get("p90"),
            "success_pct": round(p * 100, 1) if p is not None else None,
            "on_track": self.status in ("funded", "on track") if self.proj else None,
            "status": self.status,
            "reason": "; ".join([self.reason, *self.notes]).strip("; "),
            "expected_return_pct": (
                round(self.proj.annual_return * 100, 2) if self.proj else None
            ),
            "volatility_pct": (
                round(self.proj.annual_volatility * 100, 2) if self.proj else None
            ),
            "mix_source": self.mix_source,
            "retirement": self.retirement,
            "data_status": self.data_status,
            "basis": NOT_ADVICE,
            **meta,
        }


@dataclass
class Goals:
    """Every goal of the household at ``as_of``, with shared metadata."""

    as_of: str
    goals: list[GoalResult]
    assumptions: projection.Assumptions
    meta: dict[str, Any]

    def rows(self) -> list[dict[str, Any]]:
        """Table rows, priority order."""
        return [g.row(self.meta) for g in self.goals]


# -- helpers -----------------------------------------------------------------------
def _as_of(value: str) -> str:
    text = (value or "").strip()
    day = date.fromisoformat(text[:10]) if text else datetime.now(timezone.utc).date()
    return day.isoformat()


def months_between(start: str, end: str) -> int:
    """Whole months from ``start`` to ``end`` (ISO dates)."""
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    return (b.year - a.year) * 12 + (b.month - a.month) - (1 if b.day < a.day else 0)


def _asset_value(entry: dict[str, Any], as_of: str) -> tuple[float | None, str]:
    day = str(entry.get("balance_date", ""))
    if "balance" not in entry or not day or day > as_of:
        return None, "unknown"
    age = (date.fromisoformat(as_of) - date.fromisoformat(day)).days
    cadence = int(entry.get("cadence_days", MANUAL_CADENCE_DAYS))
    return float(entry["balance"]), "stale" if age > cadence else "ok"


def _funding(
    goal: dict[str, Any],
    groups: dict[str, Group],
    assets: dict[str, dict[str, Any]],
    as_of: str,
) -> tuple[list[tuple[float | None, str]], int]:
    """(value, status) of each funding source found, and how many are missing."""
    found: list[tuple[float | None, str]] = []
    missing = 0
    for name in goal.get("funding_buckets") or [goal["name"]]:
        if name in groups:
            found.append((groups[name].value, groups[name].status))
        else:
            missing += 1
    for label in goal.get("funding_assets", []):
        if label in assets:
            found.append(_asset_value(assets[label], as_of))
        else:
            missing += 1
    return found, missing


def _mix(goal: dict[str, Any], config: dict[str, list[dict[str, Any]]]):
    profiles = {p["name"]: p for p in config.get("profile", [])}
    if goal.get("profile") in profiles:
        return dict(profiles[goal["profile"]]["mix"]), "profile"
    targets = config.get("asset_class_target", [])
    if targets:
        return {t["asset_class"]: float(t["target_pct"]) for t in targets}, (
            "asset-class targets"
        )
    raise CannotProject(
        "no allocation: set a profile on the goal or household asset-class targets"
    )


def _status(res: GoalResult) -> str:
    target, proj = res.target_amount, res.proj
    if proj is None:
        return CANNOT
    if target is not None and res.current is not None and res.current >= target:
        return "funded"
    p = proj.success_probability
    if p is None:
        return "projected (no target)"
    if p >= ON_TRACK_PROBABILITY:
        return "on track"
    return "at risk" if p >= AT_RISK_PROBABILITY else "behind"


def _evaluate(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    goal: dict[str, Any],
    inputs: Inputs,
    groups: dict[str, Group],
    assets: dict[str, dict[str, Any]],
    assume: projection.Assumptions,
    seed: int,
) -> GoalResult:
    contribution = goal.get("monthly_contribution")
    target = goal.get("target_amount")
    res = GoalResult(
        name=mask_label(str(goal["name"])),
        priority=goal.get("priority"),
        target_amount=float(target) if target is not None else None,
        target_date=goal.get("target_date"),
        retirement=bool(goal.get("retirement", False)),
        monthly_contribution=float(contribution or 0.0),
        contribution_source="owner" if contribution is not None else "none configured",
    )
    if inputs.store_status == "unavailable":
        res.status, res.data_status, res.reason = (
            "unavailable",
            "unavailable",
            ("store unavailable"),
        )
        return res
    found, missing = _funding(goal, groups, assets, inputs.as_of)
    if not found:
        res.status, res.reason = UNFUNDED, (
            "no funding bucket: no holdings mapped to this goal and no linked asset"
        )
        return res
    if missing:
        res.notes.append(f"{missing} funding source(s) not found")
    res.data_status = worst(s for _, s in found)
    if any(v is None for v, _ in found):
        res.reason = "a funding value is unknown"
        return res
    res.current = round(sum(v for v, _ in found if v is not None), 2)
    if res.target_amount:
        res.funded_pct = round(res.current / res.target_amount * 100, 1)
    try:
        if not res.target_date:
            raise CannotProject("no target date")
        mix, res.mix_source = _mix(goal, inputs.config)
        ret, vol = projection.portfolio_params(mix, assume)
        res.proj = projection.simulate(
            present=res.current,
            monthly_contribution=res.monthly_contribution,
            annual_return=ret,
            annual_volatility=vol,
            months=months_between(inputs.as_of, str(res.target_date)),
            target=res.target_amount,
            seed=seed,
            key=str(goal["name"]),
        )
    except CannotProject as exc:
        res.reason = str(exc)
        return res
    if res.target_amount is None:
        res.notes.append("no target amount: bands only")
    res.status = _status(res)
    return res


def evaluate(
    inputs: Inputs, rollup: Rollup, seed: int = projection.DEFAULT_SEED
) -> Goals:
    """Pure: every goal's funding and projection from loaded inputs."""
    config = inputs.config
    assume = projection.assumptions(
        config.get("market_assumption", []), inputs.config_version
    )
    groups = {g.name: g for g in rollup.groups}
    assets = {
        m["label"]: m
        for m in config.get("manual_balance", [])
        if m.get("category") == "asset"
    }
    ordered = sorted(
        config.get("goal", []), key=lambda g: (g.get("priority", 99), g["name"])
    )
    results = []
    for n, goal in enumerate(ordered):
        if n < MAX_GOALS:
            results.append(_evaluate(goal, inputs, groups, assets, assume, seed))
            continue
        skipped = _evaluate(goal, Inputs(as_of=inputs.as_of), {}, {}, assume, seed)
        skipped.status, skipped.reason = CANNOT, f"more than {MAX_GOALS} goals"
        results.append(skipped)
    meta = {
        "assumptions_version": assume.version,
        "assumptions_source": assume.source,
        "config_version": inputs.config_version,
        "positions_as_of": inputs.positions_as_of,
        "as_of": inputs.as_of,
    }
    LOG.info(
        "pm goals: %d goals, %d projected, %d unfunded, %d cannot project",
        len(results),
        sum(1 for r in results if r.proj is not None),
        sum(1 for r in results if r.status == UNFUNDED),
        sum(1 for r in results if r.status == CANNOT),
    )
    return Goals(inputs.as_of, results, assume, meta)


def compute(target: Any, params: dict[str, str]) -> Goals:
    """Load the inputs at the params' as-of and scope, then :func:`evaluate`."""
    scope = check_scope(params.get("account_scope", ""))
    inputs = load(
        target,
        as_of=_as_of(params.get("as_of", "")),
        household_id=params.get("household_id", ""),
    )
    return evaluate(inputs, build(inputs, "goal", scope))


# -- figures ---------------------------------------------------------------------------
def _figure(traces: list[dict[str, Any]], title: str, **layout: Any) -> dict[str, Any]:
    return {"data": traces, "layout": {"title": {"text": title}, **layout}}


def _note(goals: list[GoalResult]) -> str:
    out = [f"{g.name}: {g.status} ({g.reason})" for g in goals if g.proj is None]
    return "; ".join(out)


def _progress(result: Goals) -> dict[str, Any]:
    known = [g for g in result.goals if g.funded_pct is not None]
    trace = {
        "type": "bar",
        "orientation": "h",
        "y": [g.name for g in known],
        "x": [g.funded_pct for g in known],
        "name": "Funded %",
    }
    unknown = [g.name for g in result.goals if g.funded_pct is None]
    title = "Goal funding (% of target)"
    if unknown:
        title += f" · not shown (unknown): {', '.join(unknown)}"
    return _figure([trace], title, xaxis={"ticksuffix": "%"})


def _month_label(as_of: str, months: int) -> str:
    day = date.fromisoformat(as_of)
    total = day.year * 12 + day.month - 1 + months
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def fan_figure(goal: GoalResult | None, as_of: str, empty: str) -> dict[str, Any]:
    """P10/P50/P90 fan of one goal, or an empty figure stating why."""
    if goal is None or goal.proj is None:
        why = empty if goal is None else f"{goal.name}: {goal.status} ({goal.reason})"
        return _figure([], f"{CANNOT}: {why}")
    proj = goal.proj
    xs = [_month_label(as_of, m) for m in proj.band_months]
    traces: list[dict[str, Any]] = [
        {"x": xs, "y": proj.bands[90], "name": "P90", "mode": "lines"},
        {
            "x": xs,
            "y": proj.bands[10],
            "name": "P10",
            "mode": "lines",
            "fill": "tonexty",
        },
        {"x": xs, "y": proj.bands[50], "name": "P50 (median)", "mode": "lines"},
    ]
    if goal.target_amount is not None:
        traces.append(
            {
                "x": [xs[0], xs[-1]],
                "y": [goal.target_amount, goal.target_amount],
                "name": "Target",
                "mode": "lines",
                "line": {"dash": "dash"},
            }
        )
    p = proj.success_probability
    odds = f" · P(goal met) {p * 100:.0f}%" if p is not None else ""
    return _figure(
        traces,
        f"{goal.name}: projected value{odds} · {proj.simulations:,} paths · "
        f"{NOT_ADVICE}",
    )


def _pick(result: Goals, wanted: str) -> GoalResult | None:
    name = (wanted or "").strip()
    if name:
        return next((g for g in result.goals if g.name == name), None)
    return next((g for g in result.goals if g.proj is not None), None) or next(
        iter(result.goals), None
    )


def _success(result: Goals) -> dict[str, Any]:
    known = [
        (g.name, g.proj.success_probability)
        for g in result.goals
        if g.proj and g.proj.success_probability is not None
    ]
    trace = {
        "type": "bar",
        "x": [name for name, _ in known],
        "y": [round(p * 100, 1) for _, p in known],
        "name": "P(goal met) %",
    }
    note = _note(result.goals)
    title = (
        f"P(goal met) % ({projection.DEFAULT_SIMULATIONS:,} paths, "
        f"{result.assumptions.version}) · {NOT_ADVICE}"
    )
    if note:
        title += f" · {note}"
    return _figure([trace], title, yaxis={"range": [0, 100], "ticksuffix": "%"})


def render(target: Any, view: str, params: dict[str, str]) -> Any:
    """Output of one view. KeyError: unknown view; ValueError: bad params."""
    if view not in VIEWS:
        raise KeyError(view)
    result = compute(target, params)
    if view == "goals":
        return result.rows()
    if view == "goal_progress":
        return _progress(result)
    if view == "goal_success":
        return _success(result)
    if view == "goal_fan":
        wanted = params.get("goal", "")
        empty = "goal not found" if wanted.strip() else "no goal configured"
        return fan_figure(_pick(result, wanted), result.as_of, empty)
    retire = next((g for g in result.goals if g.retirement), None)
    return fan_figure(retire, result.as_of, "no retirement goal configured")
