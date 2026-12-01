"""Offline tests for scripts/fmp_cached_migrate_mcp_expires_index.py and the
``expires_at`` index in the MCP store DDL (#1422). No database is touched."""

# pylint: disable=protected-access

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[4]
    / "scripts"
    / "fmp_cached_migrate_mcp_expires_index.py"
)
_spec = importlib.util.spec_from_file_location("fmp_cached_migrate_mcp_idx", SCRIPT)
mig = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mig
_spec.loader.exec_module(mig)


class FakeDb:
    """Records every statement; emulates the information_schema lookups."""

    def __init__(self, *, exists=True, indexed=False, database="scratch_db"):
        self.exists, self.indexed, self.database = exists, indexed, database
        self.statements: list[str] = []
        self.pinned = None
        self.trx_error = False

    def pin(self, database):
        self.pinned = database
        return self.database

    def query(self, sql, params=()):
        if "innodb_trx" in sql:
            if self.trx_error:
                raise RuntimeError("1227 PROCESS privilege")
            return [{"n": 0}]
        if "information_schema.TABLES" in sql:
            return [{"n": 1}] if self.exists else []
        if "information_schema.STATISTICS" in sql:
            return [{"INDEX_NAME": "x"}] if self.indexed else []
        raise AssertionError(sql)

    def execute_session(self, statements):
        for sql in statements:
            self.statements.append(sql)
            if sql.startswith("ALTER"):
                self.indexed = True


def test_ddl_contains_the_expires_index_and_matches_the_prune_filter():
    from openbb_fmp_cached.utils import cache_schema  # noqa: PLC0415

    ddl = cache_schema.FMP_MCP_TABLE_COLUMNS["fmp_mcp_ephemeral"]
    assert f"INDEX {mig.INDEX} (expires_at)" in ddl
    assert "INDEX" not in cache_schema.FMP_MCP_TABLE_COLUMNS["fmp_mcp_document"]
    assert "(expires_at)" in mig.add_index_sql() and "LOCK=NONE" in mig.add_index_sql()


def test_sqlite_store_creates_the_index_idempotently():
    store_mod = pytest.importorskip("openbb_fmp_cached_mcp.store")
    db = store_mod.SqliteDatabase(":memory:")
    store = store_mod.Store(db)
    store.create_tables()
    store.create_tables()
    rows = db.query("SELECT name FROM sqlite_master WHERE type='index'")
    assert store_mod.EXPIRES_INDEX in {r["name"] for r in rows}


def test_dry_run_writes_nothing(capsys):
    db = FakeDb()
    assert mig.main([], db_factory=lambda: db) == 0
    assert db.statements == []
    assert "dry run: nothing written" in capsys.readouterr().out


def test_apply_requires_database():
    with pytest.raises(SystemExit):
        mig.main(["--apply"], db_factory=FakeDb)


def test_apply_adds_the_index_once_and_is_idempotent(capsys):
    db = FakeDb()
    assert mig.main(["--apply", "--database", "scratch_db"], lambda: db) == 0
    alters = [s for s in db.statements if s.startswith("ALTER")]
    assert len(alters) == 1 and db.pinned == "scratch_db"
    assert mig.main(["--apply", "--database", "scratch_db"], lambda: db) == 0
    assert len([s for s in db.statements if s.startswith("ALTER")]) == 1
    assert "present" in capsys.readouterr().out


def test_wrong_database_aborts_before_any_write():
    class Wrong(FakeDb):
        def pin(self, database):
            raise mig.MigrationAborted("resolves to other")

    db = Wrong()
    assert mig.main(["--apply", "--database", "scratch_db"], lambda: db) == 2
    assert db.statements == []


def test_missing_process_privilege_is_tolerated(capsys):
    db = FakeDb()
    db.trx_error = True
    assert mig.main([], db_factory=lambda: db) == 0
    assert "no PROCESS privilege" in capsys.readouterr().out


def test_missing_table_is_a_no_op():
    db = FakeDb(exists=False)
    assert mig.main(["--apply", "--database", "scratch_db"], lambda: db) == 0
    assert db.statements == []


class _Conn:
    """Fake connection; every statement is recorded against this object."""

    def __init__(self, log):
        self.log, self.closed = log, False

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.log.append((self, sql))

    def fetchall(self):
        return [{"INDEX_NAME": "x"}] if any("ALTER" in s for _, s in self.log) else []

    def close(self):
        self.closed = True


def _fake_database_module(log):
    """Mirror fmp_cached: ``execute_query`` opens a NEW connection per call."""
    import contextlib  # noqa: PLC0415
    import types  # noqa: PLC0415

    conns = []

    @contextlib.contextmanager
    def get_connection():
        conn = _Conn(log)
        conns.append(conn)
        try:
            yield conn
        finally:
            conn.close()

    def execute_query(sql, params=()):
        with get_connection() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if sql.strip().upper().startswith("SELECT") else 0

    pool = types.SimpleNamespace(get_connection=get_connection)
    return types.SimpleNamespace(
        execute_query=execute_query, get_connection_pool=lambda: pool, conns=conns
    )


def test_lock_wait_timeout_and_alter_share_one_connection_in_order():
    log: list = []
    db = mig.FmpCachedDb.__new__(mig.FmpCachedDb)
    db._db = _fake_database_module(log)
    assert mig.apply(db) == "added"
    writes = [(c, s) for c, s in log if not s.upper().startswith("SELECT")]
    assert [s.split()[0] for _, s in writes] == ["SET", "ALTER"]
    assert "lock_wait_timeout" in writes[0][1]
    assert writes[0][0] is writes[1][0], "SET and ALTER ran on different connections"
    assert writes[0][0].closed
