"""Advisor data and ops health widgets (#1514, AC-23).

Read-only, token-gated routes under ``/ops/*`` for the Advisor's Data &
Operations and Settings & Health tabs. Each one reads an existing source and
never writes:

* **Cache coverage and freshness** (``ops_cache_kpis``, ``ops_coverage``,
  ``ops_freshness``, ``adv_set_cache``): row counts, rows within the family's
  freshness SLA and the newest ``cached_at`` per endpoint family of the
  fmp_cached MySQL cache. The session runs through
  :class:`portfolio_utils.fmp_sync.readiness.ReadOnlySession` (read-only
  session, read-only transaction, per-query time cap). Only ``SELECT`` on the
  allowlisted tables is needed, so a least-privilege user works (no
  ``PROCESS``). ``PI_OPS_DB_USER`` / ``PI_OPS_DB_PASSWORD_FILE`` select a
  dedicated read-only user; otherwise the fmp_cached settings are used.
* **Warming** (``ops_warming``): the price-warming ``status.json`` from
  ``portfolio_utils.fmp_sync.state`` plus the jobs-worker cache-warmer
  schedules.
* **Jobs** (``ops_jobs``): the core jobs store's ``health_snapshot`` and the
  latest runs (ids, job names, states and durations; never error text).
* **Readiness** (``ops_readiness``): a verdict folded with
  ``portfolio_utils.fmp_sync.checks.aggregate``. A running process is not
  "ready": any failed required check makes the verdict "not ready".
* **MCP** (``ops_mcp``): reachability of the servers named in
  ``PI_OPS_MCP_TARGETS`` (``name=url;name=url``). Responses carry the names
  only, never URLs or hostnames.
* **Plan-limited** (``pi_plan_blocked``): the
  ``openbb_fmp_cached.utils.plan_limited`` registry (it may be stale, #199).

Unknown, stale, unavailable and an observed zero stay distinct: a count that
could not be read is ``None`` with a reason code, never 0. A source that is
down answers 200 with ``unavailable`` and a reason, never a 500.

Token gate (#1486 pattern, on the backend's ``PI_WIDGET_BACKEND_TOKEN``):
403 without or with a wrong bearer token; "blocked" (no data read) when the
server has no token configured. Logs carry counts and codes only.
"""

from __future__ import annotations

import hmac
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, Request

from openbb_portfolio_intel.widget_backend import _shared
from openbb_portfolio_intel.widget_backend._app import app
from openbb_portfolio_intel.widget_backend.ops_sources import (
    CHECK_LABEL,
    FAMILIES,
    REGISTRY_REVIEW_DAYS,
    STATE_ICON,
    CacheStats,
    FamilyStat,
    as_utc,
    cached_stats,
    duration_text,
    iso_utc,
    jobs_status,
    mcp_rows,
    plan_limited_registry,
    readiness_checks,
    sources,
    verdict,
    warming_status,
)
from openbb_portfolio_intel.widget_backend.overview_charts import (
    finish,
    unavailable_figure,
)
from openbb_portfolio_intel.widget_backend.provenance import (
    DataState,
    mark,
    now_iso,
    widget,
)
from openbb_portfolio_intel.widget_backend.terminal_charts import (
    ChartContext,
    Rows,
    plotly_chart,
)

logger = logging.getLogger(__name__)

SOURCE = "ops-health"
FORBIDDEN_DETAIL = "ops health requires an authorized connection"
BLOCKED_REASON = "blocked: the server has no token configured"

# ---------------------------------------------------------------------------
# Token gate
# ---------------------------------------------------------------------------


def authorized(request: Request) -> bool:
    """Return True for the configured bearer token; False when none is set.

    Raises 403 when a token is configured and the request lacks it or
    carries a different one. Compared in constant time; never logged.
    """
    expected = _shared._AUTH_TOKEN  # pylint: disable=protected-access
    if not expected:
        return False
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    supplied = supplied.strip()
    if scheme.lower() != "bearer" or not supplied:
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)
    return True


# ---------------------------------------------------------------------------
# Widget endpoints
# ---------------------------------------------------------------------------


def _live(reason: str, as_of: str | None = None) -> None:
    mark(DataState.LIVE, reason, source=SOURCE, as_of=as_of or now_iso())


def _blocked() -> None:
    mark(DataState.UNAVAILABLE, BLOCKED_REASON, source=SOURCE)


def _stats_state(stats: CacheStats) -> None:
    if stats.error:
        mark(DataState.UNAVAILABLE, f"cache database: {stats.error}", source=SOURCE)
    elif any(f.rows is None for f in stats.families):
        missing = sum(f.rows is None for f in stats.families)
        mark(
            DataState.PARTIAL,
            f"{missing} families could not be read",
            source=SOURCE,
            as_of=stats.observed,
        )
    else:
        _live("read-only cache statistics", stats.observed)


def _pct(value: float | None) -> str:
    return "unknown" if value is None else f"{value:.1%}"


def _age(stat: FamilyStat | None) -> str:
    if stat is None or stat.rows is None:
        return f"{stat.state if stat else 'unknown'}"
    if stat.age_hours is None:
        return stat.state
    return f"{stat.age_hours:.1f} h ({stat.state})"


@app.get("/pi/ops/cache/kpis")
@widget("metric")
def ops_cache_kpis(request: Request) -> list[dict[str, str]]:
    """Cache coverage KPIs (``ops_cache_kpis``)."""
    if not authorized(request):
        _blocked()
        return [{"label": "Access", "value": "Blocked"}]
    src = sources()
    stats = cached_stats(src)
    jobs = jobs_status(src.jobs_db, now=src.now())
    known = [f for f in stats.families if f.rows is not None]
    total = sum(f.rows or 0 for f in known)
    fresh = sum(f.fresh_rows or 0 for f in known)
    registry = plan_limited_registry()
    health = jobs.health
    # Families that could not be read stay visible; they are never a 0.
    unknown = len(stats.families) - len(known)
    suffix = f" ({unknown} unknown)" if unknown else ""
    _stats_state(stats)
    return [
        {
            "label": "Families with data",
            "value": (
                f"{sum(bool(f.rows) for f in known)} / {len(FAMILIES)}{suffix}"
                if known
                else "unknown"
            ),
        },
        {
            "label": "Fresh rows (within SLA)",
            "value": _pct(fresh / total if total else None),
        },
        {
            "label": "Stale families",
            "value": (
                f"{sum(f.state == 'stale' for f in known)}{suffix}"
                if known
                else "unknown"
            ),
        },
        {
            "label": "Plan-limited endpoints",
            "value": "unavailable" if registry is None else str(len(registry)),
        },
        {
            "label": "Jobs queue",
            "value": (
                f"unavailable ({jobs.error})"
                if jobs.error
                else f"{health.queued_runs} queued, {health.running_runs} running"
            ),
        },
    ]


@app.get("/pi/ops/cache/summary")
@widget("metric")
def adv_set_cache(request: Request) -> list[dict[str, str]]:
    """Summarize cache ages for Settings & Health (``adv_set_cache``)."""
    if not authorized(request):
        _blocked()
        return [{"label": "Access", "value": "Blocked"}]
    src = sources()
    stats = cached_stats(src)
    now = src.now()
    jobs = jobs_status(src.jobs_db, now=now)
    warming = warming_status(src.warming_root, None, now=now)[0]
    fam = {f.key: f for f in stats.families}
    _stats_state(stats)
    return [
        {"label": "EOD prices age", "value": _age(fam.get("eod_prices"))},
        {"label": "Quotes age", "value": _age(fam.get("quotes"))},
        {"label": "Fundamentals age", "value": _age(fam.get("fundamentals"))},
        {
            "label": "Failed jobs (24h)",
            "value": (
                f"unavailable ({jobs.error})" if jobs.error else str(jobs.failed_24h)
            ),
        },
        {"label": "Price warming", "value": warming["state"]},
    ]


@app.get("/pi/ops/coverage")
@widget("table")
def ops_coverage(request: Request) -> list[dict[str, Any]]:
    """Rows, fresh share and SLA per endpoint family (``ops_coverage``)."""
    if not authorized(request):
        _blocked()
        return [{"family": "-", "state": "blocked", "reason": BLOCKED_REASON}]
    stats = cached_stats(sources())
    _stats_state(stats)
    return [
        {
            "family": f.label,
            "rows": f.rows,
            "fresh_pct": f.fresh_pct,
            "latest": iso_utc(f.latest),
            "sla_hours": f.sla_hours,
            "state": f.state,
            "reason": f.reason,
        }
        for f in stats.families
    ]


def _freshness_figure(rows: Rows, ctx: ChartContext) -> dict[str, Any]:
    if ctx.provenance.state is DataState.UNAVAILABLE or not rows:
        return unavailable_figure(ctx.provenance, "cache freshness")
    trace = {
        "type": "bar",
        "name": "% of rows within SLA",
        "x": [r["family"] for r in rows],
        "y": [r["fresh_pct"] for r in rows],
        "hovertemplate": "%{x}<br>Within SLA: %{y:.1f}%<extra></extra>",
    }
    return finish([trace], ctx.provenance, yaxis={"range": [0, 100], "ticksuffix": "%"})


@app.get("/pi/ops/freshness", response_model=None)
@plotly_chart(_freshness_figure, demo="no demo data for ops health")
def ops_freshness(request: Request) -> list[dict[str, Any]]:
    """Share of rows within SLA per family (``ops_freshness``)."""
    if not authorized(request):
        _blocked()
        return []
    stats = cached_stats(sources())
    rows = [
        {
            "family": f.label,
            "fresh_pct": round(f.fresh_pct * 100, 1),
            "sla_hours": f.sla_hours,
            "state": f.state,
        }
        for f in stats.families
        if f.fresh_pct is not None
    ]
    _stats_state(stats)
    if not stats.error and len(rows) < len(stats.families):
        mark(
            DataState.PARTIAL,
            f"{len(stats.families) - len(rows)} families have no rows to measure",
            source=SOURCE,
            as_of=stats.observed,
        )
    return rows


@app.get("/pi/ops/warming")
@widget("table")
def ops_warming(request: Request) -> list[dict[str, Any]]:
    """Price-warming state and cache-warmer schedules (``ops_warming``)."""
    if not authorized(request):
        _blocked()
        return [{"job": "-", "state": "blocked", "reason": BLOCKED_REASON}]
    src = sources()
    now = src.now()
    rows = warming_status(src.warming_root, jobs_status(src.jobs_db, now=now), now=now)
    if all(r["state"] == "unavailable" for r in rows):
        mark(DataState.UNAVAILABLE, "no warming status on this host", source=SOURCE)
    else:
        _live("warming status files and jobs schedules")
    return rows


@app.get("/pi/ops/jobs")
@widget("table")
def ops_jobs(request: Request) -> list[dict[str, Any]]:
    """Jobs-worker health and the latest runs (``ops_jobs``)."""
    if not authorized(request):
        _blocked()
        return [{"run": None, "state": "blocked", "reason": BLOCKED_REASON}]
    src = sources()
    now = src.now()
    jobs = jobs_status(src.jobs_db, now=now)
    if jobs.error:
        mark(DataState.UNAVAILABLE, f"jobs store: {jobs.error}", source=SOURCE)
        return [{"run": None, "state": "unavailable", "reason": jobs.error}]
    health = jobs.health
    age = health.worker_heartbeat_age_seconds
    rows: list[dict[str, Any]] = [
        {
            "run": None,
            "handler": "(worker)",
            "state": f"{health.active_workers} active worker(s)",
            "duration": "-",
            "lease": f"heartbeat {age:.0f}s ago" if age is not None else "no heartbeat",
            "reason": f"queue {health.queue_depth}; failed 24h {jobs.failed_24h}",
        }
    ]
    for run in jobs.runs:
        started, finished = as_utc(run["started_at"]), as_utc(run["finished_at"])
        beat = as_utc(run["heartbeat_at"])
        status = str(run["status"])
        rows.append(
            {
                "run": run["run_id"],
                "handler": run["job_name"],
                "state": (
                    f"{status} ({run['error_type']})"
                    if status == "failed" and run["error_type"]
                    else status
                ),
                "duration": duration_text(
                    (finished - started).total_seconds()
                    if started and finished
                    else None
                ),
                "lease": (
                    f"heartbeat {(now - beat).total_seconds():.0f}s ago"
                    if status == "running" and beat
                    else "-"
                ),
                "reason": "",
            }
        )
    _live("jobs store health and latest runs")
    return rows


@app.get("/pi/ops/readiness")
@widget("table")
def ops_readiness(request: Request) -> list[dict[str, Any]]:
    """Readiness verdict and its checks (``ops_readiness``)."""
    if not authorized(request):
        _blocked()
        return [{"check": "Verdict", "result": "blocked", "evidence": BLOCKED_REASON}]
    src = sources()
    now = src.now()
    jobs = jobs_status(src.jobs_db, now=now)
    checks = readiness_checks(
        cached_stats(src),
        jobs,
        warming_status(src.warming_root, None, now=now),
        mcp_rows(src),
    )
    result = verdict(checks)
    logger.info("ops readiness: checks=%d verdict=%s", len(checks), result.split()[-1])
    rows = [
        {
            "check": "Verdict",
            "result": result,
            "evidence": "required checks folded; a running process alone is not ready",
        }
    ]
    for c in checks:
        icon = STATE_ICON.get(c.state.value, "⚪")
        counts = ", ".join(f"{k} {v}" for k, v in sorted(c.counts.items()))
        rows.append(
            {
                "check": CHECK_LABEL.get(c.check_id, c.check_id),
                "result": f"{icon} {c.state.value.lower()}"
                + ("" if c.required else " (informational)"),
                "evidence": c.reason_code + (f" ({counts})" if counts else ""),
            }
        )
    _live("readiness checks")
    return rows


@app.get("/pi/ops/mcp")
@widget("table")
def ops_mcp(request: Request) -> list[dict[str, Any]]:
    """MCP server reachability (``ops_mcp``)."""
    if not authorized(request):
        _blocked()
        return [{"server": "-", "state": "blocked", "reason": BLOCKED_REASON}]
    rows = mcp_rows(sources())
    if rows[0]["state"] == "unknown":
        mark(DataState.UNAVAILABLE, rows[0]["reason"], source=SOURCE)
    else:
        _live("MCP reachability probe")
    return rows


@app.get("/pi/ops/plan-limited")
@widget("markdown")
def pi_plan_blocked(request: Request) -> str:
    """Endpoints the current FMP plan cannot serve (``pi_plan_blocked``)."""
    if not authorized(request):
        _blocked()
        return "#### Unavailable on current data plan\n\nBlocked: " + BLOCKED_REASON
    registry = plan_limited_registry()
    if registry is None:
        mark(
            DataState.UNAVAILABLE, "plan-limited registry not installed", source=SOURCE
        )
        return "#### Unavailable on current data plan\n\nThe registry is not installed."
    newest = max((e["since"] for e in registry.values()), default=None)
    lines = [
        "#### Unavailable on current data plan",
        "| Endpoint | Needed tier | Since | Note |",
        "|---|---|---|---|",
    ]
    for name in sorted(registry):
        entry = registry[name]
        lines.append(
            f"| {name} | {entry['tier']} | {entry['since']} | {entry['notes']} |"
        )
    review = (
        f"Registry last updated {newest}; it may be stale (#199)."
        if newest
        and (datetime.now(timezone.utc).date() - newest).days > REGISTRY_REVIEW_DAYS
        else f"Registry last updated {newest} (reviewed under #199)."
    )
    lines += [
        "",
        f"_{len(registry)} endpoints. {review} "
        "Unavailable is not empty and not zero: nothing is inferred for these._",
    ]
    mark(
        DataState.LIVE,
        "fmp_cached plan-limited registry",
        source="fmp_cached",
        as_of=str(newest) if newest else None,
    )
    return "\n".join(lines)
