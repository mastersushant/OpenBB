"""Offline tests for scripts/fmp_cached_migrate_intraday_utc.py (#1386).

No database is touched: ``FakeDb`` emulates the handful of statements the
script issues over an in-memory row list, and the MySQL-only DDL is checked
as generated SQL plus control flow.
"""

# pylint: disable=protected-access,redefined-outer-name

import contextlib
import importlib.util
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[4]
    / "scripts"
    / "fmp_cached_migrate_intraday_utc.py"
)
_spec = importlib.util.spec_from_file_location(
    "fmp_cached_migrate_intraday_utc", SCRIPT
)
mig = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mig  # dataclasses resolve their module by name
_spec.loader.exec_module(mig)


class FakeDb:
    """Minimal emulation of equity_intraday_historical for the script's SQL."""

    def __init__(self, rows, state="absent", database="scratch_db"):
        self.rows = [dict(r, id=i + 1) for i, r in enumerate(rows)]
        self.state = state
        self.database = database
        self.indexes = {"PRIMARY", mig.OLD_UNIQUE, mig.TS_INDEX}
        self.writes: list[str] = []
        self.pinned = None
        self.fail_after_batches = None

    def pin(self, database):
        self.pinned = database
        return self.database

    def session(self):
        return contextlib.nullcontext(self)

    sql_mode = "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_DATE"
    open_trx = 0
    trx_error = None
    on_swap_check = None  # callable run on the pre-swap re-check (race test)

    def query(self, sql, params=()):
        s = " ".join(sql.split())
        if "@@GLOBAL.sql_mode" in s:
            return [{"m": self.sql_mode}]
        if "innodb_trx" in s:
            if self.trx_error is not None:
                raise self.trx_error
            return [{"n": self.open_trx}]
        if "information_schema.COLUMNS" in s:
            return {"absent": [], "nullable": [{"IS_NULLABLE": "YES"}]}.get(
                self.state, [{"IS_NULLABLE": "NO"}]
            )
        if "information_schema.STATISTICS" in s:
            return [{"INDEX_NAME": n} for n in self.indexes]
        if s.startswith("SELECT MIN(ts)"):
            ts = [r["ts"] for r in self.rows]
            return [{"lo": min(ts, default=None), "hi": max(ts, default=None)}]
        if "GROUP BY symbol, interval_type, ts_utc" in s:
            seen: dict = {}
            for r in self.rows:
                if r.get("ts_utc") is not None:
                    key = (r["symbol"], r["interval_type"], r["ts_utc"])
                    seen[key] = seen.get(key, 0) + 1
            return [{"n": sum(1 for v in seen.values() if v > 1)}]
        if s.startswith("SELECT id, ts"):
            after, limit = params
            hits = [r for r in self.rows if r.get("ts_utc") is None and r["id"] > after]
            return [{"id": r["id"], "ts": r["ts"]} for r in hits[:limit]]
        if "ts_utc IS NULL" in s and "COUNT" in s:
            if self.on_swap_check and self.state == "nullable":
                self.on_swap_check(self)  # a writer lands just before the re-check
            return [{"n": sum(1 for r in self.rows if r.get("ts_utc") is None)}]
        if "WHERE symbol = %s" in s:
            sym, itv, ts = params
            n = sum(
                1
                for r in self.rows
                if (r["symbol"], r["interval_type"], r["ts"]) == (sym, itv, ts)
            )
            return [{"n": n}]
        if "WHERE ts >= %s AND ts < %s" in s:
            lo, hi = params
            hits = [r for r in self.rows if lo <= r["ts"] < hi]
            return [{"n": len(hits)}] if "COUNT" in s else hits
        if re.match(rf"SELECT COUNT\(\*\) AS n FROM {mig.TABLE}$", s):
            return [{"n": len(self.rows)}]
        raise AssertionError(f"unexpected SQL: {s}")

    def execute(self, sql, params=()):
        self.writes.append(sql)
        if "ADD COLUMN ts_utc" in sql:
            self.state = "nullable"
            for r in self.rows:
                r.setdefault("ts_utc", None)
        elif "MODIFY COLUMN ts_utc" in sql:
            assert all(r.get("ts_utc") is not None for r in self.rows)
            self.state = "not_null"
            self.indexes = (self.indexes - {mig.OLD_UNIQUE}) | {mig.NEW_UNIQUE}
        return 0

    def execute_many(self, sql, params_list):
        self.writes.append(sql)
        if self.fail_after_batches is not None:
            if self.fail_after_batches == 0:
                raise RuntimeError("connection lost")
            self.fail_after_batches -= 1
        by_id = {r["id"]: r for r in self.rows}
        for utc, row_id in params_list:
            if by_id[row_id].get("ts_utc") is None:
                by_id[row_id]["ts_utc"] = utc
        return len(params_list)


def _row(ts, symbol="BTCUSD", interval="5min", **extra):
    return {"symbol": symbol, "interval_type": interval, "ts": ts, **extra}


def _table():
    rows = [_row(datetime(2026, 7, 1, 10, m)) for m in range(0, 60, 5)]
    rows.append(_row(datetime(2026, 11, 1, 1, 30)))  # fall-back hour survivor
    return rows


def test_transition_hours():
    assert mig.transition_hours(2026) == (
        datetime(2026, 3, 8, 2),
        datetime(2026, 11, 1, 1),
    )


def test_dry_run_counts_and_writes_nothing(capsys):
    db = FakeDb(_table())
    assert mig.main([], db_factory=lambda: db) == 0
    out = capsys.readouterr().out
    assert "mysqldump" in out
    assert (
        "rows with ts_utc NULL: 13; fall-back-hour rows: 1; potential collisions: 0"
        in out
    )
    assert "dry run: nothing written" in out
    assert db.writes == []


def test_apply_requires_database():
    with pytest.raises(SystemExit):
        mig.main(["--apply"], db_factory=lambda: FakeDb([]))


def test_apply_migrates_pins_and_is_idempotent(capsys):
    db = FakeDb(_table())
    assert (
        mig.main(
            ["--apply", "--database", "scratch_db", "--batch-size", "4"],
            db_factory=lambda: db,
        )
        == 0
    )
    assert db.pinned == "scratch_db"
    assert db.state == "not_null" and mig.NEW_UNIQUE in db.indexes
    assert all(r["ts_utc"] == mig.to_utc(r["ts"]) for r in db.rows)
    assert datetime(2026, 11, 1, 5, 30) in {r["ts_utc"] for r in db.rows}  # fold=0
    n_writes = len(db.writes)
    assert mig.main(["--apply", "--database", "scratch_db"], db_factory=lambda: db) == 0
    assert len(db.writes) == n_writes  # second run changes nothing
    assert "final ts_utc state: not_null" in capsys.readouterr().out


def test_apply_is_resumable_after_a_failed_batch():
    db = FakeDb(_table())
    db.fail_after_batches = 1
    with pytest.raises(RuntimeError):
        mig.apply(db, batch_size=4)
    assert db.state == "nullable"
    assert sum(r["ts_utc"] is not None for r in db.rows) == 4
    db.fail_after_batches = None
    assert mig.apply(db, batch_size=4) == "not_null"
    assert sum(1 for w in db.writes if "ADD COLUMN" in w) == 1


def test_apply_aborts_on_collision_before_key_swap():
    rows = _table()
    # mid-migration rows that already share a UTC instant
    rows.append(_row(datetime(2026, 11, 1, 1, 0), ts_utc=datetime(2026, 11, 1, 6, 0)))
    rows.append(
        _row(
            datetime(2026, 11, 1, 2, 0),
            interval="5min",
            ts_utc=datetime(2026, 11, 1, 6, 0),
        )
    )
    db = FakeDb(rows, state="nullable")
    with pytest.raises(mig.MigrationAborted, match="collision"):
        mig.apply(db, batch_size=100)
    assert not any("MODIFY COLUMN" in w for w in db.writes)
    assert len(db.rows) == len(rows)  # nothing deleted


def test_main_aborts_on_projected_spring_forward_collision(capsys):
    rows = [_row(datetime(2026, 3, 8, 2, 30)), _row(datetime(2026, 3, 8, 3, 30))]
    db = FakeDb(rows)
    assert mig.main(["--apply", "--database", "scratch_db"], db_factory=lambda: db) == 2
    assert "potential collisions: 1" in capsys.readouterr().out
    assert db.writes == []


def test_generated_ddl():
    assert mig.add_column_sql() == (
        "ALTER TABLE equity_intraday_historical ADD COLUMN ts_utc DATETIME(0) NULL AFTER ts"
        ", ALGORITHM=INPLACE, LOCK=NONE"
    )
    swap = mig.swap_key_sql(has_ts_index=True)
    assert swap.startswith("ALTER TABLE equity_intraday_historical ADD UNIQUE KEY")
    assert "(symbol, interval_type, ts_utc)" in swap
    assert "DROP INDEX unique_symbol_interval_ts," in swap
    # F1: NOT NULL with no DEFAULT, so an INSERT omitting ts_utc fails (strict)
    assert "MODIFY COLUMN ts_utc DATETIME(0) NOT NULL," in swap
    assert "DEFAULT" not in swap
    # F2: online where valid; writes blocked only while the unique key builds
    assert swap.endswith("ALGORITHM=INPLACE, LOCK=SHARED")
    assert mig.add_column_sql().endswith(", ALGORITHM=INPLACE, LOCK=NONE")
    assert (
        "ADD INDEX idx_symbol_interval_ts (symbol, interval_type, ts)"
        in mig.swap_key_sql(False)
    )


@pytest.mark.parametrize("mode", ["", "NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO"])
def test_apply_refuses_non_strict_sql_mode(mode, capsys):
    """F1: non-strict servers would write 0000-00-00 for an omitted ts_utc."""
    db = FakeDb(_table())
    db.sql_mode = mode
    assert mig.main(["--apply", "--database", "scratch_db"], db_factory=lambda: db) == 2
    assert "STRICT_TRANS_TABLES" in capsys.readouterr().err
    assert db.writes == []


def test_strict_all_tables_is_accepted():
    db = FakeDb(_table())
    db.sql_mode = "STRICT_ALL_TABLES"
    assert mig.main(["--apply", "--database", "scratch_db"], db_factory=lambda: db) == 0


def test_dry_run_reports_open_transactions_and_sql_mode(capsys):
    db = FakeDb(_table())
    db.open_trx = 3
    db.sql_mode = ""
    assert mig.main([], db_factory=lambda: db) == 0
    out = capsys.readouterr().out
    assert "open InnoDB transactions: 3" in out
    assert "strict sql_mode: NO" in out


@pytest.mark.parametrize("late", ["null", "duplicate"])
def test_swap_rechecks_right_before_alter(late):
    """F2: a row written after the first checks still aborts the swap."""
    db = FakeDb(_table())

    def writer(fake):
        if late == "null":
            fake.rows.append(_row(datetime(2026, 7, 2, 10), id=99, ts_utc=None))
        else:
            first = fake.rows[0]
            fake.rows.append(dict(first, id=99))

    db.on_swap_check = writer
    with pytest.raises(mig.MigrationAborted):
        mig.apply(db, batch_size=100)
    assert not any("MODIFY COLUMN" in w for w in db.writes)
    assert any("SET SESSION lock_wait_timeout" in w for w in db.writes)


def test_pin_aborts_on_database_mismatch(monkeypatch):
    real = mig.FmpCachedDb.__new__(mig.FmpCachedDb)

    class FakeModule:
        class _Var:
            value = None

            def set(self, v):
                self.value = v

        _database_override = _Var()

        @staticmethod
        def safe_identifier(name):
            return name

        @staticmethod
        def execute_query(sql, params=()):
            assert sql == "SELECT DATABASE() AS db"
            return [{"db": "some_other_db"}]

    real._db = FakeModule
    with pytest.raises(mig.MigrationAborted):
        real.pin("scratch_db")
    assert FakeModule._database_override.value == "scratch_db"


class _MySqlError(Exception):
    """Stand-in for a pymysql OperationalError (errno in args[0])."""


def _denied():
    return _MySqlError(1227, "Access denied; you need the PROCESS privilege")


def test_dry_run_unknown_open_transactions_exits_zero(capsys):
    db = FakeDb(_table())
    db.trx_error = _denied()
    assert mig.main([], db_factory=lambda: db) == 0
    out = capsys.readouterr().out
    assert (
        "open InnoDB transactions: unknown "
        "(needs PROCESS privilege; check as an admin)"
    ) in out


def test_apply_unknown_open_transactions_refuses_before_ddl(capsys):
    db = FakeDb(_table())
    db.trx_error = _denied()
    rc = mig.main(["--apply", "--database", "scratch_db"], db_factory=lambda: db)
    assert rc == 2
    assert "--confirm-no-open-transactions" in capsys.readouterr().err
    assert db.writes == []


def test_apply_unknown_open_transactions_with_flag_proceeds():
    db = FakeDb(_table())
    db.trx_error = _denied()
    args = ["--apply", "--database", "scratch_db", "--confirm-no-open-transactions"]
    assert mig.main(args, db_factory=lambda: db) == 0
    assert db.state == "not_null"


def test_apply_known_open_transactions_refuses_even_with_flag(capsys):
    db = FakeDb(_table())
    db.open_trx = 2
    args = ["--apply", "--database", "scratch_db", "--confirm-no-open-transactions"]
    assert mig.main(args, db_factory=lambda: db) == 2
    assert "2 open InnoDB transaction" in capsys.readouterr().err
    assert db.writes == []


def test_other_trx_query_errors_reraise():
    db = FakeDb(_table())
    db.trx_error = _MySqlError(1045, "Access denied for user")
    with pytest.raises(_MySqlError):
        mig.open_transactions(db)


class _FakeConn:
    """A pymysql-like connection that logs every statement it runs."""

    def __init__(self, backend, log):
        self.backend = backend
        self.log = log
        self.closed = False
        self._result = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        assert not self.closed, "statement on a closed connection"
        self.log.append((self, " ".join(sql.split())))
        if sql.strip().upper().startswith("SELECT"):
            if sql.strip() == "SELECT DATABASE() AS db":
                self._result = [{"db": self.backend.database}]
            else:
                self._result = self.backend.query(sql, params)
            self.rowcount = len(self._result)
        else:
            self.rowcount = self.backend.execute(sql, params)

    def executemany(self, sql, params_list):
        self.log.append((self, " ".join(sql.split())))
        self.rowcount = self.backend.execute_many(sql, params_list)

    def fetchall(self):
        return self._result


def _pooled_db(backend):
    """FmpCachedDb over a fake fmp_cached module: one new connection per call,
    as the real ``execute_query`` / ``execute_many`` do.
    """
    from contextlib import contextmanager

    log: list = []
    conns: list = []

    class _Pool:
        @contextmanager
        def get_connection(self):
            conn = _FakeConn(backend, log)
            conns.append(conn)
            try:
                yield conn
            finally:
                conn.closed = True

    class _Var:
        value = None

        def set(self, v):
            self.value = v

        def get(self):
            return self.value

    class FakeModule:
        _database_override = _Var()

        @staticmethod
        def safe_identifier(name):
            return name

        @staticmethod
        def get_connection_pool():
            return _Pool()

        @staticmethod
        def execute_query(sql, params=()):
            with _Pool().get_connection() as conn, conn.cursor() as cur:
                cur.execute(sql, params)
                if sql.strip().upper().startswith("SELECT"):
                    return cur.fetchall()
                return cur.rowcount

        @staticmethod
        def execute_many(sql, params_list):
            with _Pool().get_connection() as conn, conn.cursor() as cur:
                cur.executemany(sql, params_list)
                return cur.rowcount

    real = mig.FmpCachedDb.__new__(mig.FmpCachedDb)
    real._db = FakeModule
    return real, log, conns


def test_apply_runs_lock_timeout_and_alters_on_one_connection(capsys):
    """SET SESSION lock_wait_timeout only binds the connection it ran on."""
    backend = FakeDb(_table())
    real, log, conns = _pooled_db(backend)
    assert mig.main(["--apply", "--database", "scratch_db"], lambda: real) == 0
    assert backend.state == "not_null"

    sets = [c for c, s in log if s.startswith("SET SESSION lock_wait_timeout")]
    assert len(sets) == 1
    session = sets[0]
    alters = [(c, s) for c, s in log if s.startswith("ALTER TABLE")]
    assert len(alters) == 2  # ADD COLUMN, then the key swap
    assert all(c is session for c, _ in alters)
    on_session = [s for c, s in log if c is session]
    # The SET precedes every re-check and ALTER on this connection.
    assert on_session[0] == "SELECT DATABASE() AS db"  # verify the pin first
    set_at = next(i for i, s in enumerate(on_session) if s.startswith("SET "))
    assert all(mig.TABLE not in s for s in on_session[:set_at])
    assert all(s.startswith("SELECT") for s in on_session[:set_at])
    # The pre-swap re-checks run on the swap's connection, right before it.
    swap = on_session.index(alters[-1][1])
    assert "ts_utc IS NULL" in on_session[swap - 3]
    assert "HAVING COUNT(*) > 1" in on_session[swap - 2]
    assert session.closed


def test_dry_run_opens_no_session_and_writes_nothing(capsys):
    backend = FakeDb(_table())
    real, log, _ = _pooled_db(backend)
    assert mig.main(["--dry-run"], lambda: real) == 0
    assert all(s.startswith("SELECT") for _, s in log)
    assert backend.writes == []
