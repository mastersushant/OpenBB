"""Offline tests for scripts/fmp_cached_migrate_news_indexes.py and the
held-symbol + time-window indexes in the news / filings DDL (#189).

No database is touched: the script runs against a fake pool whose fake
connection records every statement.
"""

# pylint: disable=protected-access

import contextlib
import importlib.util
import sys
import types
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[4]
    / "scripts"
    / "fmp_cached_migrate_news_indexes.py"
)
_spec = importlib.util.spec_from_file_location("fmp_cached_migrate_news_idx", SCRIPT)
mig = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mig
_spec.loader.exec_module(mig)

ALL_COLUMNS = ("id", "symbol", "date", "is_valid", "cached_at")


class OperationalError(Exception):
    """Stands in for pymysql's error class (args[0] is the MySQL code)."""


class FakeServer:
    """In-memory catalogue: tables, columns and indexes per table."""

    def __init__(self, *, database="scratch_db", tables=None):
        self.database = database
        self.tables = (
            tables
            if tables is not None
            else {name: {"columns": ALL_COLUMNS, "indexes": {}} for name in mig.INDEXES}
        )
        self.trx_error_code = None
        self.fail_alter = False
        self.log: list = []  # (connection, sql)
        self.conns: list = []


class FakeConn:
    """Fake connection; every statement is recorded against this object."""

    def __init__(self, server):
        self.server, self.closed = server, False
        self._rows: list = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):  # noqa: PLR0912
        assert not self.closed, "statement on a closed connection"
        self.server.log.append((self, sql))
        srv, text = self.server, " ".join(sql.split())
        self._rows = []
        if text.startswith("SELECT DATABASE()"):
            self._rows = [{"db": srv.database}]
        elif "innodb_trx" in text:
            if srv.trx_error_code is not None:
                raise OperationalError(srv.trx_error_code, "Access denied; PROCESS")
            self._rows = [{"n": 0}]
        elif "information_schema.TABLES" in text:
            self._rows = [{"n": 1}] if params[0] in srv.tables else []
        elif text.startswith("SHOW COLUMNS FROM"):
            table = text.split()[3]
            self._rows = [{"Field": c} for c in srv.tables[table]["columns"]]
        elif text.startswith("SHOW INDEX FROM"):
            table = text.split()[3]
            for name, cols in srv.tables[table]["indexes"].items():
                for seq, col in enumerate(cols, start=1):
                    self._rows.append(
                        {"Key_name": name, "Seq_in_index": seq, "Column_name": col}
                    )
        elif text.startswith("SET SESSION"):
            pass
        elif text.startswith("ALTER TABLE"):
            if srv.fail_alter:
                raise OperationalError(1205, "Lock wait timeout exceeded")
            table, name = text.split()[2], text.split()[5]
            cols = text.split("(", 1)[1].split(")", 1)[0]
            srv.tables[table]["indexes"][name] = tuple(
                c.strip() for c in cols.split(",")
            )
        else:
            raise AssertionError(f"unexpected statement: {sql}")

    def fetchall(self):
        return list(self._rows)

    def close(self):
        self.closed = True


def _fake_database_module(server):
    """Mirror fmp_cached.utils.database: pool.get_connection() is a CM."""

    @contextlib.contextmanager
    def get_connection():
        conn = FakeConn(server)
        server.conns.append(conn)
        try:
            yield conn
        finally:
            conn.close()

    pool = types.SimpleNamespace(get_connection=get_connection)
    override = types.SimpleNamespace(value=None, set=lambda v: None)

    def _set(value):
        override.value = value

    override.set = _set
    return types.SimpleNamespace(
        get_connection_pool=lambda: pool,
        _database_override=override,
        safe_identifier=lambda n: n,
    )


def _run(server, argv):
    def factory():
        db = mig.FmpCachedDb.__new__(mig.FmpCachedDb)
        db._db = _fake_database_module(server)
        return db

    return mig.main(argv, db_factory=factory)


def _writes(server):
    return [
        s
        for _, s in server.log
        if s.split()[0].upper() in {"SET", "ALTER", "CREATE", "DROP"}
    ]


# --- DDL for fresh installs ------------------------------------------------


@pytest.mark.parametrize("table", sorted(mig.INDEXES))
def test_fresh_install_ddl_carries_the_same_index(monkeypatch, table):
    from openbb_fmp_cached.utils import cache_schema  # noqa: PLC0415

    captured: list[str] = []
    monkeypatch.setattr(cache_schema, "execute_query", lambda q, *a: captured.append(q))
    cache_schema.FLATTENED_TABLES[table]["schema"]()
    name, cols = mig.INDEXES[table]
    ddl = " ".join(captured[0].split())
    assert f"INDEX {name} ({', '.join(cols)})" in ddl
    assert f"CREATE TABLE IF NOT EXISTS {table} (" in ddl


def test_index_specs_lead_with_equality_columns_then_date():
    assert mig.INDEXES["company_news"][1] == ("symbol", "is_valid", "date")
    assert mig.INDEXES["company_filings"][1] == ("symbol", "is_valid", "date")
    assert mig.INDEXES["world_news"][1] == ("is_valid", "date")
    for table, (name, cols) in mig.INDEXES.items():
        sql = mig.add_index_sql(table, name, cols)
        assert "ALGORITHM=INPLACE, LOCK=NONE" in sql
        assert "SET STATEMENT" not in sql.upper()


# --- dry run ---------------------------------------------------------------


def test_dry_run_is_the_default_and_writes_nothing(capsys):
    server = FakeServer()
    assert _run(server, []) == 0
    assert _writes(server) == []
    out = capsys.readouterr().out
    assert "dry run: nothing written" in out
    assert out.count("would run: ALTER TABLE") == 3


def test_apply_requires_database():
    with pytest.raises(SystemExit):
        _run(FakeServer(), ["--apply"])


def test_wrong_database_aborts_before_any_write(capsys):
    server = FakeServer(database="other_db")
    assert _run(server, ["--apply", "--database", "scratch_db"]) == 2
    assert _writes(server) == []
    assert "ABORTED" in capsys.readouterr().err


# --- apply -----------------------------------------------------------------


def test_apply_runs_everything_on_one_connection_and_closes_it():
    server = FakeServer()
    assert _run(server, ["--apply", "--database", "scratch_db"]) == 0
    assert len(server.conns) == 1, "the migration opened more than one connection"
    conn = server.conns[0]
    assert all(c is conn for c, _ in server.log), "statements split across connections"
    assert conn.closed
    writes = _writes(server)
    assert writes[0] == f"SET SESSION lock_wait_timeout = {mig.LOCK_WAIT_TIMEOUT_S}"
    assert [w.split()[0] for w in writes] == ["SET", "ALTER", "ALTER", "ALTER"]
    for table, (name, cols) in mig.INDEXES.items():
        assert server.tables[table]["indexes"][name] == cols


def test_show_index_precedes_every_alter():
    server = FakeServer()
    _run(server, ["--apply", "--database", "scratch_db"])
    stmts = [s for _, s in server.log]
    for table in mig.INDEXES:
        alter = next(
            i for i, s in enumerate(stmts) if s.startswith(f"ALTER TABLE {table} ")
        )
        show = next(i for i, s in enumerate(stmts) if s == f"SHOW INDEX FROM {table}")
        assert show < alter


def test_apply_is_idempotent(capsys):
    server = FakeServer()
    assert _run(server, ["--apply", "--database", "scratch_db"]) == 0
    before = len([w for w in _writes(server) if w.startswith("ALTER")])
    assert _run(server, ["--apply", "--database", "scratch_db"]) == 0
    after = len([w for w in _writes(server) if w.startswith("ALTER")])
    assert before == after == 3
    assert capsys.readouterr().out.count(": present") >= 3


def test_existing_equivalent_index_under_another_name_is_skipped():
    server = FakeServer()
    server.tables["world_news"]["indexes"]["legacy_valid_date"] = (
        "is_valid",
        "date",
        "id",
    )
    assert _run(server, ["--apply", "--database", "scratch_db"]) == 0
    assert not any(w.startswith("ALTER TABLE world_news") for w in _writes(server))


def test_name_clash_with_different_columns_aborts_without_alter(capsys):
    server = FakeServer()
    name, _ = mig.INDEXES["company_news"]
    server.tables["company_news"]["indexes"][name] = ("symbol",)
    assert _run(server, ["--apply", "--database", "scratch_db"]) == 2
    assert not any(w.startswith("ALTER") for w in _writes(server))
    assert "ABORTED" in capsys.readouterr().err


def test_missing_table_or_column_is_skipped_never_altered(capsys):
    tables = {
        "company_news": {"columns": ("id", "symbol", "date"), "indexes": {}},
        "company_filings": {"columns": ALL_COLUMNS, "indexes": {}},
    }
    server = FakeServer(tables=tables)
    assert _run(server, ["--apply", "--database", "scratch_db"]) == 0
    alters = [w for w in _writes(server) if w.startswith("ALTER")]
    assert len(alters) == 1 and alters[0].startswith("ALTER TABLE company_filings ")
    out = capsys.readouterr().out
    assert "world_news: table missing" in out
    assert "company_news: columns missing (is_valid)" in out


def test_failed_alter_still_closes_the_connection():
    server = FakeServer()
    server.fail_alter = True
    with pytest.raises(OperationalError):
        _run(server, ["--apply", "--database", "scratch_db"])
    assert len(server.conns) == 1 and server.conns[0].closed


# --- PROCESS privilege -----------------------------------------------------


def test_error_1227_on_innodb_trx_is_tolerated(capsys):
    server = FakeServer()
    server.trx_error_code = 1227
    assert _run(server, ["--apply", "--database", "scratch_db"]) == 0
    assert "no PROCESS privilege" in capsys.readouterr().out
    assert len([w for w in _writes(server) if w.startswith("ALTER")]) == 3


def test_other_errors_on_innodb_trx_are_not_swallowed():
    server = FakeServer()
    server.trx_error_code = 2013
    with pytest.raises(OperationalError):
        _run(server, [])
    assert server.conns[0].closed


def test_no_mariadb_only_syntax_is_ever_sent():
    server = FakeServer()
    _run(server, ["--apply", "--database", "scratch_db"])
    assert not any("SET STATEMENT" in s.upper() for _, s in server.log)
