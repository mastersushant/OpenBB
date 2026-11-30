"""Phase 2 of #1386: the ``ts_utc`` column and UTC-keyed reads/merges.

The runtime never alters the table. It must work with the column absent
(old schema), present but not yet backfilled (mid-migration) and migrated
(``ts_utc`` NOT NULL, unique key on it). Every test fakes the DB seams.
"""

# pylint: disable=protected-access

from datetime import datetime, timedelta, timezone

import pytest

from openbb_fmp_cached.models import equity_intraday_historical as mod
from openbb_fmp_cached.utils import intraday_utc as utc

DAY = "2026-11-01"  # fall-back Sunday


@pytest.fixture(autouse=True)
def _clear_state_cache():
    utc._UTC_READY_DATABASES.clear()
    yield
    utc._UTC_READY_DATABASES.clear()


def _night(minutes: int = 60) -> list[dict]:
    """Bars 00:00 EDT .. 03:00 EST every ``minutes``, in FMP's response order."""
    start = datetime.fromisoformat(f"{DAY} 04:00").replace(tzinfo=timezone.utc)
    rows = []
    for i in range(0, 5 * 60 + 1, minutes):
        local = (start + timedelta(minutes=i)).astimezone(mod._NEW_YORK)
        rows.append(
            {
                "date": local.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),
                "open": i,
                "close": i,
            }
        )
    return rows


class FakeTable:
    """In-memory equity_intraday_historical keyed like the real unique key."""

    def __init__(self, state: str):
        self.state = state  # "old" | "mid" | "utc"
        self.rows: dict = {}
        self.sql: list[str] = []

    def query(self, sql, params=()):
        self.sql.append(sql)
        if "information_schema" in sql:
            return {"old": [], "mid": [{"IS_NULLABLE": "YES"}]}.get(
                self.state, [{"IS_NULLABLE": "NO"}]
            )
        rows = sorted(self.rows.values(), key=lambda r: r["ts"])
        if "ts_utc" not in sql:
            rows = [{k: v for k, v in r.items() if k != "ts_utc"} for r in rows]
        return rows

    def many(self, sql, params_list):
        self.sql.append(sql)
        has_utc = "ts_utc" in sql.split("VALUES")[0]
        for p in params_list:
            row = {
                "symbol": p[0],
                "interval_type": p[1],
                "ts": p[2],
                "open_price": p[3],
                "high_price": p[4],
                "low_price": p[5],
                "close_price": p[6],
                "volume": p[7],
                "is_extended": p[8],
                "is_valid": True,
                "ts_utc": p[9] if has_utc else None,
            }
            key_ts = row["ts_utc"] if self.state == "utc" else row["ts"]
            self.rows[(p[0], p[1], key_ts)] = row
        return len(params_list)


@pytest.fixture
def table(monkeypatch):
    def make(state):
        fake = FakeTable(state)
        monkeypatch.setattr(mod, "execute_query", fake.query)
        monkeypatch.setattr(utc, "_schema_query", fake.query)
        monkeypatch.setattr(mod, "execute_many", fake.many)
        return fake

    return make


def test_state_detection(table):
    table("old")
    assert mod._ts_utc_state() == "old"
    table("mid")
    assert mod._ts_utc_state() == "mid"
    table("utc")
    assert mod._ts_utc_state() == "utc"


def test_state_detection_failure_fails_closed(monkeypatch):
    """F3: an unknown schema state must never be written as "old"."""

    def boom(sql, params=()):
        raise RuntimeError("no db")

    writes: list = []
    monkeypatch.setattr(utc, "_schema_query", boom)
    monkeypatch.setattr(mod, "execute_many", lambda sql, p: writes.append(sql))
    with pytest.raises(utc.TsUtcStateUnknown):
        mod._ts_utc_state()
    with pytest.raises(utc.TsUtcStateUnknown):
        mod._upsert_intraday_rows("BTCUSD", "1hour", _night())
    assert writes == []


def test_utc_state_skips_nonexistent_spring_forward_bar(table, caplog):
    """F4: 02:30 on spring-forward day must not overwrite the 03:30 bar."""
    fake = table("utc")
    rows = [
        {"date": "2026-03-08 03:30:00", "open": 1, "close": 1},
        {"date": "2026-03-08 02:30:00", "open": 2, "close": 2},
    ]
    with caplog.at_level("WARNING", logger=utc.logger.name):
        mod._upsert_intraday_rows("BTCUSD", "1hour", rows)
    assert [r["open_price"] for r in fake.rows.values()] == [1]
    assert any("non-existent" in r.getMessage() for r in caplog.records)
    assert utc._is_nonexistent(datetime(2026, 3, 8, 2, 30))
    assert not utc._is_nonexistent(datetime(2026, 3, 8, 3, 30))
    assert not utc._is_nonexistent(datetime(2026, 11, 1, 1, 30))


def test_old_schema_write_omits_ts_utc(table):
    fake = table("old")
    mod._upsert_intraday_rows("BTCUSD", "1hour", _night())
    insert = [s for s in fake.sql if "INSERT" in s][0]
    assert "ts_utc" not in insert
    assert len(fake.rows) == 5  # fall-back hour still collides on naive ts


def test_old_schema_read_works(table):
    fake = table("old")
    mod._upsert_intraday_rows("BTCUSD", "1hour", _night())
    rows = mod._read_cached_rows(
        "BTCUSD", "1hour", datetime(2026, 11, 1), datetime(2026, 11, 2), True
    )
    select = [s for s in fake.sql if "FROM equity_intraday_historical" in s][-1]
    assert "ts_utc" not in select
    assert len(rows) == 5


def test_mid_migration_write_fills_ts_utc(table):
    fake = table("mid")
    mod._upsert_intraday_rows("BTCUSD", "1hour", _night())
    insert = [s for s in fake.sql if "INSERT" in s][0]
    assert "ts_utc = VALUES(ts_utc)" in insert
    utc = sorted(r["ts_utc"] for r in fake.rows.values())
    # naive key still collapses the repeat; the survivor is the EST hour
    assert utc == [datetime(2026, 11, 1, h) for h in (4, 6, 7, 8, 9)]


def test_mid_migration_mixed_rows_sort_by_utc(table):
    fake = table("mid")
    base = {
        "symbol": "BTCUSD",
        "interval_type": "5min",
        "is_extended": False,
        "is_valid": True,
    }
    base.update(open_price=1, high_price=1, low_price=1, close_price=1, volume=1)
    # 01:10 written by the new runtime as the EST hour (06:10Z); 01:40 is an
    # old, not-yet-backfilled row read as EDT (05:40Z). UTC order flips them.
    fake.rows = {
        1: {
            **base,
            "ts": datetime(2026, 11, 1, 1, 10),
            "ts_utc": datetime(2026, 11, 1, 6, 10),
        },
        2: {**base, "ts": datetime(2026, 11, 1, 1, 40), "ts_utc": None},
    }
    rows = mod._read_cached_rows(
        "BTCUSD", "5min", datetime(2026, 11, 1), datetime(2026, 11, 2), True
    )
    assert [r["ts"].minute for r in rows] == [40, 10]
    assert all("ts_utc" not in r for r in mod._to_bars(rows))


def test_after_migration_both_fallback_hours_persist(table):
    fake = table("utc")
    mod._upsert_intraday_rows("BTCUSD", "1hour", list(reversed(_night())))
    assert len(fake.rows) == 6
    rows = mod._read_cached_rows(
        "BTCUSD", "1hour", datetime(2026, 11, 1), datetime(2026, 11, 2), True
    )
    assert [r["open_price"] for r in rows] == [0, 60, 120, 180, 240, 300]


def test_merge_tail_keeps_both_fallback_hours():
    rows = _night()
    cached = [{**r, "date": mod._parse_ts(r["date"])} for r in rows[:2]]
    tail = [{**r, "date": mod._parse_ts(r["date"])} for r in rows[1:]]
    merged = mod._merge_tail(cached, tail)
    assert [r["open"] for r in merged] == [0, 60, 120, 180, 240, 300]


def _crypto_rows(drop_est_hour: bool) -> list[dict]:
    rows = [{**r, "date": mod._parse_ts(r["date"])} for r in _night(5)]
    if drop_est_hour:  # the hour a pre-migration upsert overwrote
        rows = [r for r in rows if not 120 <= r["open"] < 180]
    return rows


@pytest.mark.parametrize("utc", [False, True])
def test_gap_check_sees_lost_fallback_hour_only_when_migrated(utc):
    kwargs = {
        "start": datetime(2026, 11, 1, 0, 0),
        "end": datetime(2026, 11, 1, 3, 0),
        "delta": timedelta(minutes=5),
        "symbol": "BTCUSD",
        "now": datetime(2026, 11, 20),
        "utc": utc,
    }
    assert not mod._has_continuous_gap(_crypto_rows(False), **kwargs)
    assert mod._has_continuous_gap(_crypto_rows(True), **kwargs) is utc


@pytest.mark.parametrize(
    "state,expected", [("old", False), ("mid", False), ("utc", True)]
)
def test_analyze_uses_utc_gaps_only_when_migrated(table, monkeypatch, state, expected):
    fake = table(state)
    mod._upsert_intraday_rows(
        "BTCUSD", "5min", [r for r in _night(5) if not 120 <= r["open"] < 180]
    )
    seen = []

    def spy(rows, **kwargs):
        seen.append(kwargs["utc"])
        return False

    monkeypatch.setattr(mod, "_has_continuous_gap", spy)
    query = mod.FMPCachedEquityIntradayHistoricalQueryParams(
        symbol="BTCUSD", interval="5min", start_date="2026-11-01", end_date="2026-11-01"
    )
    mod._analyze_intraday_cache_detail(query, now=datetime(2026, 11, 20))
    assert fake.rows and seen and set(seen) == {expected}


def test_new_table_ddl_has_final_utc_key(monkeypatch):
    from openbb_fmp_cached.utils import cache_schema

    sent = []
    monkeypatch.setattr(cache_schema, "execute_query", sent.append)
    cache_schema.create_equity_intraday_historical_table()
    ddl = " ".join(sent[0].split())
    assert "ts_utc DATETIME(0) NOT NULL" in ddl
    assert (
        "UNIQUE KEY unique_symbol_interval_ts_utc (symbol, interval_type, ts_utc)"
        in ddl
    )
    assert "INDEX idx_symbol_interval_ts (symbol, interval_type, ts DESC)" in ddl
    assert "(symbol, interval_type, ts)" not in ddl.split("UNIQUE KEY")[1]
