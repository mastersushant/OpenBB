"""Tests for ``portfolio_utils/enrich_nport_isin_tickers.py`` (#66). No DB, no network."""

# ruff: noqa: D103
from __future__ import annotations

import os
import sqlite3
import sys
from unittest.mock import patch

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.abspath(os.path.join(_PKG_DIR, "..", "..", ".."))
for _p in (
    os.path.join(_PKG_DIR, "portfolio_utils"),
    os.path.join(_REPO_ROOT, "openbb_platform", "providers", "sec"),
    os.path.join(_REPO_ROOT, "openbb_platform", "providers", "fmp_cached"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import enrich_nport_isin_tickers as mod  # noqa: E402

AAPL = "US0378331005"


def _match(ticker, *, sec2="Common Stock", exch="US"):
    """One OpenFIGI v3 /mapping match."""
    return {
        "figi": "BBG000B9XRY4",
        "compositeFIGI": "BBG000B9XRY4",
        "shareClassFIGI": "BBG001S5N8V8",
        "securityType": "Common Stock",
        "securityType2": sec2,
        "marketSector": "Equity",
        "exchCode": exch,
        "ticker": ticker,
        "name": "APPLE INC",
        "currency": "USD",
    }


def _job(ticker, **kw):
    return {"data": [_match(ticker, **kw)]}


def _run(isins, jobs, **kw):
    writes, calls = [], []

    def fake_map(chunk, **_k):
        calls.append(list(chunk))
        return {i: jobs[i] for i in chunk if i in jobs}

    def fake_tx(rows, sql=None):
        writes.append((list(rows), sql))
        return len(rows)

    with patch(
        "openbb_sec.utils.openfigi.map_isins", side_effect=fake_map
    ), patch.object(mod, "transactional_execute", side_effect=fake_tx):
        stats = mod.enrich(isins, api_key=None, **kw)
    return stats, writes, calls


def test_uses_map_isins_not_map_cusips():
    with patch(
        "openbb_sec.utils.openfigi.map_cusips", side_effect=AssertionError("cusip")
    ):
        _, _, calls = _run([AAPL], {AAPL: _job("AAPL")})
    assert calls == [[AAPL]]


def test_writes_ticker_with_guarded_update():
    stats, writes, _ = _run([AAPL], {AAPL: _job("AAPL")})
    assert writes == [([("AAPL", AAPL)], mod.UPDATE_TICKER_SQL)]
    assert stats["mapped_ok"] == 1 and stats["written"] == 1


def test_dry_run_no_writes():
    stats, writes, _ = _run([AAPL], {AAPL: _job("AAPL")}, dry_run=True)
    assert writes == [] and stats["mapped_ok"] == 1 and stats["written"] == 0


def test_empty_input_zero_stats():
    stats, writes, calls = _run([], {})
    assert calls == [] and writes == []
    assert stats == dict.fromkeys(
        ("requested", "mapped_ok", "ambiguous", "no_match", "errors", "written"), 0
    )


def test_no_match_ambiguous_error_leave_ticker_unwritten():
    jobs = {
        "A" * 12: {"warning": "No identifier found."},
        "B" * 12: _job("X", exch="LN"),  # data but no US-composite survivor
        "C" * 12: {"error": "Invalid idValue"},
    }
    stats, writes, _ = _run(list(jobs), jobs)
    assert writes == []
    assert (stats["no_match"], stats["ambiguous"], stats["errors"]) == (1, 1, 1)


def test_overlong_ticker_skipped():
    stats, writes, _ = _run([AAPL], {AAPL: _job("X" * 17)})
    assert writes == [] and stats["no_match"] == 1


def test_batches_by_policy_size_and_max_batches():
    isins = [f"US{i:010d}" for i in range(25)]  # keyless batch = 10
    _, _, calls = _run(isins, {})
    assert [len(c) for c in calls] == [10, 10, 5]
    _, _, calls = _run(isins, {}, max_batches=1)
    assert [len(c) for c in calls] == [10]


def test_map_failure_drops_batch_and_continues():
    isins = [f"US{i:010d}" for i in range(12)]
    n = {"c": 0}

    def flaky(chunk, **_k):
        n["c"] += 1
        if n["c"] == 1:
            raise RuntimeError("boom")
        return {}

    with patch("openbb_sec.utils.openfigi.map_isins", side_effect=flaky):
        stats = mod.enrich(isins, api_key=None)
    assert stats["errors"] == 12 and n["c"] == 2  # 10 dropped + 2 missing from reply


def test_write_failure_counts_errors_and_continues():
    with patch(
        "openbb_sec.utils.openfigi.map_isins", return_value={AAPL: _job("AAPL")}
    ), patch.object(
        mod, "transactional_execute", side_effect=RuntimeError("rolled back")
    ):
        stats = mod.enrich([AAPL], api_key=None)
    assert stats["errors"] == 1 and stats["written"] == 0


class _FakeDb:
    def __init__(self, configured, honours):
        import contextvars

        self._database_override = contextvars.ContextVar("o", default=None)
        self._configured, self._honours = configured, honours

    @staticmethod
    def safe_identifier(name):
        return name

    def get_connection_pool(self):
        o = self._database_override.get()
        name = o if (o and self._honours) else self._configured

        class _P:
            connection_params = {"database": name}

        return _P()


def test_main_aborts_exit_2_when_database_flag_not_honoured(caplog):
    db = _FakeDb("live_db", honours=False)
    with patch.object(mod._base, "_db", return_value=db), patch.object(
        mod, "select_target_isins", side_effect=AssertionError("ran past abort")
    ):
        assert mod.main(["--dry-run", "--database", "scratch_db"]) == 2
    assert "--database 'scratch_db'" in caplog.text


def test_main_database_flag_wins_over_user_settings_and_logs_name(caplog):
    caplog.set_level("INFO")
    db = _FakeDb("live_db", honours=True)
    with patch.object(mod._base, "_db", return_value=db), patch.object(
        mod, "select_target_isins", return_value=[]
    ), patch("openbb_sec.utils.openfigi.init_openfigi_cache"):
        rc = mod.main(["--dry-run", "--database", "scratch_db"])
    assert rc == 0 and "target database: scratch_db" in caplog.text


def test_main_pins_database_and_dry_run_never_writes(monkeypatch):
    monkeypatch.delenv("DB_NAME", raising=False)
    with patch.object(
        mod._base, "_db", return_value=_FakeDb("live_db", honours=True)
    ), patch.object(mod, "select_target_isins", return_value=[AAPL]), patch(
        "openbb_sec.utils.openfigi.init_openfigi_cache"
    ), patch(
        "openbb_sec.utils.openfigi.map_isins", return_value={AAPL: _job("AAPL")}
    ), patch.object(
        mod, "transactional_execute", side_effect=AssertionError("dry-run wrote")
    ):
        rc = mod.main(["--dry-run", "--database", "scratch_db"])
        assert rc == 0


def test_main_returns_1_when_select_fails():
    with patch.object(
        mod, "select_target_isins", side_effect=RuntimeError("no table")
    ), patch("openbb_sec.utils.openfigi.init_openfigi_cache"):
        assert mod.main(["--dry-run"]) == 1


def test_module_reuses_base_module_that_loads_dotenv():
    import enrich_cusip_figi

    assert mod._base is enrich_cusip_figi  # noqa: SLF001


# --- SQL semantics against SQLite (R6): the real statements, %s -> ? -------
def _sqlite():
    c = sqlite3.connect(":memory:")
    c.execute(
        "CREATE TABLE sec_nport_holdings "
        "(accession_number, holding_key, ticker, cusip, isin, value_usd)"
    )
    c.executemany(
        "INSERT INTO sec_nport_holdings VALUES (?,?,?,?,?,?)",
        [
            ("a1", "1", None, None, AAPL, 10),  # target
            ("a2", "1", None, None, AAPL, 5),  # same ISIN, other filing
            ("a3", "1", "KEEP", None, AAPL, 7),  # R6: ticker present
            ("a4", "1", None, "037833100", AAPL, 7),  # has CUSIP -> other tool
            ("a5", "1", None, None, "US5949181045", 3),  # other ISIN
        ],
    )
    return c


def test_update_sql_never_overwrites_ticker_or_cusip_rows():
    c = _sqlite()
    c.execute(mod.UPDATE_TICKER_SQL.replace("%s", "?"), ("AAPL", AAPL))
    got = dict(c.execute("SELECT accession_number, ticker FROM sec_nport_holdings"))
    assert got == {"a1": "AAPL", "a2": "AAPL", "a3": "KEEP", "a4": None, "a5": None}


def test_select_sql_targets_only_unticked_cusipless_isins():
    rows = _sqlite().execute(mod.SELECT_TARGET_ISINS_SQL).fetchall()
    assert [r[0] for r in rows] == [AAPL, "US5949181045"]
    assert rows[0][1] == 15  # only the eligible rows count
