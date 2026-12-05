"""Read-only sources for the ops health widgets (#1514, AC-23).

Cache family stats over a read-only fmp_cached session, the jobs store,
the price-warming status, MCP reachability, the plan-limited registry and
the readiness fold. See :mod:`.ops_health` for the routes and the gate.
Every helper returns codes and counts; unknown is ``None``, never 0.
"""

# pylint: disable=import-outside-toplevel
# Optional packages are imported lazily so a missing one makes one widget
# unavailable instead of failing backend startup.

from __future__ import annotations

import contextlib
import csv
import io
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from openbb_portfolio_intel.widget_backend.provenance import now_iso

logger = logging.getLogger(__name__)

SLA_FILE_ENV = "PI_OPS_FRESHNESS_SLA_FILE"
MCP_TARGETS_ENV = "PI_OPS_MCP_TARGETS"
JOBS_DB_ENV = "PI_OPS_JOBS_DB"
DB_USER_ENV = "PI_OPS_DB_USER"
DB_PASSWORD_FILE_ENV = "PI_OPS_DB_PASSWORD_FILE"  # noqa: S105  # nosec B105

QUERY_TIMEOUT_MS = 15_000
CACHE_TTL_S = 60.0
MCP_TIMEOUT_S = 3.0
LEASE = timedelta(minutes=5)
MAX_SLA_BYTES = 16 * 1024
MAX_SLA_HOURS = 24 * 366
RECENT_RUNS = 20
# The plan-limited registry is reviewed by hand (#199); older than this, the
# widget says it may be stale.
REGISTRY_REVIEW_DAYS = 90


@dataclass(frozen=True)
class Family:
    """One endpoint family of the fmp_cached cache."""

    key: str
    label: str
    tables: tuple[str, ...]
    plan_endpoint: str | None = None
    core: bool = False


FAMILIES: tuple[Family, ...] = (
    Family("eod_prices", "EOD prices", ("equity_historical",), core=True),
    Family("quotes", "Quotes", ("equity_quote",)),
    Family(
        "fundamentals",
        "Fundamentals",
        ("income_statement", "balance_sheet", "cash_flow", "key_metrics"),
    ),
    Family(
        "ownership",
        "13F / ownership",
        ("institutional_ownership", "insider_trading", "equity_ownership"),
    ),
    Family("etf_holdings", "ETF holdings", ("etf_holdings",)),
    Family("news", "News", ("company_news",)),
    Family("calendars", "Calendars", ("calendar_earnings", "calendar_dividend")),
    Family(
        "transcripts",
        "Transcripts",
        ("earnings_call_transcript",),
        plan_endpoint="EarningsCallTranscript",
    ),
)

#: Proposed freshness SLAs in hours (owner input; override with the CSV
#: template ``deploy/docker/advisor-templates/ops_freshness_sla.csv``).
DEFAULT_SLA_HOURS: dict[str, int] = {
    "eod_prices": 72,  # one session plus a weekend
    "quotes": 4,
    "fundamentals": 168,
    "ownership": 2160,  # quarterly filings
    "etf_holdings": 168,
    "news": 24,
    "calendars": 168,
    "transcripts": 2160,
}

#: Fixed statements over the allowlisted tables (identifiers are constants,
#: the cutoff is a bound value). Nothing else is ever sent to the database.
STATS_SQL: dict[str, str] = {
    table: (
        "SELECT COUNT(*) AS n, "  # noqa: S608  # nosec B608 - fixed identifiers
        "SUM(CASE WHEN cached_at >= %s THEN 1 ELSE 0 END) AS fresh, "
        f"MAX(cached_at) AS latest FROM {table}"
    )
    for family in FAMILIES
    for table in family.tables
}

_TABLE_MISSING = 1146
_TIMEOUT = 3024
_GRANT = {1044, 1045, 1142, 1143}
_DOWN = {2002, 2003, 2005, 2006, 2013, 2055}
_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sources:  # pylint: disable=too-many-instance-attributes
    """Where each widget reads from; tests substitute synthetic ones."""

    connect: Callable[[], Any]
    read_only: Callable[[Any, int], None]
    jobs_db: Path | None
    warming_root: Path | None
    mcp_targets: tuple[tuple[str, str], ...]
    probe: Callable[[str], tuple[int | None, float | None]]
    now: Callable[[], datetime]
    sla: Mapping[str, int]
    sla_error: str | None = None
    mcp_error: str | None = None


class SlaConfigError(ValueError):
    """The freshness SLA file is invalid (the message is a reason code)."""


def load_sla(path: Path) -> dict[str, int]:
    """Read ``family,sla_hours`` rows over the defaults; reject anything odd."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise SlaConfigError("SLA_FILE_UNREADABLE") from exc
    if len(raw) > MAX_SLA_BYTES:
        raise SlaConfigError("SLA_FILE_TOO_LARGE")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SlaConfigError("SLA_FILE_NOT_UTF8") from exc
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or [c.strip() for c in rows[0]] != ["family", "sla_hours"]:
        raise SlaConfigError("SLA_HEADER_INVALID")
    sla = dict(DEFAULT_SLA_HOURS)
    seen: set[str] = set()
    for row in rows[1:]:
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) != 2:
            raise SlaConfigError("SLA_ROW_INVALID")
        key, hours = row[0].strip(), row[1].strip()
        if key not in DEFAULT_SLA_HOURS:
            raise SlaConfigError("SLA_FAMILY_UNKNOWN")
        if key in seen:
            raise SlaConfigError("SLA_FAMILY_DUPLICATE")
        if not hours.isdigit() or not 1 <= int(hours) <= MAX_SLA_HOURS:
            raise SlaConfigError("SLA_HOURS_INVALID")
        seen.add(key)
        sla[key] = int(hours)
    return sla


def parse_mcp_targets(value: str) -> tuple[tuple[str, str], ...]:
    """Parse ``name=url;name=url``; only http(s) URLs and plain names."""
    targets: list[tuple[str, str]] = []
    for part in filter(None, (p.strip() for p in value.split(";"))):
        name, sep, url = part.partition("=")
        name, url = name.strip(), url.strip()
        if not sep or not _NAME_RE.fullmatch(name):
            raise ValueError("MCP target name invalid")
        if not re.fullmatch(r"https?://[^\s/?#]+(/[^\s]*)?", url):
            raise ValueError("MCP target URL invalid")
        if any(name == seen for seen, _ in targets):
            raise ValueError("MCP target name duplicated")
        targets.append((name, url))
    return tuple(targets)


def default_connect() -> Any:
    """Connect to the fmp_cached MySQL with the ops (or fmp_cached) user."""
    import pymysql
    from openbb_fmp_cached.utils.database import DatabaseConfig

    params = DatabaseConfig().connection_params
    user = os.environ.get(DB_USER_ENV, "").strip()
    if user:
        params["user"] = user
        secret = os.environ.get(DB_PASSWORD_FILE_ENV, "").strip()
        params["password"] = (
            Path(secret).read_text(encoding="utf-8").strip() if secret else ""
        )
    params.update(connect_timeout=5, read_timeout=QUERY_TIMEOUT_MS // 1000 + 5)
    return pymysql.connect(**params, cursorclass=pymysql.cursors.DictCursor)


def mysql_read_only(conn: Any, timeout_ms: int) -> None:
    """Read-only session + transaction (fmp_sync readiness) and UTC times."""
    from portfolio_utils.fmp_sync.readiness import ReadOnlySession

    ReadOnlySession(conn, timeout_ms).begin()
    cursor = conn.cursor()
    try:
        cursor.execute("SET SESSION time_zone = '+00:00'")
    finally:
        cursor.close()


def http_probe(url: str) -> tuple[int | None, float | None]:
    """GET ``url`` without following redirects; any HTTP answer is reachable."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    started = time.perf_counter()
    try:
        with opener.open(url, timeout=MCP_TIMEOUT_S) as resp:  # nosec B310
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
    except (OSError, ValueError):
        return None, None
    return status, (time.perf_counter() - started) * 1000.0


def _default_jobs_db() -> Path | None:
    explicit = os.environ.get(JOBS_DB_ENV, "").strip()
    if explicit:
        return Path(explicit)
    try:
        from openbb_core.app.constants import JOBS_DB_PATH
    except ImportError:
        return None
    return Path(JOBS_DB_PATH)


def _default_warming_root() -> Path | None:
    try:
        from portfolio_utils.fmp_sync import locking
    except ImportError:
        return None
    return locking.default_state_root()


def sources() -> Sources:
    """Build the production sources from the environment."""
    sla: Mapping[str, int] = DEFAULT_SLA_HOURS
    sla_error = None
    sla_file = os.environ.get(SLA_FILE_ENV, "").strip()
    if sla_file:
        try:
            sla = load_sla(Path(sla_file))
        except SlaConfigError as exc:
            sla_error = str(exc)
            logger.warning("ops health: SLA file rejected (%s)", sla_error)
    mcp_error = None
    try:
        targets = parse_mcp_targets(os.environ.get(MCP_TARGETS_ENV, ""))
    except ValueError:
        targets, mcp_error = (), "MCP_TARGETS_INVALID"
        logger.warning("ops health: %s is invalid", MCP_TARGETS_ENV)
    return Sources(
        connect=default_connect,
        read_only=mysql_read_only,
        jobs_db=_default_jobs_db(),
        warming_root=_default_warming_root(),
        mcp_targets=targets,
        probe=http_probe,
        now=lambda: datetime.now(timezone.utc),
        sla=sla,
        sla_error=sla_error,
        mcp_error=mcp_error,
    )


# ---------------------------------------------------------------------------
# Cache family stats
# ---------------------------------------------------------------------------


@dataclass
class FamilyStat:  # pylint: disable=too-many-instance-attributes
    """Rows, fresh rows and newest row of one family (``None`` = not read)."""

    key: str
    label: str
    sla_hours: int
    rows: int | None = None
    fresh_rows: int | None = None
    latest: datetime | None = None
    age_hours: float | None = None
    state: str = "unknown"
    reason: str = ""

    @property
    def fresh_pct(self) -> float | None:
        """Share of rows within the SLA, or None when there are none to count."""
        if not self.rows or self.fresh_rows is None:
            return None
        return self.fresh_rows / self.rows


@dataclass
class CacheStats:
    """All families, plus a database-level error code when nothing was read."""

    families: list[FamilyStat]
    error: str | None = None
    observed: str = field(default_factory=now_iso)


def _error_code(exc: BaseException) -> str:
    args = getattr(exc, "args", ())
    code = args[0] if args and isinstance(args[0], int) else None
    if code == _TABLE_MISSING or (
        isinstance(exc, sqlite3.OperationalError) and "no such table" in str(exc)
    ):
        return "TABLE_MISSING"
    if code == _TIMEOUT:
        return "QUERY_TIMEOUT"
    if code in _GRANT:
        return "GRANT_MISSING"
    if code in _DOWN:
        return "MYSQL_UNAVAILABLE"
    return "QUERY_FAILED"


def as_utc(value: Any) -> datetime | None:
    """Return a timezone-aware UTC datetime (naive values are UTC)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    else:
        try:
            moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _query_table(conn: Any, table: str, cutoff: datetime) -> tuple[int, int, Any]:
    cursor = conn.cursor()
    try:
        cursor.execute(STATS_SQL[table], (cutoff.strftime("%Y-%m-%d %H:%M:%S"),))
        rows = cursor.fetchall()
        names = [d[0] for d in (cursor.description or ())]
    finally:
        cursor.close()
    row = rows[0] if rows else {}
    row = row if isinstance(row, dict) else dict(zip(names, row))
    return int(row.get("n") or 0), int(row.get("fresh") or 0), row.get("latest")


def _plan_limited(endpoint: str | None) -> bool:
    if not endpoint:
        return False
    registry = plan_limited_registry()
    return registry is not None and endpoint in registry


def _classify(stat: FamilyStat, plan_limited: bool) -> None:
    if stat.rows is None:
        return
    if plan_limited and (stat.rows == 0 or stat.state == "stale"):
        stat.state, stat.reason = "plan-limited", "PLAN_LIMITED"
    elif stat.rows == 0:
        stat.state, stat.reason = "empty", "NO_ROWS_CACHED"
    elif stat.latest is None:
        stat.state, stat.reason = "unknown", "NO_TIMESTAMP"


def _read_family(
    conn: Any, family: Family, now: datetime, sla_hours: int
) -> FamilyStat:
    stat = FamilyStat(family.key, family.label, sla_hours)
    cutoff = (now - timedelta(hours=sla_hours)).replace(tzinfo=None)
    rows = fresh = 0
    latest: datetime | None = None
    errors: list[str] = []
    for table in family.tables:
        try:
            n, f, newest = _query_table(conn, table, cutoff)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            errors.append(_error_code(exc))
            continue
        rows, fresh = rows + n, fresh + f
        moment = as_utc(newest)
        if moment is not None and (latest is None or moment > latest):
            latest = moment
    if len(errors) == len(family.tables):
        code = errors[0]
        stat.state = "unknown" if code == "QUERY_TIMEOUT" else "unavailable"
        stat.reason = code
        return stat
    stat.rows, stat.fresh_rows, stat.latest = rows, fresh, latest
    if latest is not None:
        stat.age_hours = max(0.0, (now - latest).total_seconds() / 3600.0)
        fresh_now = stat.age_hours <= sla_hours
        stat.state = "fresh" if fresh_now else "stale"
        stat.reason = "WITHIN_SLA" if fresh_now else "OLDER_THAN_SLA"
    if errors:
        stat.reason = f"{stat.reason};PARTIAL:{errors[0]}".lstrip(";")
    _classify(stat, _plan_limited(family.plan_endpoint))
    return stat


def family_stats(
    connect: Callable[[], Any],
    read_only: Callable[[Any, int], None],
    *,
    now: datetime,
    sla: Mapping[str, int],
) -> CacheStats:
    """Count rows and fresh rows per family over one read-only session."""
    try:
        conn = connect()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        code = _error_code(exc)
        code = "MYSQL_UNAVAILABLE" if code == "QUERY_FAILED" else code
        logger.warning("ops health: cache database unavailable (%s)", code)
        return _all_unavailable(sla, code)
    try:
        try:
            read_only(conn, QUERY_TIMEOUT_MS)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            code = _error_code(exc)
            logger.warning("ops health: read-only session refused (%s)", code)
            return _all_unavailable(sla, code)
        families = [_read_family(conn, f, now, sla[f.key]) for f in FAMILIES]
    finally:
        for action in ("rollback", "close"):
            with contextlib.suppress(Exception):
                getattr(conn, action)()
    logger.info(
        "ops health: families=%d unavailable=%d stale=%d",
        len(families),
        sum(f.rows is None for f in families),
        sum(f.state == "stale" for f in families),
    )
    return CacheStats(families)


def _all_unavailable(sla: Mapping[str, int], code: str) -> CacheStats:
    return CacheStats(
        [
            FamilyStat(f.key, f.label, sla[f.key], state="unavailable", reason=code)
            for f in FAMILIES
        ],
        error=code,
    )


_CACHE_LOCK = threading.Lock()
_CACHE: dict[Any, tuple[float, CacheStats]] = {}


def clear_cache() -> None:
    """Drop the memoized family stats (tests; a fresh read on next call)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def cached_stats(src: Sources) -> CacheStats:
    """Family stats memoized for :data:`CACHE_TTL_S` (counts are not cheap)."""
    if src.sla_error:
        return _all_unavailable(src.sla, src.sla_error)
    key = (id(src.connect), tuple(sorted(src.sla.items())))
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        stats = family_stats(src.connect, src.read_only, now=src.now(), sla=src.sla)
        _CACHE[key] = (time.monotonic() + CACHE_TTL_S, stats)
        return stats


# ---------------------------------------------------------------------------
# Plan-limited registry
# ---------------------------------------------------------------------------


def plan_limited_registry() -> dict[str, Any] | None:
    """Return the fmp_cached plan-limited registry (None when not installed)."""
    try:
        from openbb_fmp_cached.utils.plan_limited import all_plan_limited
    except ImportError:
        return None
    return dict(all_plan_limited())


# ---------------------------------------------------------------------------
# Jobs and warming
# ---------------------------------------------------------------------------


@dataclass
class JobsStatus:
    """Jobs-store health, schedules and latest runs, or an error code."""

    error: str | None = None
    health: Any = None
    schedules: list[Any] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)
    failed_24h: int | None = None


_RUNS_SQL = (
    "SELECT run_id, job_name, status, started_at, finished_at, heartbeat_at, "
    "error_type FROM job_run ORDER BY created_at DESC LIMIT ?"
)
_FAILED_SQL = (
    "SELECT COUNT(*) FROM job_run WHERE status = 'failed' "
    "AND COALESCE(finished_at, created_at) >= ?"
)


def _read_only_job_store(path: Path) -> Any:
    """Open the jobs store over a ``mode=ro`` connection that only reads.

    ``SqliteJobStore.__init__`` opens read-write, creates the parent folder
    and switches the file to WAL; none of that is allowed here. The store's
    own query methods run over a read-only, ``query_only`` connection.
    """
    from openbb_core.app.jobs.sqlite_store import SqliteJobStore

    class _ReadOnlyJobStore(SqliteJobStore):
        def __init__(self, db: Path) -> None:  # pylint: disable=super-init-not-called
            self._path = db
            self._busy_timeout_ms = 2_000
            self._connection = sqlite3.connect(
                db.resolve().as_uri() + "?mode=ro",
                uri=True,
                isolation_level=None,
                check_same_thread=False,
            )
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA query_only = ON")
            self._connection.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")

    return _ReadOnlyJobStore(path)


def jobs_status(path: Path | None, *, now: datetime) -> JobsStatus:
    """Read the jobs store; a missing store is unavailable, never created."""
    if path is None or not Path(path).is_file():
        return JobsStatus(error="JOBS_STORE_MISSING")
    try:
        store = _read_only_job_store(Path(path))
        try:
            health = store.health_snapshot(now=now, lease_timeout=LEASE)
            schedules = store.list_schedules()
            conn = store._connection  # pylint: disable=protected-access
            runs = [dict(r) for r in conn.execute(_RUNS_SQL, (RECENT_RUNS,))]
            since = (now - timedelta(hours=24)).isoformat()
            failed = int(conn.execute(_FAILED_SQL, (since,)).fetchone()[0])
        finally:
            store.close()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("ops health: jobs store unreadable (%s)", type(exc).__name__)
        return JobsStatus(error="JOBS_STORE_UNREADABLE")
    return JobsStatus(None, health, schedules, runs, failed)


def duration_text(seconds: float | None) -> str:
    """Format a run duration in seconds or minutes."""
    if seconds is None:
        return "-"
    return f"{seconds:.0f}s" if seconds < 120 else f"{seconds / 60:.0f}m"


def iso_utc(moment: datetime | None) -> str:
    """Format a UTC moment as ISO-8601 with ``Z`` (``-`` when absent)."""
    return moment.isoformat().replace("+00:00", "Z") if moment else "-"


def warming_status(
    root: Path | None, jobs: JobsStatus | None, *, now: datetime
) -> list[dict[str, Any]]:
    """Price-warming status plus the jobs-worker cache-warmer schedules."""
    status = None
    if root is not None:
        try:
            from portfolio_utils.fmp_sync import state as sync_state

            status = sync_state.read_status(Path(root))
        except ImportError:
            status = None
    if status is None:
        prices = {
            "job": "fmp-sync prices",
            "scope": "held symbols",
            "state": "unavailable",
            "last": "-",
            "next": "-",
            "reason": "NO_WARMING_STATUS",
        }
    else:
        ended = as_utc(status.get("ended_utc"))
        age = (now - ended).total_seconds() / 3600.0 if ended else None
        prices = {
            "job": "fmp-sync prices",
            "scope": "held symbols",
            "state": str(status.get("outcome") or "unknown"),
            "last": iso_utc(ended),
            "next": "-",
            "reason": (
                f"data {status.get('data_status') or 'unknown'}; "
                f"synced session {status.get('last_successful_sync_session') or '-'}"
                + (f"; {age:.1f} h ago" if age is not None else "")
            ),
        }
    rows = [prices]
    if jobs is not None and jobs.error is None:
        last_ok = dict(getattr(jobs.health, "last_successful_run_by_job", {}) or {})
        for record in jobs.schedules:
            rows.append(
                {
                    "job": record.job_name,
                    "scope": "jobs worker",
                    "state": "enabled" if record.enabled else "paused",
                    "last": iso_utc(last_ok.get(record.job_name)),
                    "next": iso_utc(record.next_run_at),
                    "reason": "last success" if last_ok.get(record.job_name) else "",
                }
            )
    return rows


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


def mcp_rows(src: Sources) -> list[dict[str, Any]]:
    """One row per configured MCP server (names only)."""
    if not src.mcp_targets:
        code = src.mcp_error or "MCP_TARGETS_NOT_CONFIGURED"
        return [
            {
                "server": "-",
                "tools": None,
                "latency": "-",
                "state": "unknown",
                "reason": code,
            }
        ]
    rows = []
    for name, url in src.mcp_targets:
        status, latency = src.probe(url)
        if status is None:
            state, reason = "unavailable", "UNREACHABLE"
        elif status >= 500:
            state, reason = "degraded", f"HTTP_{status}"
        else:
            state, reason = "reachable", f"HTTP_{status}"
        rows.append(
            {
                "server": name,
                "tools": None,  # the transport does not report a tool count
                "latency": f"{latency:.0f} ms" if latency is not None else "-",
                "state": state,
                "reason": reason,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------

STATE_ICON = {
    "OK": "✅",
    "WARN": "🟠",
    "CRITICAL": "❌",
    "BLOCKED": "❌",
    "NOT_APPLICABLE": "➖",
}


def readiness_checks(  # pylint: disable=too-many-locals
    stats: CacheStats,
    jobs: JobsStatus,
    warming: list[dict[str, Any]],
    mcp: list[dict[str, Any]],
) -> list[Any]:
    """Fold every source into fmp_sync ``CheckResult`` records."""
    from portfolio_utils.fmp_sync.checks import (
        CheckResult,
        CheckState as S,
    )

    def check(cid: str, state: S, code: str, required: bool = True, **counts: int):
        return CheckResult(
            check_id=cid,
            state=state,
            reason_code=code,
            required=required,
            counts=counts,
        )

    out = [check("process.up", S.OK, "PROCESS_UP", required=False)]
    if stats.error:
        out.append(check("cache.db", S.UNAVAILABLE, stats.error))
    else:
        out.append(check("cache.db", S.OK, "READ_ONLY_SESSION"))
        stale = [f for f in stats.families if f.state == "stale"]
        known = sum(f.rows is not None for f in stats.families)
        if not known:
            out.append(check("cache.freshness", S.UNKNOWN, "NO_FAMILY_READ"))
        elif any(f.key in _CORE for f in stale):
            out.append(
                check(
                    "cache.freshness", S.CRITICAL, "CORE_FAMILY_STALE", stale=len(stale)
                )
            )
        elif stale:
            out.append(
                check("cache.freshness", S.WARN, "FAMILY_STALE", stale=len(stale))
            )
        else:
            out.append(check("cache.freshness", S.OK, "WITHIN_SLA", families=known))
    if jobs.error:
        out.append(check("jobs.worker", S.UNAVAILABLE, jobs.error))
    else:
        active = int(getattr(jobs.health, "active_workers", 0))
        out.append(
            check("jobs.worker", S.OK, "HEARTBEAT_FRESH", workers=active)
            if active
            else check("jobs.worker", S.CRITICAL, "WORKER_HEARTBEAT_STALE")
        )
        failed = jobs.failed_24h or 0
        out.append(
            check("jobs.failed", S.CRITICAL, "JOB_FAILED_24H", failed=failed)
            if failed
            else check("jobs.failed", S.OK, "NO_FAILED_RUNS_24H")
        )
    prices = warming[0]
    warm_state = {"OK": S.OK, "PARTIAL": S.WARN, "unavailable": S.UNAVAILABLE}.get(
        prices["state"], S.CRITICAL
    )
    out.append(
        check(
            "warming.prices",
            warm_state,
            (
                prices["reason"]
                if warm_state is S.UNAVAILABLE
                else _outcome_code(prices["state"])
            ),
            required=False,
        )
    )
    if mcp[0]["state"] == "unknown":
        out.append(check("mcp.reachable", S.UNKNOWN, mcp[0]["reason"]))
    else:
        down = sum(r["state"] != "reachable" for r in mcp)
        out.append(
            check("mcp.reachable", S.CRITICAL, "MCP_UNREACHABLE", down=down)
            if down
            else check("mcp.reachable", S.OK, "MCP_REACHABLE", servers=len(mcp))
        )
    return out


def _outcome_code(outcome: str) -> str:
    """``OUTCOME_<x>`` for a code-shaped status.json outcome, else ``OUTCOME_INVALID``."""
    return f"OUTCOME_{outcome}" if _OUTCOME_RE.fullmatch(outcome) else "OUTCOME_INVALID"


_OUTCOME_RE = re.compile(r"^[A-Za-z0-9_]{1,48}$")
_CORE = {f.key for f in FAMILIES if f.core}
CHECK_LABEL = {
    "process.up": "Backend process",
    "cache.db": "Cache database",
    "cache.freshness": "Cache freshness",
    "jobs.worker": "Jobs worker",
    "jobs.failed": "Failed jobs (24h)",
    "warming.prices": "Price warming",
    "mcp.reachable": "MCP servers",
}


def verdict(checks: list[Any]) -> str:
    """Ready only when every required check is OK (WARN: with warnings)."""
    from portfolio_utils.fmp_sync.checks import aggregate

    status = aggregate(checks)
    return {
        "VALIDATED": "✅ ready",
        "WARN": "🟠 ready with warnings",
        "BLOCKED": "❌ not ready",
        "CRITICAL": "❌ not ready",
    }.get(status, "⚪ unknown")
