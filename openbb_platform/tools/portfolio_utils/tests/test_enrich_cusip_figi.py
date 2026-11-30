"""Regression tests for ``portfolio_utils/enrich_cusip_figi.py`` review-feedback fixes (PR #95).

Covers the four behaviors flagged in code review:
- A: ``--sleep`` is plumbed end-to-end into ``enrich()`` (was silently ignored)
- B: ``--database`` sets ``DB_NAME`` env before the first DB call (was silently ignored)
- C: ``transactional_upsert_cusip_map`` uses BEGIN/COMMIT/ROLLBACK so a failing
     batch leaves zero rows behind (was using autocommit + silently partial-writing)
- E: ``load_dotenv`` is called at module load so ``OPEN_FIGI_API_KEY`` from
     ``.env`` reaches ``os.environ`` (was silently downgrading to keyless)
"""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

# Make the portfolio_utils inner package + repo-root providers importable.
_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS_DIR = os.path.join(_PKG_DIR, "portfolio_utils")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

# Repo root sits 4 levels above the tests dir:
# openbb_platform/tools/portfolio_utils/tests/  ->  parents[3] is repo root.
_REPO_ROOT = os.path.abspath(os.path.join(_PKG_DIR, "..", "..", ".."))
for _p in (
    os.path.join(_REPO_ROOT, "openbb_platform", "providers", "sec"),
    os.path.join(_REPO_ROOT, "openbb_platform", "providers", "fmp_cached"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import enrich_cusip_figi  # noqa: E402

# ---------------------------------------------------------------------------
# Fix A: --sleep is plumbed into enrich()
# ---------------------------------------------------------------------------


def test_enrich_signature_accepts_extra_sleep():
    """The enrich() function must accept extra_sleep as a kw arg (review fix A)."""
    import inspect

    sig = inspect.signature(enrich_cusip_figi.enrich)
    assert "extra_sleep" in sig.parameters, (
        "enrich() must accept extra_sleep (review fix A — --sleep was silently dropped)"
    )
    # Default should be 0.0 so existing callers don't change behavior
    assert sig.parameters["extra_sleep"].default == 0.0


def test_enrich_extra_sleep_calls_time_sleep_between_batches():
    """extra_sleep > 0 triggers time.sleep between batches (but not after the last)."""
    # Two batches of size 100; extra_sleep=0.7 → expect exactly one sleep(0.7)
    cusips = ["c" * 9] * 150
    sleeps: list[float] = []

    with patch.object(enrich_cusip_figi.time, "sleep", sleeps.append), \
         patch("openbb_sec.utils.openfigi.map_cusips", return_value={}), \
         patch("openbb_sec.utils.openfigi.select_match", return_value=None):
        enrich_cusip_figi.enrich(
            cusips,
            api_key="fake-key",  # keyed → batch_size 100 → 2 batches
            refresh=False,
            dry_run=True,
            audit_disagreements=False,
            max_batches=None,
            extra_sleep=0.7,
        )

    # Exactly one extra_sleep call (after batch 1, NOT after batch 2)
    extra_sleeps = [s for s in sleeps if s == 0.7]
    assert len(extra_sleeps) == 1, (
        f"expected exactly 1 extra_sleep call between 2 batches, got {extra_sleeps}"
    )


def test_enrich_no_extra_sleep_when_zero():
    """extra_sleep=0.0 (the default) means no extra sleep calls."""
    sleeps: list[float] = []

    with patch.object(enrich_cusip_figi.time, "sleep", sleeps.append), \
         patch("openbb_sec.utils.openfigi.map_cusips", return_value={}), \
         patch("openbb_sec.utils.openfigi.select_match", return_value=None):
        enrich_cusip_figi.enrich(
            ["c" * 9] * 150,
            api_key="fake-key",
            refresh=False,
            dry_run=True,
            audit_disagreements=False,
            max_batches=None,
            extra_sleep=0.0,
        )

    assert 0.0 not in sleeps, "extra_sleep=0 should not call time.sleep(0)"


# ---------------------------------------------------------------------------
# Fix B: --database sets DB_NAME env before _db() is touched
# ---------------------------------------------------------------------------


def test_main_sets_db_name_env_when_database_flag_given(monkeypatch):
    """--database X should set os.environ['DB_NAME']=X before the first _db() call (review fix B)."""
    captured_env_at_init: dict = {}

    def fake_init():
        # Snapshot DB_NAME at the moment init_openfigi_cache fires (right after the env should be set)
        captured_env_at_init["DB_NAME"] = os.environ.get("DB_NAME")

    # Stub out everything past env-setting so main() can run end-to-end
    monkeypatch.setattr(sys, "argv", ["enrich_cusip_figi.py", "--database", "fake_db_xyz", "--dry-run"])
    with patch("openbb_sec.utils.openfigi.init_openfigi_cache", side_effect=fake_init), \
         patch("openbb_sec.utils.openfigi.resolve_credentials", return_value=(None, "keyless")), \
         patch.object(enrich_cusip_figi, "select_target_cusips", return_value=[]), \
         patch.object(enrich_cusip_figi, "enrich", return_value={"requested": 0, "mapped_ok": 0,
            "ambiguous": 0, "no_match": 0, "errors": 0, "disagreements": 0, "written": 0}):
        rc = enrich_cusip_figi.main()

    assert rc == 0
    assert captured_env_at_init.get("DB_NAME") == "fake_db_xyz", (
        f"--database fake_db_xyz must set DB_NAME before init_openfigi_cache fires; "
        f"got DB_NAME={captured_env_at_init.get('DB_NAME')!r}"
    )


def test_main_does_not_touch_db_name_env_when_database_flag_omitted(monkeypatch):
    """Without --database, DB_NAME stays whatever it already was (no clobbering)."""
    monkeypatch.setenv("DB_NAME", "preexisting_env_value")
    monkeypatch.setattr(sys, "argv", ["enrich_cusip_figi.py", "--dry-run"])
    with patch("openbb_sec.utils.openfigi.init_openfigi_cache"), \
         patch("openbb_sec.utils.openfigi.resolve_credentials", return_value=(None, "keyless")), \
         patch.object(enrich_cusip_figi, "select_target_cusips", return_value=[]), \
         patch.object(enrich_cusip_figi, "enrich", return_value={"requested": 0, "mapped_ok": 0,
            "ambiguous": 0, "no_match": 0, "errors": 0, "disagreements": 0, "written": 0}):
        enrich_cusip_figi.main()

    assert os.environ.get("DB_NAME") == "preexisting_env_value"


# ---------------------------------------------------------------------------
# Fix C: transactional_upsert_cusip_map rolls back on failure
# ---------------------------------------------------------------------------


def test_transactional_upsert_rolls_back_on_executemany_failure():
    """When executemany raises, the helper rolls back and re-raises (review fix C)."""
    rows = [("c0", "ISSUER", "AAA", "Common Stock", "BBG0", "openfigi", None)]

    fake_cursor = MagicMock()
    fake_cursor.executemany.side_effect = RuntimeError("simulated mid-batch failure")

    fake_conn = MagicMock()
    fake_conn.cursor.return_value.__enter__.return_value = fake_cursor
    fake_conn.cursor.return_value.__exit__.return_value = False

    fake_pool_ctx = MagicMock()
    fake_pool_ctx.get_connection.return_value.__enter__.return_value = fake_conn
    fake_pool_ctx.get_connection.return_value.__exit__.return_value = False

    fake_db = MagicMock()
    fake_db.get_connection_pool.return_value = fake_pool_ctx

    with patch.object(enrich_cusip_figi, "_db", return_value=fake_db), \
         pytest.raises(RuntimeError, match="simulated mid-batch failure"):
        enrich_cusip_figi.transactional_upsert_cusip_map(rows)

    # Critical assertions: autocommit was flipped off, then rollback was called,
    # then autocommit was restored.
    autocommit_calls = [call.args[0] for call in fake_conn.autocommit.call_args_list]
    assert autocommit_calls == [False, True], (
        f"expected autocommit(False) then autocommit(True), got {autocommit_calls}"
    )
    fake_conn.rollback.assert_called_once()
    fake_conn.commit.assert_not_called()


def test_transactional_upsert_commits_on_success():
    """Happy path: rows are committed and rowcount is returned."""
    rows = [("c1", "I", "B", None, "BBG", "openfigi", None)] * 3

    fake_cursor = MagicMock()
    fake_cursor.rowcount = 6  # MySQL ON DUPLICATE KEY UPDATE returns 2 per upsert

    fake_conn = MagicMock()
    fake_conn.cursor.return_value.__enter__.return_value = fake_cursor
    fake_conn.cursor.return_value.__exit__.return_value = False

    fake_pool_ctx = MagicMock()
    fake_pool_ctx.get_connection.return_value.__enter__.return_value = fake_conn
    fake_pool_ctx.get_connection.return_value.__exit__.return_value = False

    fake_db = MagicMock()
    fake_db.get_connection_pool.return_value = fake_pool_ctx

    with patch.object(enrich_cusip_figi, "_db", return_value=fake_db):
        result = enrich_cusip_figi.transactional_upsert_cusip_map(rows)

    assert result == 6
    fake_conn.commit.assert_called_once()
    fake_conn.rollback.assert_not_called()
    # Autocommit restored even on success
    autocommit_calls = [call.args[0] for call in fake_conn.autocommit.call_args_list]
    assert autocommit_calls == [False, True]


def test_transactional_upsert_empty_rows_is_noop():
    """Empty input returns 0 without touching the connection pool."""
    fake_db = MagicMock()
    with patch.object(enrich_cusip_figi, "_db", return_value=fake_db):
        result = enrich_cusip_figi.transactional_upsert_cusip_map([])
    assert result == 0
    fake_db.get_connection_pool.assert_not_called()


# ---------------------------------------------------------------------------
# Fix E: load_dotenv ran at module import (so .env keys reach os.environ)
# ---------------------------------------------------------------------------


def test_module_loads_dotenv_at_import():
    """The module's top-level should call load_dotenv with the repo-root .env (review fix E)."""
    # We can't easily assert "was called at import" after the fact, but we can
    # assert the module owns a `load_dotenv` symbol (proving the import + soft-guard
    # ran without crashing on systems where python-dotenv is installed) AND that
    # the source file references load_dotenv near the top.
    import pathlib

    src = pathlib.Path(enrich_cusip_figi.__file__).read_text(encoding="utf-8")
    head = src[:3500]  # first ~3.5KB of file (past docstring + imports + load_dotenv block)
    assert "load_dotenv" in head, (
        "enrich_cusip_figi.py must call load_dotenv at module top-of-file (review fix E); "
        "otherwise the OPEN_FIGI_API_KEY tier of R2's credential ladder silently misses."
    )
    assert '_PROJECT_ROOT / ".env"' in head, (
        "load_dotenv must point at PROJECT_ROOT/.env to honor the sibling convention."
    )


# ---------------------------------------------------------------------------
# #12: age-based FIGI refresh (refresh_stale_figis)
# ---------------------------------------------------------------------------

_AAPL_MATCH_JOB = {
    "data": [
        {
            "figi": "BBG000B9XRY4",
            "name": "APPLE INC",
            "ticker": "AAPL",
            "exchCode": "US",
            "compositeFIGI": "BBG000B9XRY4",
            "securityType": "Common Stock",
            "securityType2": "Common Stock",
            "marketSector": "Equity",
        }
    ]
}
_NEW_FIGI_JOB = {
    "data": [
        {**_AAPL_MATCH_JOB["data"][0], "figi": "BBG000NEWFG1", "compositeFIGI": "BBG000NEWFG1"}
    ]
}
_NO_MATCH_JOB = {"warning": "No identifier found."}


def _stale(cusip, ticker, figi, source):
    return {"cusip": cusip, "ticker": ticker, "figi": figi, "source": source}


def _run_refresh(rows, jobs, dry_run=False, caplog=None):
    """Run refresh_stale_figis with fakes; return (stats, written_rows, map_calls)."""
    written: list[tuple] = []
    calls: list[list[str]] = []

    def fake_map(chunk, **kw):
        calls.append(list(chunk))
        assert kw.get("refresh") is True, "refresh must bypass the cache"
        return {c: jobs[c] for c in chunk if c in jobs}

    def fake_write(batch, sql=None):
        written.extend(batch)
        return len(batch)

    with patch("openbb_sec.utils.openfigi.map_cusips", side_effect=fake_map), patch.object(
        enrich_cusip_figi, "transactional_upsert_cusip_map", side_effect=fake_write
    ), patch("openbb_sec.utils.openfigi.time.sleep", lambda s: None):
        stats = enrich_cusip_figi.refresh_stale_figis(
            rows, api_key=None, dry_run=dry_run, extra_sleep=0.0
        )
    return stats, written, calls


def test_select_stale_rows_queries_old_refreshable_sources_only():
    captured = {}

    def fake_query(sql, params=()):
        captured["sql"], captured["params"] = sql, params
        return [_stale("037833100", "AAPL", "BBG000B9XRY4", "openfigi")]

    fake_db = MagicMock(execute_query=fake_query)
    with patch.object(enrich_cusip_figi, "_db", return_value=fake_db):
        rows = enrich_cusip_figi.select_stale_rows(staleness_days=540, limit=5)
    assert rows[0]["cusip"] == "037833100"
    sql = captured["sql"]
    assert "'openfigi'" in sql and "'seed'" in sql and "'fmp_profile'" in sql
    assert "openfigi_ambiguous" not in sql
    assert "updated_at <" in sql
    cutoff = captured["params"][0]
    from datetime import datetime, timedelta

    delta = datetime.utcnow() - cutoff
    assert timedelta(days=539) < delta < timedelta(days=541)


def test_select_stale_rows_applies_limit():
    fake_db = MagicMock(
        execute_query=lambda sql, params=(): [_stale(f"{i:09d}", None, None, "seed") for i in range(10)]
    )
    with patch.object(enrich_cusip_figi, "_db", return_value=fake_db):
        assert len(enrich_cusip_figi.select_stale_rows(staleness_days=540, limit=3)) == 3


def test_refresh_unchanged_figi_bumps_updated_at_only():
    rows = [_stale("037833100", "AAPL", "BBG000B9XRY4", "openfigi")]
    stats, written, _ = _run_refresh(rows, {"037833100": _AAPL_MATCH_JOB})
    assert stats["unchanged"] == 1 and stats["changed"] == 0
    (cusip_row,) = written
    # (figi, ticker, issuer_name, title_class, source, updated_at, cusip)
    assert cusip_row[0] is None and cusip_row[1] is None  # nothing but the timestamp moves
    assert cusip_row[4] == "openfigi" and cusip_row[6] == "037833100"


def test_refresh_changed_figi_warns_and_updates_openfigi_row(caplog):
    rows = [_stale("037833100", "AAPL", "BBG000B9XRY4", "openfigi")]
    with caplog.at_level("WARNING", logger="enrich_cusip_figi"):
        stats, written, _ = _run_refresh(rows, {"037833100": _NEW_FIGI_JOB})
    assert stats["changed"] == 1
    msgs = [r.getMessage() for r in caplog.records if "figi changed" in r.getMessage()]
    assert len(msgs) == 1
    for token in ("037833100", "AAPL", "BBG000B9XRY4", "BBG000NEWFG1"):
        assert token in msgs[0]
    (row,) = written
    assert row[0] == "BBG000NEWFG1" and row[1] == "AAPL" and row[4] == "openfigi"


def test_refresh_changed_figi_never_overwrites_seed_ticker():
    rows = [_stale("037833100", "AAPL-SEED", "BBG000B9XRY4", "seed")]
    stats, written, _ = _run_refresh(rows, {"037833100": _NEW_FIGI_JOB})
    (row,) = written
    assert row[0] == "BBG000NEWFG1"
    assert row[1] is None  # ticker untouched (R6)
    assert row[2] is None  # issuer name untouched
    assert row[4] == "seed"  # provenance preserved


def test_refresh_no_longer_found_openfigi_row_flagged_ambiguous_keeping_history():
    rows = [_stale("037833100", "AAPL", "BBG000B9XRY4", "openfigi")]
    stats, written, _ = _run_refresh(rows, {"037833100": _NO_MATCH_JOB})
    assert stats["ambiguous"] == 1
    (row,) = written
    assert row[4] == "openfigi_ambiguous"
    assert row[0] is None and row[1] is None  # stored figi/ticker kept, not deleted


def test_refresh_no_longer_found_seed_row_keeps_source_and_bumps():
    rows = [_stale("037833100", "AAPL", "BBG000B9XRY4", "seed")]
    stats, written, _ = _run_refresh(rows, {"037833100": _NO_MATCH_JOB})
    assert stats["ambiguous"] == 1
    assert written[0][4] == "seed"


def test_refresh_api_error_row_is_skipped_not_overwritten():
    rows = [_stale("037833100", "AAPL", "BBG000B9XRY4", "openfigi")]
    stats, written, _ = _run_refresh(rows, {"037833100": {"error": "boom"}})
    assert stats["errors"] == 1 and written == []


def test_refresh_dry_run_makes_no_calls_and_no_writes():
    rows = [_stale("037833100", "AAPL", "BBG000B9XRY4", "openfigi")]
    stats, written, calls = _run_refresh(rows, {}, dry_run=True)
    assert calls == [] and written == []
    assert stats["requested"] == 1


def test_refresh_batches_by_policy_size():
    rows = [_stale(f"{i:09d}", None, None, "seed") for i in range(25)]  # keyless = 10
    _, _, calls = _run_refresh(rows, {r["cusip"]: _NO_MATCH_JOB for r in rows})
    assert [len(c) for c in calls] == [10, 10, 5]


def test_main_refresh_stale_dry_run_does_not_map(monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["enrich_cusip_figi.py", "--refresh-stale", "--staleness-days", "100", "--dry-run"]
    )
    seen = {}

    def fake_select(*, staleness_days, limit):
        seen["days"] = staleness_days
        return [_stale("037833100", "AAPL", "BBG000B9XRY4", "openfigi")]

    with patch.object(enrich_cusip_figi, "select_stale_rows", side_effect=fake_select), patch(
        "openbb_sec.utils.openfigi.init_openfigi_cache"
    ), patch(
        "openbb_sec.utils.openfigi.map_cusips",
        side_effect=AssertionError("dry-run must not call OpenFIGI"),
    ):
        assert enrich_cusip_figi.main() == 0
    assert seen["days"] == 100


# ---------------------------------------------------------------------------
# #12: Tools/refresh_cusip_figi.py thin entry point
# ---------------------------------------------------------------------------
def test_refresh_cusip_figi_wrapper_invokes_refresh_path(monkeypatch):
    import refresh_cusip_figi

    monkeypatch.setattr(sys, "argv", ["refresh_cusip_figi.py", "--dry-run", "--limit", "5"])
    seen = {}

    def fake_select(*, staleness_days, limit):
        seen["days"], seen["limit"] = staleness_days, limit
        return [_stale("037833100", "AAPL", "BBG000B9XRY4", "openfigi")]

    with patch.object(enrich_cusip_figi, "select_stale_rows", side_effect=fake_select), patch(
        "openbb_sec.utils.openfigi.init_openfigi_cache"
    ), patch(
        "openbb_sec.utils.openfigi.map_cusips",
        side_effect=AssertionError("dry-run must not call OpenFIGI"),
    ), patch.object(
        enrich_cusip_figi, "select_target_cusips", side_effect=AssertionError("not the enrich path")
    ):
        assert refresh_cusip_figi.main() == 0
    assert seen == {"days": enrich_cusip_figi.DEFAULT_STALENESS_DAYS, "limit": 5}
