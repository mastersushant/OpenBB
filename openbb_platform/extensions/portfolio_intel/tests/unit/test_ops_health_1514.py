"""Advisor data and ops health widgets (#1514, AC-23).

Every source is synthetic: an in-memory SQLite cache fixture stands in for
the fmp_cached MySQL database, a temp-dir SQLite file for the jobs store, a
temp-dir status.json for the price-warming state, and a stub probe for the
MCP servers. Nothing here opens a network socket or the live database.
"""

# pylint: disable=redefined-outer-name,protected-access

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

# ops_sources reads fmp_sync from portfolio_utils, which the image installs
# beside this extension (deploy/docker/Dockerfile). This package's own test
# environment does not, so fall back to the checkout's copy.
if importlib.util.find_spec("portfolio_utils") is None:
    sys.path.append(
        str(Path(__file__).resolve().parents[4] / "tools" / "portfolio_utils")
    )

# Same opt-in as the other widget-backend suites; the ops gate reads the
# token at call time, so tests set it per test.
os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

# pylint: disable=wrong-import-position
from openbb_portfolio_intel.widget_backend import _shared, ops_health, ops_sources
from openbb_portfolio_intel.widget_backend.main import app

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
TOKEN = "ops-test-token"  # noqa: S105  # nosec B105 - synthetic test token
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROUTES = (
    "/pi/ops/cache/kpis",
    "/pi/ops/cache/summary",
    "/pi/ops/coverage",
    "/pi/ops/freshness",
    "/pi/ops/warming",
    "/pi/ops/jobs",
    "/pi/ops/readiness",
    "/pi/ops/mcp",
    "/pi/ops/plan-limited",
)
WIDGET_IDS = (
    "adv_set_cache",
    "ops_cache_kpis",
    "ops_coverage",
    "ops_freshness",
    "ops_warming",
    "ops_jobs",
    "ops_readiness",
    "ops_mcp",
    "pi_plan_blocked",
)


class _SqliteMysqlShim:
    """A DB-API connection over SQLite that accepts pymysql ``%s`` markers."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.closed = False

    def cursor(self) -> Any:
        shim = self

        class _Cursor:
            def __init__(self) -> None:
                self._cur = shim.conn.cursor()

            @property
            def description(self) -> Any:
                return self._cur.description

            def execute(self, sql: str, params: Any = ()) -> None:
                self._cur.execute(sql.replace("%s", "?"), tuple(params))

            def fetchall(self) -> list[Any]:
                return self._cur.fetchall()

            def close(self) -> None:
                self._cur.close()

        return _Cursor()

    def rollback(self) -> None:
        self.conn.rollback()

    def close(self) -> None:
        self.closed = True


def _ts(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _cache_db() -> sqlite3.Connection:
    """Synthetic cache: fresh EOD prices, stale quotes, empty news."""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    for table in (
        "equity_historical",
        "equity_quote",
        "income_statement",
        "balance_sheet",
        "cash_flow",
        "key_metrics",
        "company_news",
        "earnings_call_transcript",
    ):
        conn.execute(f"CREATE TABLE {table} (id INTEGER, cached_at TEXT)")
    rows = {
        # 4 rows, 3 within the 72 h EOD SLA, newest 2 h old.
        "equity_historical": [2, 10, 30, 100],
        # 2 rows, both older than the 1 h quote SLA.
        "equity_quote": [5, 6],
        "income_statement": [24],
        "balance_sheet": [24, 400],
    }
    for table, ages in rows.items():
        conn.executemany(
            f"INSERT INTO {table} VALUES (?, ?)",
            [(i, _ts(age)) for i, age in enumerate(ages)],
        )
    conn.commit()
    return conn


def _no_read_only(_conn: Any, _timeout_ms: int) -> None:
    """SQLite has no MySQL session statements; the MySQL path is tested apart."""


@pytest.fixture
def cache_conn() -> sqlite3.Connection:
    return _cache_db()


def _jobs_db(path: Path, *, heartbeat_age_s: float = 10, failed: bool = True) -> Path:
    # pylint: disable=import-outside-toplevel
    from openbb_core.app.jobs.sqlite_store import SqliteJobStore

    store = SqliteJobStore(path)
    store.initialize()
    store.close()
    conn = sqlite3.connect(path)
    iso = lambda moment: moment.isoformat()  # noqa: E731
    conn.execute(
        "INSERT INTO job_schedule (job_name, handler_version, enabled, max_attempts,"
        " retry_backoff_seconds, overlap_policy, next_run_at, updated_at)"
        " VALUES ('portfolio.position_history', 1, 1, 3, 60, 'skip', ?, ?)",
        (iso(NOW + timedelta(hours=13)), iso(NOW)),
    )
    runs = [
        ("run-1", "succeeded", NOW - timedelta(hours=3), 41),
        ("run-2", "running", NOW - timedelta(minutes=6), None),
        ("run-3", "queued", NOW - timedelta(minutes=1), None),
    ]
    if failed:
        runs.append(("run-4", "failed", NOW - timedelta(hours=2), 5))
    for run_id, status, created, duration in runs:
        finished = created + timedelta(seconds=duration) if duration else None
        conn.execute(
            "INSERT INTO job_run (run_id, job_name, handler_version, source, status,"
            " params_json, attempt, max_attempts, worker_id, heartbeat_at,"
            " created_at, updated_at, started_at, finished_at, error_type,"
            " error_message) VALUES (?, 'portfolio.position_history', 1,"
            " 'schedule', ?, '{}', 1, 3, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                status,
                "w-1" if status == "running" else None,
                (
                    iso(NOW - timedelta(seconds=heartbeat_age_s))
                    if status == "running"
                    else None
                ),
                iso(created),
                iso(created),
                iso(created),
                iso(finished) if finished else None,
                "TimeoutError" if status == "failed" else None,
                "secret detail host=db.internal" if status == "failed" else None,
            ),
        )
    conn.execute(
        "INSERT INTO job_worker VALUES ('w-1', 1, 'worker-host.internal', ?, ?)",
        (iso(NOW - timedelta(hours=1)), iso(NOW - timedelta(seconds=heartbeat_age_s))),
    )
    conn.commit()
    conn.close()
    return path


def _warming_root(root: Path, outcome: str = "OK", hours_ago: float = 5) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    ended = (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
    (root / "status.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "outcome": outcome,
                "run_id": "run-abc",
                "ended_utc": ended,
                "data_status": "VALIDATED",
                "last_successful_sync_session": "2026-12-04",
            }
        ),
        encoding="utf-8",
    )
    return root


def _sources(tmp_path: Path, cache_conn: sqlite3.Connection, **over: Any) -> Any:
    base: dict[str, Any] = {
        "connect": lambda: _SqliteMysqlShim(cache_conn),
        "read_only": _no_read_only,
        "jobs_db": _jobs_db(tmp_path / "jobs.db"),
        "warming_root": _warming_root(tmp_path / "fmp-sync"),
        "mcp_targets": (("openbb-mcp", "http://mcp.example.invalid:8001/mcp"),),
        "probe": lambda _url: (200, 12.0),
        "now": lambda: NOW,
        "sla": dict(ops_sources.DEFAULT_SLA_HOURS),
        "sla_error": None,
    }
    base.update(over)
    return ops_sources.Sources(**base)


@pytest.fixture
def authed(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", TOKEN)
    ops_sources.clear_cache()
    return TestClient(app)


@pytest.fixture
def wired(monkeypatch, tmp_path, cache_conn, authed) -> TestClient:
    sources = _sources(tmp_path, cache_conn)
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    return authed


# --- Family stats against the synthetic fixture ------------------------------


def _by_family(stats: ops_sources.CacheStats) -> dict[str, ops_sources.FamilyStat]:
    return {f.key: f for f in stats.families}


def test_family_counts_and_freshness_match_the_fixture(cache_conn):
    stats = ops_sources.family_stats(
        lambda: _SqliteMysqlShim(cache_conn),
        _no_read_only,
        now=NOW,
        sla=ops_sources.DEFAULT_SLA_HOURS,
    )
    fam = _by_family(stats)
    eod = fam["eod_prices"]
    assert (eod.rows, eod.fresh_rows, eod.state) == (4, 3, "fresh")
    assert eod.age_hours == pytest.approx(2.0)
    quotes = fam["quotes"]
    assert (quotes.rows, quotes.fresh_rows, quotes.state) == (2, 0, "stale")
    fundamentals = fam["fundamentals"]
    # income 1 + balance 2 (one 400 h old, outside the 168 h SLA).
    assert (fundamentals.rows, fundamentals.fresh_rows) == (3, 2)
    assert fundamentals.state == "fresh"
    # An observed empty table is a real zero, not unknown.
    news = fam["news"]
    assert (news.rows, news.state) == (0, "empty")


def test_missing_tables_are_unavailable_not_zero(cache_conn):
    fam = _by_family(
        ops_sources.family_stats(
            lambda: _SqliteMysqlShim(cache_conn),
            _no_read_only,
            now=NOW,
            sla=ops_sources.DEFAULT_SLA_HOURS,
        )
    )
    # No ownership tables exist in the fixture.
    own = fam["ownership"]
    assert own.rows is None and own.fresh_rows is None
    assert own.state == "unavailable"
    assert own.reason == "TABLE_MISSING"


def test_plan_limited_family_is_labelled(cache_conn):
    fam = _by_family(
        ops_sources.family_stats(
            lambda: _SqliteMysqlShim(cache_conn),
            _no_read_only,
            now=NOW,
            sla=ops_sources.DEFAULT_SLA_HOURS,
        )
    )
    assert fam["transcripts"].state == "plan-limited"
    assert fam["transcripts"].rows == 0


def test_database_down_is_unavailable_with_reason():
    class Down(Exception):
        pass

    def connect() -> Any:
        raise Down(2003, "Can't connect to MySQL server on 'db.internal'")

    stats = ops_sources.family_stats(
        connect, _no_read_only, now=NOW, sla=ops_sources.DEFAULT_SLA_HOURS
    )
    assert stats.error == "MYSQL_UNAVAILABLE"
    assert all(f.state == "unavailable" and f.rows is None for f in stats.families)


def test_mysql_session_is_read_only_and_utc():
    seen: list[str] = []

    class Conn:
        def cursor(self) -> Any:
            class C:
                def execute(self, sql, params=()):
                    seen.append(sql % tuple(params) if params else sql)

                def close(self):
                    pass

            return C()

    ops_sources.mysql_read_only(Conn(), 5000)
    assert seen[0] == "SET SESSION TRANSACTION READ ONLY"
    assert "START TRANSACTION READ ONLY" in seen
    assert any("time_zone" in s for s in seen)


def test_stats_sql_uses_only_allowlisted_tables():
    for family in ops_sources.FAMILIES:
        for table in family.tables:
            assert table in ops_sources.STATS_SQL
    assert all("cached_at" in sql for sql in ops_sources.STATS_SQL.values())


# --- SLA config ----------------------------------------------------------------


def test_sla_file_overrides_defaults(tmp_path):
    path = tmp_path / "sla.csv"
    path.write_text("family,sla_hours\nquotes,4\n", encoding="utf-8")
    sla = ops_sources.load_sla(path)
    assert sla["quotes"] == 4
    assert sla["eod_prices"] == ops_sources.DEFAULT_SLA_HOURS["eod_prices"]


@pytest.mark.parametrize(
    "text",
    [
        "family,hours\nquotes,4\n",  # wrong header
        "family,sla_hours\nunknown_family,4\n",
        "family,sla_hours\nquotes,0\n",
        "family,sla_hours\nquotes,abc\n",
        "family,sla_hours\nquotes,4\nquotes,5\n",
        "family,sla_hours\nquotes,4,extra\n",
    ],
)
def test_bad_sla_file_is_rejected(tmp_path, text):
    path = tmp_path / "sla.csv"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ops_sources.SlaConfigError):
        ops_sources.load_sla(path)


def test_bad_sla_file_makes_coverage_unavailable(
    monkeypatch, tmp_path, cache_conn, authed
):
    sources = _sources(tmp_path, cache_conn, sla_error="SLA_CONFIG_INVALID")
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    resp = authed.get("/pi/ops/coverage", headers=AUTH)
    assert resp.status_code == 200
    rows = resp.json()
    assert rows[0]["state"] == "unavailable"
    assert "SLA_CONFIG_INVALID" in rows[0]["reason"]


def test_sla_template_matches_the_defaults():
    template = (
        Path(__file__).resolve().parents[5]
        / "deploy"
        / "docker"
        / "advisor-templates"
        / "ops_freshness_sla.csv"
    )
    assert ops_sources.load_sla(template) == ops_sources.DEFAULT_SLA_HOURS


# --- Token gate ------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_403_without_or_with_a_wrong_token(wired, route):
    assert wired.get(route).status_code == 403
    assert wired.get(route, headers={"Authorization": "Bearer nope"}).status_code == 403
    assert wired.get(route, headers=AUTH).status_code == 200


@pytest.mark.parametrize("route", ROUTES)
def test_routes_are_blocked_without_a_server_token(monkeypatch, route):
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", "")

    def boom() -> Any:
        raise AssertionError("sources must not be read when blocked")

    monkeypatch.setattr(ops_health, "sources", boom)
    resp = TestClient(app).get(route, headers=AUTH)
    assert resp.status_code == 200
    assert "blocked" in resp.text.lower()
    assert resp.headers["x-pi-data-state"] == "unavailable"


# --- Widgets ---------------------------------------------------------------------


def test_coverage_rows(wired):
    rows = {r["family"]: r for r in wired.get("/pi/ops/coverage", headers=AUTH).json()}
    assert rows["EOD prices"]["rows"] == 4
    assert rows["EOD prices"]["fresh_pct"] == pytest.approx(0.75)
    assert rows["Quotes"]["state"].endswith("stale")
    assert rows["13F / ownership"]["rows"] is None
    assert rows["News"]["rows"] == 0
    assert rows["News"]["fresh_pct"] is None


def test_cache_kpis(wired):
    cards = {
        c["label"]: c["value"]
        for c in wired.get("/pi/ops/cache/kpis", headers=AUTH).json()
    }
    # eod 3 + quotes 0 + fundamentals 2 fresh of 9 known rows.
    assert cards["Fresh rows (within SLA)"] == "55.6%"
    # Ownership, ETF holdings and calendars have no tables: unknown, never 0.
    assert cards["Families with data"] == "3 / 8 (3 unknown)"
    assert cards["Stale families"] == "1 (3 unknown)"
    assert cards["Plan-limited endpoints"] == str(
        len(ops_sources.plan_limited_registry())
    )
    assert cards["Jobs queue"] == "1 queued, 1 running"


def test_cache_summary(wired):
    cards = {
        c["label"]: c["value"]
        for c in wired.get("/pi/ops/cache/summary", headers=AUTH).json()
    }
    assert cards["EOD prices age"] == "2.0 h (fresh)"
    assert cards["Quotes age"] == "5.0 h (stale)"
    assert cards["Failed jobs (24h)"] == "1"
    assert cards["Price warming"] == "OK"


def test_freshness_chart(wired):
    fig = wired.get("/pi/ops/freshness", headers=AUTH).json()
    trace = fig["data"][0]
    assert trace["x"][:2] == ["EOD prices", "Quotes"]
    assert trace["y"][:2] == [75.0, 0.0]
    raw = wired.get("/pi/ops/freshness?raw=true", headers=AUTH).json()
    assert {r["family"] for r in raw} >= {"EOD prices", "Quotes"}


def test_jobs_rows_never_carry_error_text_or_hostnames(wired):
    resp = wired.get("/pi/ops/jobs", headers=AUTH)
    body = resp.text
    assert "secret detail" not in body and "internal" not in body
    rows = {r["run"]: r for r in resp.json() if r.get("run")}
    assert rows["run-4"]["state"] == "failed (TimeoutError)"
    assert rows["run-1"]["duration"] == "41s"
    assert rows["run-2"]["lease"] == "heartbeat 10s ago"


def test_jobs_store_missing_is_unavailable(monkeypatch, tmp_path, cache_conn, authed):
    sources = _sources(tmp_path, cache_conn, jobs_db=tmp_path / "absent.db")
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    rows = authed.get("/pi/ops/jobs", headers=AUTH).json()
    assert rows[0]["state"] == "unavailable"
    assert rows[0]["reason"] == "JOBS_STORE_MISSING"
    assert not (tmp_path / "absent.db").exists()


def test_jobs_store_is_opened_read_only(tmp_path):
    path = _jobs_db(tmp_path / "ro.db")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    before = path.read_bytes()
    jobs = ops_sources.jobs_status(path, now=NOW)
    assert jobs.error is None
    assert jobs.health.queued_runs == 1
    assert jobs.failed_24h == 1
    assert [r.job_name for r in jobs.schedules] == ["portfolio.position_history"]
    conn = sqlite3.connect(path)
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    conn.close()
    # No WAL switch, no schema writes, no sidecar files: the store is only read.
    assert mode == "delete"
    assert path.read_bytes() == before
    assert not (tmp_path / "ro.db-wal").exists()


def test_jobs_store_without_schema_is_unreadable_not_created(tmp_path):
    path = tmp_path / "empty.db"
    path.write_bytes(b"")
    jobs = ops_sources.jobs_status(path, now=NOW)
    assert jobs.error == "JOBS_STORE_UNREADABLE"
    assert path.read_bytes() == b""


def test_warming_rows(wired):
    rows = wired.get("/pi/ops/warming", headers=AUTH).json()
    prices = rows[0]
    assert prices["job"] == "fmp-sync prices"
    assert prices["state"] == "OK"
    assert prices["last"].startswith("2026-12-05T07:00")
    warmers = {r["job"]: r for r in rows[1:]}
    assert warmers["portfolio.position_history"]["next"].startswith("2026-12-06")


def test_warming_without_status_is_unavailable(tmp_path):
    rows = ops_sources.warming_status(tmp_path / "nothing", None, now=NOW)
    assert rows[0]["state"] == "unavailable"
    assert rows[0]["reason"] == "NO_WARMING_STATUS"


def test_mcp_rows_hide_urls(wired):
    resp = wired.get("/pi/ops/mcp", headers=AUTH)
    assert "example.invalid" not in resp.text
    row = resp.json()[0]
    assert row["server"] == "openbb-mcp"
    assert row["state"] == "reachable"
    assert row["tools"] is None


def test_mcp_unreachable_and_unconfigured(monkeypatch, tmp_path, cache_conn, authed):
    sources = _sources(tmp_path, cache_conn, probe=lambda _url: (None, None))
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    row = authed.get("/pi/ops/mcp", headers=AUTH).json()[0]
    assert row["state"] == "unavailable"
    assert row["reason"] == "UNREACHABLE"
    sources = _sources(tmp_path / "second", cache_conn, mcp_targets=())
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    ops_sources.clear_cache()
    row = authed.get("/pi/ops/mcp", headers=AUTH).json()[0]
    assert row["state"] == "unknown"
    assert row["reason"] == "MCP_TARGETS_NOT_CONFIGURED"


def test_parse_mcp_targets_rejects_bad_entries():
    assert ops_sources.parse_mcp_targets("a=http://x:1/mcp;b=https://y/mcp") == (
        ("a", "http://x:1/mcp"),
        ("b", "https://y/mcp"),
    )
    for bad in ("a=file:///etc/passwd", "a b=http://x", "a=http://x;a=http://y"):
        with pytest.raises(ValueError):
            ops_sources.parse_mcp_targets(bad)


# --- Readiness -------------------------------------------------------------------


def _readiness(client: TestClient) -> dict[str, dict[str, Any]]:
    return {r["check"]: r for r in client.get("/pi/ops/readiness", headers=AUTH).json()}


def test_readiness_not_ready_when_a_check_fails_though_process_is_up(wired):
    rows = _readiness(wired)
    assert rows["Backend process"]["result"].startswith("✅")
    # The synthetic quotes family is stale and a job failed in the last 24 h.
    assert rows["Verdict"]["result"] == "❌ not ready"


def test_readiness_ready_when_every_required_check_passes(
    monkeypatch, tmp_path, authed
):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    for family in ops_sources.FAMILIES:
        for table in family.tables:
            conn.execute(f"CREATE TABLE {table} (id INTEGER, cached_at TEXT)")
            conn.execute(f"INSERT INTO {table} VALUES (1, ?)", (_ts(0.1),))
    sources = _sources(
        tmp_path,
        conn,
        jobs_db=_jobs_db(tmp_path / "ok-jobs.db", failed=False),
    )
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    rows = _readiness(authed)
    assert rows["Verdict"]["result"] == "✅ ready", rows


def test_readiness_not_ready_when_worker_heartbeat_is_stale(
    monkeypatch, tmp_path, cache_conn, authed
):
    sources = _sources(
        tmp_path,
        cache_conn,
        jobs_db=_jobs_db(tmp_path / "stale.db", heartbeat_age_s=3600, failed=False),
    )
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    rows = _readiness(authed)
    assert rows["Jobs worker"]["result"].startswith("❌")
    assert rows["Verdict"]["result"] == "❌ not ready"


def test_readiness_unknown_when_database_is_down(monkeypatch, tmp_path, authed):
    def connect() -> Any:
        raise OSError(2003, "down")

    sources = _sources(tmp_path, sqlite3.connect(":memory:"), connect=connect)
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    rows = _readiness(authed)
    assert rows["Cache database"]["result"].startswith("⚪")
    assert rows["Verdict"]["result"] != "✅ ready"


def test_readiness_survives_an_odd_warming_outcome(
    monkeypatch, tmp_path, cache_conn, authed
):
    sources = _sources(
        tmp_path,
        cache_conn,
        warming_root=_warming_root(tmp_path / "odd", outcome="not a code token!"),
    )
    monkeypatch.setattr(ops_health, "sources", lambda: sources)
    resp = authed.get("/pi/ops/readiness", headers=AUTH)
    assert resp.status_code == 200
    rows = {r["check"]: r for r in resp.json()}
    assert rows["Price warming"]["evidence"] == "OUTCOME_INVALID"


# --- Plan-limited ------------------------------------------------------------------


def test_plan_limited_markdown_lists_the_registry(wired):
    text = wired.get("/pi/ops/plan-limited", headers=AUTH).json()
    assert "EarningsCallTranscript" in text
    assert "#199" in text  # the registry may be stale
    assert "Unavailable" in text


# --- Manifest --------------------------------------------------------------------


def test_widgets_manifest_declares_the_nine_ops_widgets():
    manifest = json.loads(
        (Path(ops_health.__file__).parent / "widgets.json").read_text("utf-8")
    )
    endpoints = {manifest[w]["endpoint"] for w in WIDGET_IDS}
    assert endpoints == {r.lstrip("/") for r in ROUTES}
    for wid in WIDGET_IDS:
        assert "MOCK" not in manifest[wid]["name"]
