"""Statement caches keep history; durable readers refresh, never expire (#1302, #1303).

Hermetic: ``execute_query`` / ``execute_many`` are replaced by a SQLite double
that accepts the MySQL dialect the provider emits (``ON DUPLICATE KEY UPDATE
c = VALUES(c)``, ``INSERT IGNORE``, ``ALTER TABLE .. ADD UNIQUE KEY``,
``information_schema.STATISTICS``) and returns dict rows for SELECTs and
``rowcount`` otherwise, like the real seam. No MySQL connection is opened.

The FMP records are the real recorded AAPL balance-sheet payload from the
provider's VCR cassette (rule R1), re-dated to build annual and quarterly
history.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from openbb_fmp.models.balance_sheet import FMPBalanceSheetQueryParams
from openbb_fmp.models.key_metrics import FMPKeyMetricsQueryParams
from openbb_fmp_cached.models import balance_sheet, key_metrics
from openbb_fmp_cached.utils import database, durable_cache

CASSETTE = (
    Path(__file__).parent
    / "record/http/test_fmp_cached_fetchers"
    / "test_fmp_cached_balance_sheet_fetcher_urllib3_v2.yaml"
)


STATEMENT_DDL = """
CREATE TABLE IF NOT EXISTS {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT, date TEXT, period TEXT, currency TEXT,
    total_assets REAL, total_liabilities REAL, total_equity REAL,
    market_cap REAL, data_json TEXT,
    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    is_valid BOOLEAN DEFAULT 1
)
"""


@pytest.fixture
def seam(monkeypatch, mysqlish_seam):
    db = mysqlish_seam
    for module in (durable_cache, database):
        monkeypatch.setattr(module, "execute_query", db)
    monkeypatch.setattr(durable_cache, "execute_many", db.many)
    durable_cache._reset_statement_key_flags_for_tests()
    yield db
    durable_cache._reset_statement_key_flags_for_tests()


def _ago(**kw) -> str:
    """A timestamp on the database clock (the SQLite seam runs in UTC)."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return (now - timedelta(**kw)).isoformat(sep=" ", timespec="seconds")


@pytest.fixture(scope="module")
def recorded_fy() -> dict[str, Any]:
    """The real AAPL FY balance-sheet record from the recorded cassette."""
    doc = yaml.safe_load(CASSETTE.read_text(encoding="utf-8"))
    for interaction in doc["interactions"]:
        body = interaction["response"]["body"]["string"]
        raw = body if isinstance(body, bytes) else body.encode()
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
        records = json.loads(raw)
        if isinstance(records, list) and records:
            return records[0]
    raise AssertionError("cassette holds no balance-sheet record")


def _variant(base: dict, period: str, date: str, assets: float) -> dict:
    rec = dict(base)
    # FMP's fiscalYear identifies the fiscal period across date corrections.
    rec.update(period=period, date=date, totalAssets=assets, fiscalYear=date[:4])
    return rec


# ---------------------------------------------------------------------------
# Migration: UNIQUE (symbol, period, date), duplicates removed newest-wins.
# ---------------------------------------------------------------------------


def _seed_duplicates(db: MySqlishSeam, table: str = "balance_sheet") -> None:
    db.conn.executescript(STATEMENT_DDL.format(name=table))
    insert = (
        f"INSERT INTO {table} (symbol, date, period, data_json, cached_at) "
        "VALUES (?, ?, ?, ?, ?)"
    )
    db.conn.executemany(
        insert,
        [
            ("AAPL", "2025-09-27", "FY", '{"v": "old"}', "2026-01-01 00:00:00"),
            ("AAPL", "2025-09-27", "FY", '{"v": "new"}', "2026-02-01 00:00:00"),
            ("AAPL", "2025-09-27", "FY", '{"v": "mid"}', "2026-01-15 00:00:00"),
            # Same cached_at: the higher id wins.
            ("AAPL", "2025-06-28", "Q3", '{"v": "tie-a"}', "2026-01-01 00:00:00"),
            ("AAPL", "2025-06-28", "Q3", '{"v": "tie-b"}', "2026-01-01 00:00:00"),
            # Same date, different period: both kept.
            ("AAPL", "2025-09-27", "Q4", '{"v": "q4"}', "2026-01-01 00:00:00"),
            ("MSFT", "2025-06-30", "FY", '{"v": "msft"}', "2026-01-01 00:00:00"),
        ],
    )
    db.conn.commit()


def test_migration_dedupes_newest_wins_and_adds_the_key(seam):
    _seed_duplicates(seam)

    assert durable_cache.ensure_statement_history_key("balance_sheet") is True

    kept = seam.rows("SELECT symbol, period, date, data_json FROM balance_sheet")
    assert sorted(json.loads(r["data_json"])["v"] for r in kept) == [
        "msft",
        "new",
        "q4",
        "tie-b",
    ]
    assert durable_cache._has_history_key("balance_sheet")
    recorded = seam.rows("SELECT version FROM schema_version")
    assert recorded == [
        {"version": durable_cache.statement_migration_version("balance_sheet")}
    ]


def test_migration_is_idempotent(seam):
    _seed_duplicates(seam)
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    durable_cache._reset_statement_key_flags_for_tests()
    before = seam.rows("SELECT * FROM balance_sheet ORDER BY id")

    assert durable_cache.ensure_statement_history_key("balance_sheet")
    # Recorded in schema_version: the second run touches nothing.
    assert seam.rows("SELECT * FROM balance_sheet ORDER BY id") == before
    assert not any(s.lstrip().startswith("DELETE") for s in seam.statements[-3:])


def test_migration_reruns_safely_when_not_recorded(seam):
    """Key already present but schema_version lost: no ALTER, nothing deleted."""
    _seed_duplicates(seam)
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    seam.conn.execute("DELETE FROM schema_version")
    seam.conn.commit()
    durable_cache._reset_statement_key_flags_for_tests()
    count = len(seam.rows("SELECT id FROM balance_sheet"))

    assert durable_cache.ensure_statement_history_key("balance_sheet")
    assert len(seam.rows("SELECT id FROM balance_sheet")) == count


def test_existing_equivalent_unique_key_is_accepted(seam):
    """balance_sheet's DDL already has UNIQUE (symbol, date, period)."""
    seam.conn.executescript(
        STATEMENT_DDL.format(name="balance_sheet")
        + ";CREATE UNIQUE INDEX unique_symbol_date_period "
        "ON balance_sheet (symbol, date, period);"
    )
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    assert not any("ALTER TABLE" in s for s in seam.statements)


def test_migration_failure_blocks_writes_and_logs(seam, monkeypatch, caplog):
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))

    def broken(table):
        raise RuntimeError("lost connection")

    monkeypatch.setattr(durable_cache, "_dedupe_statement_rows", broken)
    with caplog.at_level(logging.WARNING, logger=durable_cache.__name__):
        assert durable_cache.ensure_statement_history_key("balance_sheet") is False
    assert any("history-key migration failed" in r.getMessage() for r in caplog.records)
    assert seam.rows("SELECT name FROM sqlite_master WHERE name='schema_version'")
    assert seam.rows("SELECT * FROM schema_version") == []


# ---------------------------------------------------------------------------
# Upsert keeps history; restatements overwrite one period.
# ---------------------------------------------------------------------------


def _cols() -> list[str]:
    return ["symbol", "date", "period", "total_assets", "data_json"]


def _row(period: str, date: str, assets: float) -> dict[str, Any]:
    return {
        "symbol": "AAPL",
        "date": date,
        "period": period,
        "total_assets": assets,
        "data_json": json.dumps({"period": period, "date": date, "a": assets}),
    }


def test_upsert_adds_new_periods_overwrites_restated_and_keeps_older(seam):
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    durable_cache.upsert_statement_rows(
        "balance_sheet",
        [_row("FY", "2024-09-28", 1.0), _row("FY", "2023-09-30", 2.0)],
        columns=_cols(),
    )

    durable_cache.upsert_statement_rows(
        "balance_sheet",
        [_row("FY", "2025-09-27", 3.0), _row("FY", "2024-09-28", 9.0)],
        columns=_cols(),
    )

    got = seam.rows("SELECT date, total_assets FROM balance_sheet ORDER BY date DESC")
    assert got == [
        {"date": "2025-09-27", "total_assets": 3.0},
        {"date": "2024-09-28", "total_assets": 9.0},
        {"date": "2023-09-30", "total_assets": 2.0},
    ]


def test_upsert_skips_unkeyable_rows_loudly(seam, caplog):
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    with caplog.at_level(logging.WARNING, logger=durable_cache.__name__):
        durable_cache.upsert_statement_rows(
            "balance_sheet",
            [_row("FY", "2025-09-27", 1.0), _row("", "2024-09-28", 2.0)],
            columns=_cols(),
        )
    assert len(seam.rows("SELECT id FROM balance_sheet")) == 1
    assert any("skipped 1 of 2" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Reader: limit rows for the period AND newest copy within the interval.
# ---------------------------------------------------------------------------


def _seed_rows(db, rows):
    db.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    db.conn.executemany(
        "INSERT INTO balance_sheet (symbol, date, period, data_json, cached_at) "
        "VALUES ('AAPL', ?, ?, ?, ?)",
        [(d, p, json.dumps({"date": d, "period": p}), c) for d, p, c in rows],
    )
    db.conn.commit()


ANNUAL = (("FY",), 2)


def test_reader_needs_limit_rows_for_the_period(seam):
    _seed_rows(
        seam,
        [
            ("2025-09-27", "FY", _ago(hours=1)),
            ("2025-06-28", "Q3", _ago(hours=1)),
            ("2025-03-29", "Q2", _ago(hours=1)),
        ],
    )
    quarter_set = ("Q1", "Q2", "Q3", "Q4")
    seam.mark_fetched("balance_sheet", "AAPL", ("FY",), 2, 2)
    seam.mark_fetched("balance_sheet", "AAPL", quarter_set, 2, 2)
    read = durable_cache.read_statement_cache
    # Only one FY row stored although the last fetch returned two.
    assert read("balance_sheet", "AAPL", [ANNUAL], timedelta(days=1)) is None
    quarters = read(
        "balance_sheet", "AAPL", [(("Q1", "Q2", "Q3", "Q4"), 2)], timedelta(days=1)
    )
    assert [r["period"] for r in quarters] == ["Q3", "Q2"]


def test_reader_refreshes_after_the_interval_but_keeps_rows(seam):
    _seed_rows(
        seam,
        [
            ("2025-09-27", "FY", _ago(days=3)),
            ("2024-09-28", "FY", _ago(days=3)),
        ],
    )
    read = durable_cache.read_statement_cache
    assert read("balance_sheet", "AAPL", [ANNUAL], timedelta(days=1)) is None
    stale = read("balance_sheet", "AAPL", [ANNUAL], timedelta(days=1), allow_stale=True)
    assert [r["date"] for r in stale] == ["2025-09-27", "2024-09-28"]


@pytest.mark.parametrize(
    "period, expected",
    [
        ("annual", ("FY",)),
        ("fy", ("FY",)),
        ("quarter", ("Q1", "Q2", "Q3", "Q4")),
        ("q2", ("Q2",)),
        ("ttm", ("TTM",)),
    ],
)
def test_query_period_maps_to_fmp_period_labels(period, expected):
    assert durable_cache.statement_periods(period) == expected


def test_recorded_fmp_annual_rows_are_labelled_fy(recorded_fy):
    """Seam contract: FMP labels annual rows FY, not 'annual' (R4)."""
    assert recorded_fy["period"] == "FY"
    assert {"symbol", "date", "period"} <= set(recorded_fy)


# ---------------------------------------------------------------------------
# End to end through the balance-sheet fetcher (#1303 regression).
# ---------------------------------------------------------------------------


class FakeFMP:
    """Upstream double returning recorded-shape records per period."""

    def __init__(self, base: dict) -> None:
        self.annual = [
            _variant(base, "FY", f"{y}-09-27", float(y)) for y in (2025, 2024, 2023)
        ]
        self.quarter = [
            _variant(base, q, d, 1.0)
            for q, d in (
                ("Q4", "2025-09-27"),
                ("Q3", "2025-06-28"),
                ("Q2", "2025-03-29"),
            )
        ]
        self.calls: list[str] = []
        self.fail = False

    async def __call__(self, query, credentials, **kwargs):
        self.calls.append(str(query.period))
        if self.fail:
            raise RuntimeError("upstream down (detail: leak-canary-7f3a)")
        rows = self.annual if query.period == "annual" else self.quarter
        return [dict(r) for r in rows[: query.limit or 5]]


@pytest.fixture
def fetcher(seam, monkeypatch, recorded_fy):
    fake = FakeFMP(recorded_fy)
    monkeypatch.setattr(balance_sheet, "init_database", lambda: None)
    monkeypatch.setattr(
        balance_sheet,
        "create_balance_sheet_table",
        lambda: seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet")),
    )
    monkeypatch.setattr(
        balance_sheet.FMPBalanceSheetFetcher, "aextract_data", staticmethod(fake)
    )
    return fake


def _bs(period: str, limit: int) -> list[dict]:
    query = FMPBalanceSheetQueryParams(symbol="AAPL", period=period, limit=limit)
    return asyncio.run(
        balance_sheet.FMPCachedBalanceSheetFetcher.aextract_data(
            query, {"fmp_api_key": "fake"}
        )
    )


def test_alternating_annual_and_quarter_keep_each_others_history(seam, fetcher):
    annual = _bs("annual", 3)
    quarter = _bs("quarter", 3)
    assert fetcher.calls == ["annual", "quarter"]

    # Both period sets are now stored side by side and served from cache.
    again_annual = _bs("annual", 3)
    again_quarter = _bs("quarter", 3)
    assert fetcher.calls == ["annual", "quarter"], "second round must hit the cache"
    assert [r["date"] for r in again_annual] == [r["date"] for r in annual]
    assert [r["period"] for r in again_quarter] == [r["period"] for r in quarter]
    assert len(seam.rows("SELECT id FROM balance_sheet")) == 6


def test_cache_with_fewer_than_limit_rows_refetches(seam, fetcher):
    _bs("annual", 1)
    _bs("annual", 3)
    assert fetcher.calls == ["annual", "annual"]
    assert len(_bs("annual", 3)) == 3
    assert fetcher.calls == ["annual", "annual"]


def test_refresh_keeps_older_periods(seam, fetcher):
    _bs("annual", 3)
    seam.conn.execute("UPDATE balance_sheet SET cached_at = ?", (_ago(days=2),))
    seam.age_fetches(_ago(days=2))
    seam.conn.commit()
    fetcher.annual = fetcher.annual[:1]  # FMP now returns only the latest year

    _bs("annual", 1)

    assert len(seam.rows("SELECT id FROM balance_sheet WHERE period = 'FY'")) == 3


def test_fmp_failure_serves_stored_rows_with_warning(seam, fetcher, caplog):
    _bs("annual", 3)
    seam.conn.execute("UPDATE balance_sheet SET cached_at = ?", (_ago(days=2),))
    seam.age_fetches(_ago(days=2))
    seam.conn.commit()
    fetcher.fail = True

    with caplog.at_level(logging.WARNING):
        rows = _bs("annual", 3)

    assert [r["date"] for r in rows] == ["2025-09-27", "2024-09-27", "2023-09-27"]
    messages = [r.getMessage() for r in caplog.records]
    assert any("serving the last stored rows for AAPL" in m for m in messages)
    assert not any("leak-canary-7f3a" in m for m in messages), "upstream text leaked"


def test_fmp_failure_with_nothing_stored_raises(seam, fetcher):
    fetcher.fail = True
    with pytest.raises(RuntimeError):
        _bs("annual", 3)


def test_writes_are_skipped_when_the_key_is_missing(seam, fetcher, monkeypatch):
    monkeypatch.setattr(
        balance_sheet, "ensure_statement_history_key", lambda table: False
    )
    rows = _bs("annual", 3)
    assert len(rows) == 3, "fresh data is still returned"
    assert seam.rows("SELECT id FROM balance_sheet") == []


def test_replace_rows_is_not_used_by_statement_stores():
    import importlib

    for name in (
        "balance_sheet",
        "cash_flow",
        "income_statement",
        "key_metrics",
        "financial_ratios",
    ):
        mod = importlib.import_module(f"openbb_fmp_cached.models.{name}")
        assert not hasattr(mod, "replace_rows"), name


# ---------------------------------------------------------------------------
# Key metrics: TTM rows are stored under period TTM beside the periodic rows.
# ---------------------------------------------------------------------------


def test_key_metrics_ttm_and_periodic_rows_coexist(seam, monkeypatch):
    calls = []

    async def upstream(query, credentials, **kwargs):
        calls.append(query.ttm)
        today = datetime.now().date().isoformat()
        rows = [
            {"symbol": "AAPL", "date": today, "fiscal_period": "TTM", "marketCap": 3.0}
        ]
        if query.ttm != "only":
            rows += [
                {
                    "symbol": "AAPL",
                    "date": "2025-09-27",
                    "period": "FY",
                    "marketCap": 2.0,
                },
                {
                    "symbol": "AAPL",
                    "date": "2024-09-28",
                    "period": "FY",
                    "marketCap": 1.0,
                },
            ]
        return rows

    monkeypatch.setattr(key_metrics, "init_database", lambda: None)
    monkeypatch.setattr(
        key_metrics,
        "create_key_metrics_table",
        lambda: seam.conn.executescript(STATEMENT_DDL.format(name="key_metrics")),
    )
    monkeypatch.setattr(
        key_metrics.FMPKeyMetricsFetcher, "aextract_data", staticmethod(upstream)
    )

    def run(ttm, limit=None):
        query = FMPKeyMetricsQueryParams(symbol="AAPL", ttm=ttm, limit=limit)
        return asyncio.run(
            key_metrics.FMPCachedKeyMetricsFetcher.aextract_data(
                query, {"fmp_api_key": "fake"}
            )
        )

    run("include", 2)
    only = run("only")
    assert calls == ["include"], "TTM row stored by the include call answers 'only'"
    assert [r.get("fiscal_period") for r in only] == ["TTM"]
    periodic = run("exclude", 2)
    assert calls == ["include"]
    assert [r["date"] for r in periodic] == ["2025-09-27", "2024-09-28"]


# ---------------------------------------------------------------------------
# Review round 1 (#1406)
# ---------------------------------------------------------------------------

RATIOS_DDL = """
CREATE TABLE IF NOT EXISTS financial_ratios (
    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, date TEXT, period TEXT,
    currency TEXT, pe_ratio REAL, pb_ratio REAL, debt_to_equity REAL,
    current_ratio REAL, roe REAL, roa REAL, data_json TEXT,
    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, is_valid BOOLEAN DEFAULT 1
)
"""


def test_ratios_keep_their_currency_key_and_multi_currency_rows(seam):
    """Item 1: financial_ratios keeps (symbol, date, period, currency)."""
    seam.conn.executescript(RATIOS_DDL)
    seam.conn.executemany(
        "INSERT INTO financial_ratios (symbol, date, period, currency, data_json, "
        "cached_at) VALUES ('SHEL', '2025-12-31', 'FY', ?, '{}', ?)",
        [("USD", "2026-01-01 00:00:00"), ("EUR", "2026-01-01 00:00:00")],
    )
    seam.conn.commit()

    assert durable_cache.ensure_statement_history_key("financial_ratios")

    assert len(seam.rows("SELECT id FROM financial_ratios")) == 2
    indexes = seam._index_rows("financial_ratios")
    columns = {r["column_name"] for r in indexes}
    assert columns == {"symbol", "date", "period", "currency"}


def test_exhausted_history_is_served_from_cache(seam, fetcher):
    """Item 2: a company with fewer periods than limit is not refetched."""
    fetcher.annual = fetcher.annual[:2]  # FMP has only two years
    assert len(_bs("annual", 5)) == 2
    assert len(_bs("annual", 5)) == 2
    assert fetcher.calls == ["annual"], "short history must be answered by cache"


def test_exhausted_marker_expires_with_the_refresh_interval(seam, fetcher):
    fetcher.annual = fetcher.annual[:2]
    _bs("annual", 5)
    seam.conn.execute(
        "UPDATE fmp_statement_fetch_state SET fetched_at = ?", (_ago(days=3),)
    )
    seam.conn.commit()
    _bs("annual", 5)
    assert fetcher.calls == ["annual", "annual"]


def test_marker_from_a_smaller_request_is_not_exhaustion(seam, fetcher):
    """Asked for 1 and got 1: says nothing about whether 3 exist."""
    _bs("annual", 1)
    _bs("annual", 3)
    assert fetcher.calls == ["annual", "annual"]


def test_ttm_keeps_one_rolling_row_per_symbol(seam):
    """Item 4: daily TTM fetches leave exactly one TTM row."""
    seam.conn.executescript(STATEMENT_DDL.format(name="key_metrics"))
    assert durable_cache.ensure_statement_history_key("key_metrics")
    cols = ["symbol", "date", "period", "data_json"]
    for day in ("2026-11-26", "2026-11-27", "2026-11-28"):
        durable_cache.upsert_statement_rows(
            "key_metrics",
            [
                {"symbol": "AAPL", "date": day, "period": "TTM", "data_json": "{}"},
                {"symbol": "MSFT", "date": day, "period": "TTM", "data_json": "{}"},
                {
                    "symbol": "AAPL",
                    "date": "2025-09-27",
                    "period": "FY",
                    "data_json": "{}",
                },
            ],
            columns=cols,
        )
    got = seam.rows(
        "SELECT symbol, date, period FROM key_metrics ORDER BY symbol, period"
    )
    assert got == [
        {"symbol": "AAPL", "date": "2025-09-27", "period": "FY"},
        {"symbol": "AAPL", "date": "2026-11-28", "period": "TTM"},
        {"symbol": "MSFT", "date": "2026-11-28", "period": "TTM"},
    ]


def test_migration_failure_backs_off_and_logs_once(seam, monkeypatch, caplog):
    """Item 6: no self-join/ALTER on every request after a failure."""
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    attempts = []
    clock = [1000.0]

    def broken(table):
        attempts.append(table)
        raise RuntimeError("lock wait timeout")

    monkeypatch.setattr(durable_cache, "_dedupe_statement_rows", broken)
    monkeypatch.setattr(durable_cache.time, "monotonic", lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger=durable_cache.__name__):
        for _ in range(5):
            assert not durable_cache.ensure_statement_history_key("balance_sheet")
    assert attempts == ["balance_sheet"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "RuntimeError" in errors[0].getMessage()
    assert "lock wait timeout" not in caplog.text, "driver text must not be logged"

    clock[0] += durable_cache.MIGRATION_RETRY_SECONDS + 1
    assert not durable_cache.ensure_statement_history_key("balance_sheet")
    assert attempts == ["balance_sheet", "balance_sheet"]


def test_duplicate_key_name_without_our_columns_is_a_failure(seam, monkeypatch):
    """Item 9: after 1061 the key is re-checked, not assumed."""
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    real = durable_cache.execute_query

    def alter_says_1061(query, params=()):
        if query.lstrip().startswith("ALTER TABLE"):
            raise RuntimeError(1061, "Duplicate key name")
        return real(query, params)

    monkeypatch.setattr(durable_cache, "execute_query", alter_says_1061)
    assert durable_cache.ensure_statement_history_key("balance_sheet") is False


class MultiFMP:
    """Upstream double for several symbols; ``missing`` symbols get no rows."""

    def __init__(self, base: dict) -> None:
        self.base = base
        self.missing: set[str] = set()
        self.fail = False
        self.calls = 0

    async def __call__(self, query, credentials, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("upstream down")
        out = []
        for sym in query.symbol.split(","):
            if sym not in self.missing:
                rec = _variant(dict(self.base, symbol=sym), "FY", "2025-09-27", 1.0)
                out.append(rec)
        return out


@pytest.fixture
def multi(seam, monkeypatch, recorded_fy):
    fake = MultiFMP(recorded_fy)
    monkeypatch.setattr(balance_sheet, "init_database", lambda: None)
    monkeypatch.setattr(
        balance_sheet,
        "create_balance_sheet_table",
        lambda: seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet")),
    )
    monkeypatch.setattr(
        balance_sheet.FMPBalanceSheetFetcher, "aextract_data", staticmethod(fake)
    )
    return fake


def _bs_multi(symbols: str) -> list[dict]:
    query = FMPBalanceSheetQueryParams(symbol=symbols, period="annual", limit=1)
    return asyncio.run(
        balance_sheet.FMPCachedBalanceSheetFetcher.aextract_data(
            query, {"fmp_api_key": "fake"}
        )
    )


def test_multi_symbol_failure_with_an_uncovered_symbol_raises(seam, multi, caplog):
    """Round 2 item 4: AAPL stored, MSFT not; FMP fails -> the error stands."""
    _bs_multi("AAPL")
    seam.conn.execute("UPDATE balance_sheet SET cached_at = ?", (_ago(days=3),))
    seam.age_fetches(_ago(days=3))
    seam.conn.commit()
    multi.fail = True
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        _bs_multi("AAPL,MSFT")
    assert any("no fresh or stored rows for MSFT" in m for m in caplog.messages)


def test_multi_symbol_failure_with_a_cache_hit_still_raises(seam, multi):
    """A fresh AAPL hit does not cover MSFT, which has nothing stored."""
    _bs_multi("AAPL")
    multi.fail = True
    with pytest.raises(RuntimeError):
        _bs_multi("AAPL,MSFT")


def test_multi_symbol_failure_with_every_symbol_covered_serves(seam, multi, caplog):
    _bs_multi("AAPL,MSFT")
    seam.age_fetches(_ago(days=3))
    multi.fail = True
    with caplog.at_level(logging.WARNING):
        rows = _bs_multi("AAPL,MSFT")
    assert sorted(r["symbol"] for r in rows) == ["AAPL", "MSFT"]
    assert any(
        "serving the last stored rows for AAPL, MSFT" in m for m in caplog.messages
    )


def test_multi_symbol_failure_with_nothing_covered_raises(seam, multi):
    multi.fail = True
    with pytest.raises(RuntimeError):
        _bs_multi("AAPL,MSFT")


def test_symbol_missing_from_fmp_response_is_named(seam, multi, caplog):
    multi.missing = {"MSFT"}
    with caplog.at_level(logging.WARNING):
        rows = _bs_multi("AAPL,MSFT")
    assert [r["symbol"] for r in rows] == ["AAPL"]
    assert any("no fresh or stored rows for MSFT" in m for m in caplog.messages)


# ---------------------------------------------------------------------------
# Item 3: a cache hit returns as many rows as a miss would.
# ---------------------------------------------------------------------------


def _metrics_env(seam, monkeypatch, module, fetcher_cls, create, table, default):
    calls = []
    periodic = [
        {
            "symbol": "AAPL",
            "date": f"{y}-09-27",
            "period": "FY",
            "reportedCurrency": "USD",
        }
        for y in (2025, 2024, 2023, 2022, 2021, 2020)
    ]

    async def upstream(query, credentials, **kwargs):
        calls.append(query.limit)
        today = datetime.now().date().isoformat()
        ttm = {
            "symbol": "AAPL",
            "date": today,
            "fiscal_period": "TTM",
            "reportedCurrency": "USD",
        }
        n = query.limit if query.limit else default
        return [ttm] + periodic[:n]

    monkeypatch.setattr(module, "init_database", lambda: None)
    monkeypatch.setattr(
        module,
        create,
        lambda: seam.conn.executescript(
            RATIOS_DDL
            if table == "financial_ratios"
            else STATEMENT_DDL.format(name=table)
        ),
    )
    if hasattr(module, "ensure_financial_ratios_unique_index"):
        monkeypatch.setattr(
            module, "ensure_financial_ratios_unique_index", lambda: None
        )
    monkeypatch.setattr(fetcher_cls, "aextract_data", staticmethod(upstream))
    return calls


@pytest.mark.parametrize(
    "model, default", [("key_metrics", 1), ("financial_ratios", 5)]
)
def test_default_limit_cache_hit_matches_a_miss(seam, monkeypatch, model, default):
    from openbb_fmp.models.financial_ratios import FMPFinancialRatiosQueryParams
    from openbb_fmp_cached.models import financial_ratios

    if model == "key_metrics":
        module, cls, create = (
            key_metrics,
            key_metrics.FMPKeyMetricsFetcher,
            "create_key_metrics_table",
        )
        cached = key_metrics.FMPCachedKeyMetricsFetcher
        query = FMPKeyMetricsQueryParams(symbol="AAPL", ttm="include")
    else:
        module, cls = financial_ratios, financial_ratios.FMPFinancialRatiosFetcher
        create = "create_financial_ratios_table"
        cached = financial_ratios.FMPCachedFinancialRatiosFetcher
        query = FMPFinancialRatiosQueryParams(symbol="AAPL", ttm="include")
    calls = _metrics_env(seam, monkeypatch, module, cls, create, model, default)

    def run():
        return asyncio.run(cached.aextract_data(query, {"fmp_api_key": "fake"}))

    miss = run()
    hit = run()
    assert calls == [None], "second call must be a cache hit"
    assert len(hit) == len(miss) == 1 + default


# ---------------------------------------------------------------------------
# Review round 2 (#1406)
# ---------------------------------------------------------------------------


class TtmFMP(FakeFMP):
    """Adds the statement TTM endpoint: one TTM row per quarter end."""

    async def __call__(self, query, credentials, **kwargs):
        if str(query.period) != "ttm":
            return await super().__call__(query, credentials, **kwargs)
        self.calls.append("ttm")
        ends = ("2025-09-27", "2025-06-28", "2025-03-29", "2024-12-28", "2024-09-28")
        return [
            _variant(self.annual[0], "Q4", day, float(i))
            for i, day in enumerate(ends[: query.limit or 5])
        ]


def test_statement_ttm_rows_are_a_dated_history(seam, monkeypatch, recorded_fy):
    """Round 2 item 1: balance-sheet TTM keeps every dated TTM row."""
    fake = TtmFMP(recorded_fy)
    monkeypatch.setattr(balance_sheet, "init_database", lambda: None)
    monkeypatch.setattr(
        balance_sheet,
        "create_balance_sheet_table",
        lambda: seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet")),
    )
    monkeypatch.setattr(
        balance_sheet.FMPBalanceSheetFetcher, "aextract_data", staticmethod(fake)
    )

    first = _bs("ttm", 5)
    second = _bs("ttm", 5)

    stored = seam.rows("SELECT date FROM balance_sheet WHERE period = 'TTM'")
    assert len(stored) == 5
    assert fake.calls == ["ttm"], "second TTM call must be a cache hit"
    assert len(first) == len(second) == 5


def test_corrected_period_date_keeps_both_rows(seam, fetcher):
    """Owner scope: statement rows are never deleted, even when superseded.

    A corrected date is a new key, so both rows are stored for now; read-side
    dedupe by fiscal period is a follow-up issue.
    """
    _bs("annual", 3)
    seam.age_fetches(_ago(days=2))
    fetcher.annual[1] = dict(fetcher.annual[1], date="2024-09-28")

    _bs("annual", 3)

    stored = seam.rows("SELECT date FROM balance_sheet ORDER BY date DESC")
    assert [r["date"] for r in stored] == [
        "2025-09-27",
        "2024-09-28",
        "2024-09-27",
        "2023-09-27",
    ]


def test_history_outside_the_returned_window_is_kept(seam, fetcher):
    _bs("annual", 3)
    seam.age_fetches(_ago(days=2))
    _bs("annual", 1)  # FMP returns only the newest year: the window is 2025

    stored = seam.rows("SELECT date FROM balance_sheet ORDER BY date DESC")
    assert [r["date"] for r in stored] == ["2025-09-27", "2024-09-27", "2023-09-27"]


def _ratios_env(seam, monkeypatch, rows):
    from openbb_fmp_cached.models import financial_ratios

    calls = []

    async def upstream(query, credentials, **kwargs):
        calls.append(query.limit)
        return [dict(r) for r in rows]

    monkeypatch.setattr(financial_ratios, "init_database", lambda: None)
    monkeypatch.setattr(
        financial_ratios,
        "create_financial_ratios_table",
        lambda: seam.conn.executescript(RATIOS_DDL),
    )
    monkeypatch.setattr(
        financial_ratios, "ensure_financial_ratios_unique_index", lambda: None
    )
    monkeypatch.setattr(
        financial_ratios.FMPFinancialRatiosFetcher,
        "aextract_data",
        staticmethod(upstream),
    )
    return financial_ratios, calls


def _ratios(module, refresh=False):
    from openbb_fmp.models.financial_ratios import FMPFinancialRatiosQueryParams

    query = FMPFinancialRatiosQueryParams(symbol="AAPL", ttm="exclude", limit=1)
    return asyncio.run(
        module.FMPCachedFinancialRatiosFetcher.aextract_data(
            query, {"fmp_api_key": "fake"}, refresh=refresh
        )
    )


def test_refresh_never_deletes_data_rows(seam, monkeypatch):
    """Owner scope: refresh=True expires the fetch state, never data rows."""
    row = {"symbol": "AAPL", "date": "2025-09-27", "period": "FY", "fiscalYear": "2025"}
    rows = [dict(row, reportedCurrency="USD")]
    module, _ = _ratios_env(seam, monkeypatch, rows)
    _ratios(module)
    rows[0] = dict(row, reportedCurrency="EUR")

    _ratios(module, refresh=True)

    currencies = seam.rows("SELECT currency FROM financial_ratios ORDER BY currency")
    assert currencies == [{"currency": "EUR"}, {"currency": "USD"}]


def test_ratios_without_currency_are_stored_and_served(seam, monkeypatch):
    """Round 2 item 5: a missing reportedCurrency is stored as ''."""
    rows = [{"symbol": "AAPL", "date": "2025-09-27", "period": "FY", "pe": 30.0}]
    module, calls = _ratios_env(seam, monkeypatch, rows)

    first = _ratios(module)
    second = _ratios(module)

    assert seam.rows("SELECT currency FROM financial_ratios") == [{"currency": ""}]
    assert calls == [1], "second call must be served from the cache"
    assert [r["pe"] for r in second] == [r["pe"] for r in first] == [30.0]


def test_partial_refresh_does_not_make_older_rows_fresh(seam, fetcher):
    """Round 2 item 6: limit=1 refreshes one row; limit=3 must refetch."""
    _bs("annual", 3)
    seam.conn.execute("UPDATE balance_sheet SET cached_at = ?", (_ago(days=2),))
    seam.age_fetches(_ago(days=2))
    seam.conn.commit()

    _bs("annual", 1)
    _bs("annual", 3)

    assert fetcher.calls == ["annual", "annual", "annual"]


def test_migration_flags_are_per_database(seam, monkeypatch):
    """Round 2 item 3: a database_override must not reuse another DB's flag."""
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    current = ["db_a"]
    monkeypatch.setattr(durable_cache, "_current_database", lambda: current[0])
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    checks_a = sum("schema_version" in q for q in seam.statements)

    assert durable_cache.ensure_statement_history_key("balance_sheet")
    assert sum("schema_version" in q for q in seam.statements) == checks_a

    current[0] = "db_b"
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    assert sum("schema_version" in q for q in seam.statements) > checks_a


def test_short_history_proven_by_a_smaller_request_is_served(seam, fetcher):
    """Asked for 3, FMP had 2: a later request for 5 is answered by cache."""
    fetcher.annual = fetcher.annual[:2]
    _bs("annual", 3)
    assert len(_bs("annual", 5)) == 2
    assert fetcher.calls == ["annual"]


# ---------------------------------------------------------------------------
# Review round 3 (#1406)
# ---------------------------------------------------------------------------


def test_refresh_invalidates_the_fetch_state(seam, monkeypatch):
    """Item 1: after a refresh that got nothing, a normal call goes to FMP."""
    row = {"symbol": "AAPL", "date": "2025-09-27", "period": "FY"}
    rows = [dict(row, reportedCurrency="USD")]
    module, calls = _ratios_env(seam, monkeypatch, rows)
    _ratios(module)
    rows.clear()  # FMP now returns nothing

    assert _ratios(module, refresh=True) == []
    _ratios(module)

    assert calls == [1, 1, 1], "the normal call after refresh must refetch"
    assert len(seam.rows("SELECT id FROM financial_ratios")) == 1, "data kept"


def test_refresh_that_raises_still_invalidates(seam, monkeypatch):
    from openbb_fmp_cached.models import financial_ratios

    row = {"symbol": "AAPL", "date": "2025-09-27", "period": "FY"}
    module, calls = _ratios_env(seam, monkeypatch, [dict(row, reportedCurrency="USD")])
    _ratios(module)

    async def boom(query, credentials, **kwargs):
        calls.append("boom")
        raise RuntimeError("upstream down")

    monkeypatch.setattr(
        financial_ratios.FMPFinancialRatiosFetcher, "aextract_data", staticmethod(boom)
    )
    with pytest.raises(RuntimeError):
        _ratios(module, refresh=True)
    assert seam.rows("SELECT * FROM fmp_statement_fetch_state") == []


def test_empty_ttm_segment_is_complete_when_fresh(seam, monkeypatch):
    """Item 2: an ETF with no TTM row must not cost an FMP call every time."""
    calls = []

    async def upstream(query, credentials, **kwargs):
        calls.append(query.ttm)
        return [
            {"symbol": "SPY", "date": "2025-12-31", "period": "FY", "marketCap": 1.0},
            {"symbol": "SPY", "date": "2024-12-31", "period": "FY", "marketCap": 2.0},
        ]

    monkeypatch.setattr(key_metrics, "init_database", lambda: None)
    monkeypatch.setattr(
        key_metrics,
        "create_key_metrics_table",
        lambda: seam.conn.executescript(STATEMENT_DDL.format(name="key_metrics")),
    )
    monkeypatch.setattr(
        key_metrics.FMPKeyMetricsFetcher, "aextract_data", staticmethod(upstream)
    )
    query = FMPKeyMetricsQueryParams(symbol="SPY", ttm="include", limit=2)

    def run():
        return asyncio.run(
            key_metrics.FMPCachedKeyMetricsFetcher.aextract_data(
                query, {"fmp_api_key": "fake"}
            )
        )

    first = run()
    second = run()
    assert calls == ["include"], "second call must be a cache hit"
    assert [r["date"] for r in second] == [r["date"] for r in first]


@pytest.mark.parametrize(
    "create",
    [
        "create_balance_sheet_table",
        "create_cash_flow_table",
        "create_income_statement_table",
        "create_key_metrics_table",
    ],
)
def test_fresh_install_ddl_declares_the_history_key(create):
    """Item 3: new tables get UNIQUE uk_symbol_period_date directly."""
    import inspect

    from openbb_fmp_cached.utils import cache_schema

    src = inspect.getsource(getattr(cache_schema, create))
    assert "UNIQUE KEY uk_symbol_period_date (symbol, period, date)" in src


def test_recorded_migration_with_a_missing_key_is_re_ensured(seam):
    """Item 3: table recreated without its key while the migration is recorded."""
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    seam.conn.executescript(
        "DROP TABLE balance_sheet;" + STATEMENT_DDL.format(name="balance_sheet")
    )
    durable_cache._reset_statement_key_flags_for_tests()
    assert seam.rows("SELECT version FROM schema_version")

    assert durable_cache.ensure_statement_history_key("balance_sheet")
    assert durable_cache._has_history_key("balance_sheet")


def test_fetch_state_counts_distinct_keyable_rows(seam):
    """Item 4: duplicates and unkeyable rows are not counted as returned."""
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    assert durable_cache.ensure_statement_history_key("balance_sheet")
    fresh = [
        {"symbol": "AAPL", "date": "2025-09-27", "period": "FY"},
        {"symbol": "AAPL", "date": "2025-09-27", "period": "FY"},
        {"symbol": "AAPL", "date": None, "period": "FY"},
    ]
    durable_cache.record_fetch_counts("balance_sheet", ["AAPL"], [(("FY",), 5)], fresh)
    assert seam.rows("SELECT returned FROM fmp_statement_fetch_state") == [
        {"returned": 1}
    ]


@pytest.mark.parametrize(
    "message, served",
    [
        ("Unauthorized FMP request -> 401 -> Invalid API KEY", False),
        ("Unauthorized FMP request -> 402 -> Payment Required", False),
        ("Unauthorized FMP request -> 403 -> Forbidden", False),
        ("Unauthorized FMP request -> Upgrade your plan", False),
        ("Unauthorized FMP request -> 503 -> Service Unavailable", True),
    ],
)
def test_auth_and_plan_errors_are_not_masked(
    seam, fetcher, monkeypatch, message, served
):
    """Item 5: a broken key or plan surfaces; an outage still falls back."""
    from openbb_core.provider.utils.errors import UnauthorizedError

    _bs("annual", 3)
    seam.age_fetches(_ago(days=2))

    async def rejected(query, credentials, **kwargs):
        raise UnauthorizedError(message)

    monkeypatch.setattr(
        balance_sheet.FMPBalanceSheetFetcher, "aextract_data", staticmethod(rejected)
    )
    if served:
        assert len(_bs("annual", 3)) == 3
    else:
        with pytest.raises(UnauthorizedError):
            _bs("annual", 3)


# ---------------------------------------------------------------------------
# Review round 4 (#1406)
# ---------------------------------------------------------------------------


def test_row_missing_from_a_response_is_kept(seam, fetcher):
    """Item 1: a transient gap inside FMP's window never deletes history."""
    _bs("annual", 3)
    seam.age_fetches(_ago(days=2))
    fetcher.annual = [fetcher.annual[0], fetcher.annual[2]]  # 2024 missing

    _bs("annual", 3)

    stored = seam.rows("SELECT date FROM balance_sheet ORDER BY date DESC")
    assert [r["date"] for r in stored] == ["2025-09-27", "2024-09-27", "2023-09-27"]


def test_quarter_missing_from_a_response_is_kept(seam, fetcher):
    _bs("quarter", 3)
    seam.age_fetches(_ago(days=2))
    fetcher.quarter = [fetcher.quarter[0], fetcher.quarter[2]]  # Q3 missing

    _bs("quarter", 3)

    periods = seam.rows("SELECT period FROM balance_sheet ORDER BY date DESC")
    assert [r["period"] for r in periods] == ["Q4", "Q3", "Q2"]


def test_quarter_with_a_corrected_date_keeps_both_rows(seam, fetcher):
    _bs("quarter", 3)
    seam.age_fetches(_ago(days=2))
    fetcher.quarter[2] = dict(fetcher.quarter[2], date="2025-03-30")

    _bs("quarter", 3)

    q2 = seam.rows("SELECT date FROM balance_sheet WHERE period = 'Q2' ORDER BY date")
    assert q2 == [{"date": "2025-03-29"}, {"date": "2025-03-30"}]


def test_empty_fy_segment_does_not_serve_year_old_rows(seam, monkeypatch):
    """Item 2: FMP returned no FY rows; year-old FY rows are not a fresh hit."""
    seam.conn.executescript(STATEMENT_DDL.format(name="key_metrics"))
    seam.conn.execute(
        "INSERT INTO key_metrics (symbol, date, period, data_json, cached_at) "
        "VALUES ('SPY', '2024-12-31', 'FY', '{\"old\": true}', '2024-12-31')"
    )
    seam.conn.commit()
    calls = []

    async def upstream(query, credentials, **kwargs):
        calls.append(query.ttm)
        today = datetime.now().date().isoformat()
        return [{"symbol": "SPY", "date": today, "fiscal_period": "TTM"}]

    monkeypatch.setattr(key_metrics, "init_database", lambda: None)
    monkeypatch.setattr(key_metrics, "create_key_metrics_table", lambda: None)
    monkeypatch.setattr(
        key_metrics.FMPKeyMetricsFetcher, "aextract_data", staticmethod(upstream)
    )
    query = FMPKeyMetricsQueryParams(symbol="SPY", ttm="include", limit=2)

    def run():
        return asyncio.run(
            key_metrics.FMPCachedKeyMetricsFetcher.aextract_data(
                query, {"fmp_api_key": "fake"}
            )
        )

    run()
    second = run()
    assert calls == ["include"], "still a cache hit"
    assert [r.get("fiscal_period") for r in second] == ["TTM"]
    assert not any(r.get("old") for r in second)


def test_empty_ttm_segment_returns_only_the_other_segments(seam, monkeypatch):
    """Item 2: an old stored TTM row is not served beside an empty TTM fetch."""
    seam.conn.executescript(STATEMENT_DDL.format(name="key_metrics"))
    seam.conn.execute(
        "INSERT INTO key_metrics (symbol, date, period, data_json, cached_at) "
        "VALUES ('SPY', '2024-01-01', 'TTM', '{\"old\": true}', '2024-01-01')"
    )
    seam.conn.commit()
    calls = []

    async def upstream(query, credentials, **kwargs):
        calls.append(query.ttm)
        return [{"symbol": "SPY", "date": "2025-12-31", "period": "FY"}]

    monkeypatch.setattr(key_metrics, "init_database", lambda: None)
    monkeypatch.setattr(key_metrics, "create_key_metrics_table", lambda: None)
    monkeypatch.setattr(
        key_metrics.FMPKeyMetricsFetcher, "aextract_data", staticmethod(upstream)
    )
    query = FMPKeyMetricsQueryParams(symbol="SPY", ttm="include", limit=1)

    def run():
        return asyncio.run(
            key_metrics.FMPCachedKeyMetricsFetcher.aextract_data(
                query, {"fmp_api_key": "fake"}
            )
        )

    run()
    second = run()
    assert calls == ["include"], "still a cache hit"
    assert [r.get("old") for r in second] == [None]
    assert [r["date"] for r in second] == ["2025-12-31"]


def test_history_key_check_runs_off_the_event_loop(seam, fetcher, monkeypatch):
    """Item 5: the migration (DDL, self-join) must not block the event loop."""
    import threading

    threads = []

    def record(table):
        threads.append(threading.current_thread() is threading.main_thread())
        return True

    monkeypatch.setattr(balance_sheet, "ensure_statement_history_key", record)
    _bs("annual", 1)
    assert threads == [False]


def test_migrations_of_different_tables_do_not_wait_for_each_other(seam, monkeypatch):
    """Item 5: one lock per (database, table)."""
    import threading

    seam.conn.executescript(STATEMENT_DDL.format(name="cash_flow"))
    release = threading.Event()
    entered = threading.Event()
    real = durable_cache._migrate_history_key

    def slow(table):
        if table == "balance_sheet":
            entered.set()
            release.wait(5)
            raise RuntimeError("never mind")
        return real(table)

    monkeypatch.setattr(durable_cache, "_migrate_history_key", slow)
    monkeypatch.setattr(durable_cache, "migration_ran", lambda version: False)
    worker = threading.Thread(
        target=durable_cache.ensure_statement_history_key, args=("balance_sheet",)
    )
    worker.start()
    assert entered.wait(5)
    done = []
    other = threading.Thread(
        target=lambda: done.append(
            durable_cache.ensure_statement_history_key("cash_flow")
        )
    )
    other.start()
    other.join(2)
    finished = not other.is_alive()
    release.set()
    worker.join(5)
    other.join(5)
    assert finished, "cash_flow waited for balance_sheet's migration"


def test_freshness_uses_the_database_clock(seam, fetcher):
    """Item 6: fresh on the DB clock is fresh, whatever Python's clock says."""
    _bs("annual", 3)
    seam.clock = "2000-01-01 00:00:00"
    seam.age_fetches("1999-12-31 23:00:00")  # one hour old on the DB clock

    _bs("annual", 3)

    assert fetcher.calls == ["annual"], "an hour-old fetch is fresh"


def test_statement_ttm_history_survives_a_moving_window(seam, monkeypatch, recorded_fy):
    """Round 4 item 1: TTM rows are keyed by date; a new window deletes none."""
    fake = TtmFMP(recorded_fy)
    monkeypatch.setattr(balance_sheet, "init_database", lambda: None)
    monkeypatch.setattr(
        balance_sheet,
        "create_balance_sheet_table",
        lambda: seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet")),
    )
    monkeypatch.setattr(
        balance_sheet.FMPBalanceSheetFetcher, "aextract_data", staticmethod(fake)
    )
    _bs("ttm", 5)
    seam.age_fetches(_ago(days=2))

    async def next_quarter(query, credentials, **kwargs):
        ends = ("2025-12-27", "2025-09-27", "2025-06-28", "2025-03-29", "2024-12-28")
        return [
            _variant(fake.annual[0], "Q1", day, float(i)) for i, day in enumerate(ends)
        ]

    monkeypatch.setattr(
        balance_sheet.FMPBalanceSheetFetcher,
        "aextract_data",
        staticmethod(next_quarter),
    )
    _bs("ttm", 5)

    dates = seam.rows("SELECT date FROM balance_sheet WHERE period = 'TTM'")
    assert len(dates) == 6, "the 2024-09-28 TTM row is history, not superseded"


# ---------------------------------------------------------------------------
# #1415: corrected periods are de-duplicated on read, never deleted.
# ---------------------------------------------------------------------------


def test_corrected_period_is_served_once_and_both_rows_stay(seam, fetcher):
    _bs("annual", 3)
    seam.age_fetches(_ago(days=2))
    fetcher.annual[1] = dict(fetcher.annual[1], date="2024-09-28", totalAssets=99.0)
    _bs("annual", 3)

    served = _bs("annual", 3)

    # One row per fiscal period, the corrected (newest fetched) one, and the
    # limit window is filled with distinct periods rather than the duplicate.
    assert [r["date"] for r in served] == ["2025-09-27", "2024-09-28", "2023-09-27"]
    assert [r["totalAssets"] for r in served][1] == 99.0
    assert len(seam.rows("SELECT id FROM balance_sheet")) == 4


def test_dual_fiscal_year_rows_far_apart_are_both_served(seam):
    """A fiscal-year-end change gives one fiscalYear two real FY rows."""
    seam.conn.executescript(STATEMENT_DDL.format(name="balance_sheet"))
    for date, stamp in (("2023-06-30", "2026-01-01"), ("2023-12-31", "2026-01-02")):
        seam.conn.execute(
            "INSERT INTO balance_sheet (symbol, date, period, data_json, cached_at) "
            "VALUES (?, ?, 'FY', ?, ?)",
            (
                "AAPL",
                date,
                json.dumps({"symbol": "AAPL", "date": date, "fiscalYear": "2023"}),
                stamp + " 00:00:00",
            ),
        )
    seam.conn.commit()

    rows = durable_cache.read_statement_cache(
        "balance_sheet",
        "AAPL",
        [(("FY",), 5)],
        timedelta(days=1),
        allow_stale=True,
    )

    assert [r["date"] for r in rows] == ["2023-12-31", "2023-06-30"]


def test_order_by_request_tolerates_case_and_unrequested_symbols():
    """#1415: ``symbols.index`` raised ValueError on a case/form mismatch."""
    rows = [{"symbol": "MSFT"}, {"symbol": "ZZZ"}, {"symbol": "AAPL"}]

    ordered = durable_cache.order_by_request(rows, ["aapl", " msft "])

    assert [r["symbol"] for r in ordered] == ["AAPL", "MSFT", "ZZZ"]


# --- #1415 (d): None for a miss, [] for a recorded empty answer --------------


def test_reader_returns_none_on_a_miss_and_empty_list_on_an_empty_hit(seam):
    read = durable_cache.read_statement_cache
    # Never fetched: a miss.
    _seed_rows(seam, [])
    assert read("balance_sheet", "AAPL", [ANNUAL], timedelta(days=1)) is None
    # Fetched, FMP had nothing: an empty hit, even beside older stored rows.
    _seed_rows(seam, [("2025-09-27", "FY", _ago(days=3))])
    seam.mark_fetched("balance_sheet", "AAPL", ("FY",), 2, 0)
    assert read("balance_sheet", "AAPL", [ANNUAL], timedelta(days=1)) == []
    # The stale path never reports a miss.
    assert (
        read("balance_sheet", "AAPL", [ANNUAL], timedelta(days=1), allow_stale=True)
        != None  # noqa: E711
    )
    assert (
        read("balance_sheet", "ZZZ", [ANNUAL], timedelta(days=1), allow_stale=True)
        == []
    )


@pytest.mark.parametrize(
    "module, helper, store, fetcher",
    [
        (
            "balance_sheet",
            "_get_cached_balance_sheet",
            "_store_balance_sheets",
            "FMPBalanceSheetFetcher",
        ),
        (
            "cash_flow",
            "_get_cached_cash_flow",
            "_store_cash_flows",
            "FMPCashFlowStatementFetcher",
        ),
        (
            "income_statement",
            "_get_cached_income_statement",
            "_store_income_statement",
            "FMPIncomeStatementFetcher",
        ),
        (
            "key_metrics",
            "_get_cached_key_metrics",
            "_store_key_metrics",
            "FMPKeyMetricsFetcher",
        ),
        (
            "financial_ratios",
            "_get_cached_financial_ratios",
            "_store_financial_ratios",
            "FMPFinancialRatiosFetcher",
        ),
    ],
)
def test_models_treat_empty_hit_as_answer_and_none_as_miss(
    module, helper, store, fetcher
):
    """An empty hit is served without asking FMP; a miss asks FMP."""
    import asyncio
    import importlib
    from unittest.mock import AsyncMock, patch

    mod = importlib.import_module(f"openbb_fmp_cached.models.{module}")
    fetcher_cls = next(
        v
        for k, v in vars(mod).items()
        if k.startswith("FMPCached") and k.endswith("Fetcher")
    )
    query_cls = next(
        v
        for k, v in vars(mod).items()
        if k.startswith("FMP") and k.endswith("QueryParams")
    )
    query = query_cls(symbol="AAPL")

    def run(cached):
        fmp = AsyncMock(return_value=[])
        stack = [
            patch.object(mod, name, return_value=None)
            for name in dir(mod)
            if name.startswith("create_") and name.endswith("_table")
        ]
        stack.append(
            patch.object(mod, "ensure_financial_ratios_unique_index", create=True)
        )
        for item in stack:
            item.start()
        with patch.object(mod, "init_database"), patch.object(
            mod, helper, return_value=cached
        ), patch.object(
            mod, "ensure_statement_history_key", return_value=True
        ), patch.object(
            getattr(mod, fetcher), "aextract_data", new=fmp
        ):
            out = asyncio.run(
                fetcher_cls.aextract_data(query, credentials={"fmp_api_key": "x"})
            )
        patch.stopall()
        return out, fmp

    out, fmp = run([])
    assert out == [] and fmp.call_count == 0
    _, fmp = run(None)
    assert fmp.call_count == 1


# --- #1415: dedupe rules (currency, ranking, tiebreak) -----------------------


def _entry(date="2024-09-28", cached="2026-01-01", **extra):
    payload = {"date": date, "period": "FY", "fiscalYear": "2024", **extra}
    return payload, cached


def test_dedupe_empty_or_null_currency_matches_a_corrected_currency():
    dedupe = durable_cache.dedupe_corrected_periods
    for blank in ("", None):
        old = _entry(cached="2026-01-01", reportedCurrency=blank, tag="old")
        new = _entry(cached="2026-01-02", reportedCurrency="USD", tag="new")
        for entries in ([old, new], [new, old]):
            assert [p["tag"] for p in dedupe(entries)] == ["new"]


def test_dedupe_keeps_two_genuine_currencies():
    rows = durable_cache.dedupe_corrected_periods(
        [
            _entry(reportedCurrency="USD", cached="2026-01-01"),
            _entry(reportedCurrency="EUR", cached="2026-01-02"),
        ]
    )
    assert sorted(p["reportedCurrency"] for p in rows) == ["EUR", "USD"]


def test_dedupe_ranks_by_cached_at_before_filing_dates():
    rows = durable_cache.dedupe_corrected_periods(
        [
            _entry(cached="2026-01-02", tag="newer-fetch", acceptedDate="2024-01-01"),
            _entry(cached="2026-01-01", tag="later-filing", acceptedDate="2025-01-01"),
        ]
    )
    assert [p["tag"] for p in rows] == ["newer-fetch"]


def test_dedupe_falls_back_to_accepted_then_filing_date_on_equal_cached_at():
    rows = durable_cache.dedupe_corrected_periods(
        [
            _entry(tag="a", acceptedDate="2025-01-01"),
            _entry(tag="b", acceptedDate="2025-02-01"),
        ]
    )
    assert [p["tag"] for p in rows] == ["b"]


def test_dedupe_keeps_rows_without_a_fiscal_year():
    rows = durable_cache.dedupe_corrected_periods(
        [
            ({"date": "2024-09-28", "period": "FY", "tag": "a"}, "2026-01-01"),
            ({"date": "2024-09-27", "period": "FY", "tag": "b"}, "2026-01-02"),
        ]
    )
    assert len(rows) == 2


def test_dedupe_fully_tied_rows_do_not_depend_on_input_order():
    a, b = _entry(tag="a"), _entry(tag="b")
    dedupe = durable_cache.dedupe_corrected_periods
    assert dedupe([a, b]) == dedupe([b, a])
