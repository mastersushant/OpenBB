"""Durable snapshot tables keep their last good copy when FMP fails (#1302).

``equity_profile``, ``equity_peers``, ``etf_holdings`` and
``institutional_ownership`` keep overwrite-on-refresh (a current snapshot),
are never pruned, and treat their TTL as a refresh-after interval: past it
the reader asks FMP again, and if every source fails it serves the stored
rows with a WARNING instead of returning nothing.

Hermetic: the shared ``mysqlish_seam`` SQLite double replaces each module's
``execute_query`` / ``execute_many``. The profile record is the real recorded
AAPL payload from the provider's VCR cassette (rule R1).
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
from openbb_fmp.models.equity_peers import FMPEquityPeersQueryParams
from openbb_fmp.models.equity_profile import FMPEquityProfileQueryParams
from openbb_fmp.models.etf_holdings import FMPEtfHoldingsQueryParams
from openbb_fmp.models.institutional_ownership import (
    FMPInstitutionalOwnershipQueryParams,
)
from openbb_fmp_cached.models import (
    equity_peers,
    equity_profile,
    etf_holdings,
    institutional_ownership,
)

PROFILE_CASSETTE = (
    Path(__file__).parent
    / "record/http/test_fmp_cached_fetchers"
    / "test_fmp_cached_equity_profile_fetcher_urllib3_v2.yaml"
)
STALE_MSG = "serving the last stored rows for"
_REAL_ETF_TRY_FMP = etf_holdings._try_fmp
_REAL_INST_TRY_FMP = institutional_ownership._try_fmp


def _ago(**kw) -> str:
    """A timestamp on the database clock (the SQLite seam runs in UTC)."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return (now - timedelta(**kw)).isoformat(sep=" ", timespec="seconds")


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def recorded_profile() -> dict[str, Any]:
    doc = yaml.safe_load(PROFILE_CASSETTE.read_text(encoding="utf-8"))
    for interaction in doc["interactions"]:
        body = interaction["response"]["body"]["string"]
        raw = body if isinstance(body, bytes) else body.encode()
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
        records = json.loads(raw)
        if isinstance(records, list) and records and "companyName" in records[0]:
            return records[0]
    raise AssertionError("cassette holds no profile record")


class Upstream:
    """FMP double: returns ``rows`` or raises when ``fail`` is set."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.fail = False
        self.calls = 0

    async def __call__(self, query, credentials, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("402 Payment Required (detail: leak-canary-7f3a)")
        return [dict(r) for r in self.rows]


def _stale_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if STALE_MSG in r.getMessage()]


# ---------------------------------------------------------------------------
# equity_profile
# ---------------------------------------------------------------------------

PROFILE_DDL = """
CREATE TABLE IF NOT EXISTS equity_profile (
    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT UNIQUE,
    company_name TEXT, exchange TEXT, industry TEXT, sector TEXT,
    market_cap REAL, price REAL, currency TEXT, country TEXT, website TEXT,
    data_json TEXT, is_valid BOOLEAN DEFAULT 1,
    cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


@pytest.fixture
def profile_env(mysqlish_seam, monkeypatch, recorded_profile):
    db = mysqlish_seam
    db.conn.executescript(PROFILE_DDL)
    up = Upstream([recorded_profile])
    monkeypatch.setattr(equity_profile, "execute_query", db)
    monkeypatch.setattr(equity_profile, "init_database", lambda: None)
    monkeypatch.setattr(equity_profile, "create_equity_profile_table", lambda: None)
    monkeypatch.setattr(
        equity_profile.FMPEquityProfileFetcher, "aextract_data", staticmethod(up)
    )
    return db, up, recorded_profile


def _profile():
    query = FMPEquityProfileQueryParams(symbol="AAPL")
    return _run(
        equity_profile.FMPCachedEquityProfileFetcher.aextract_data(
            query, {"fmp_api_key": "fake"}
        )
    )


def _seed_profile(db, record, age_days):
    db.conn.execute(
        "INSERT INTO equity_profile (symbol, data_json, cached_at) VALUES (?, ?, ?)",
        (
            "AAPL",
            json.dumps(dict(record, companyName="Stored Inc")),
            _ago(days=age_days),
        ),
    )
    db.conn.commit()


def test_profile_fresh_copy_is_served_without_fmp(profile_env):
    db, up, rec = profile_env
    _seed_profile(db, rec, age_days=1)
    assert _profile()[0]["companyName"] == "Stored Inc"
    assert up.calls == 0


def test_profile_past_refresh_interval_refetches(profile_env):
    db, up, rec = profile_env
    _seed_profile(db, rec, age_days=30)
    assert _profile()[0]["companyName"] == rec["companyName"]
    assert up.calls == 1


def test_profile_fmp_failure_serves_stored_copy(profile_env, caplog):
    db, up, rec = profile_env
    _seed_profile(db, rec, age_days=30)
    up.fail = True
    with caplog.at_level(logging.WARNING):
        rows = _profile()
    assert rows[0]["companyName"] == "Stored Inc"
    assert len(_stale_warnings(caplog)) == 1
    assert "leak-canary-7f3a" not in caplog.text


def test_profile_fmp_failure_with_nothing_stored_raises(profile_env):
    _, up, _ = profile_env
    up.fail = True
    with pytest.raises(RuntimeError):
        _profile()


# ---------------------------------------------------------------------------
# equity_peers
# ---------------------------------------------------------------------------

PEERS_DDL = """
CREATE TABLE IF NOT EXISTS equity_peers (
    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, company_name TEXT,
    price REAL, market_cap REAL, data_json TEXT, additional_fields TEXT,
    is_valid BOOLEAN DEFAULT 1, cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


@pytest.fixture
def peers_env(mysqlish_seam, monkeypatch):
    db = mysqlish_seam
    db.conn.executescript(PEERS_DDL)
    db.conn.execute(
        "INSERT INTO equity_peers (symbol, market_cap, data_json, "
        "additional_fields, cached_at) VALUES (?, ?, ?, ?, ?)",
        (
            "MSFT",
            3.0,
            json.dumps({"symbol": "MSFT", "companyName": "Microsoft", "mktCap": 3.0}),
            json.dumps({"parent_symbol": "AAPL"}),
            _ago(days=30),
        ),
    )
    db.conn.commit()
    up = Upstream([{"symbol": "GOOGL", "companyName": "Alphabet", "mktCap": 2.0}])
    monkeypatch.setattr(equity_peers, "execute_query", db)
    monkeypatch.setattr(equity_peers, "run_in_transaction", db.transaction)
    monkeypatch.setattr(equity_peers, "init_database", lambda: None)
    monkeypatch.setattr(equity_peers, "create_equity_peers_table", lambda: None)
    monkeypatch.setattr(
        equity_peers.FMPEquityPeersFetcher, "aextract_data", staticmethod(up)
    )
    return db, up


def _peers():
    query = FMPEquityPeersQueryParams(symbol="AAPL")
    return _run(
        equity_peers.FMPCachedEquityPeersFetcher.aextract_data(
            query, {"fmp_api_key": "fake"}
        )
    )


def test_peers_past_refresh_interval_refetches(peers_env):
    _, up = peers_env
    assert [r["symbol"] for r in _peers()] == ["GOOGL"]
    assert up.calls == 1


@pytest.mark.parametrize("mode", ["raise", "empty"])
def test_peers_fmp_failure_serves_stored_copy(peers_env, caplog, mode):
    _, up = peers_env
    if mode == "raise":
        up.fail = True
    else:
        up.rows = []
    with caplog.at_level(logging.WARNING):
        rows = _peers()
    assert [r["symbol"] for r in rows] == ["MSFT"]
    assert len(_stale_warnings(caplog)) == 1


# ---------------------------------------------------------------------------
# etf_holdings: every tier failed -> stored holdings, not an empty list
# ---------------------------------------------------------------------------


@pytest.fixture
def etf_env(mysqlish_seam, monkeypatch):
    db = mysqlish_seam
    db.conn.executescript(
        "CREATE TABLE etf_holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "symbol TEXT, data_json TEXT, is_valid BOOLEAN DEFAULT 1, "
        "cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
    )
    for sym, weight in (("AAPL", 60.0), ("MSFT", 40.0)):
        db.conn.execute(
            "INSERT INTO etf_holdings (symbol, data_json, cached_at) VALUES (?, ?, ?)",
            (
                "SPY",
                json.dumps({"symbol": sym, "weight": weight, "data_source": "fmp"}),
                _ago(days=30),
            ),
        )
    db.conn.commit()
    monkeypatch.setattr(etf_holdings, "execute_query", db)
    monkeypatch.setattr(etf_holdings, "init_database", lambda: None)

    async def nothing(*args, **kwargs):
        return []

    for tier in ("_try_fmp", "_try_issuer", "_try_nport"):
        monkeypatch.setattr(etf_holdings, tier, nothing)
    return db


def test_etf_holdings_all_tiers_failed_serves_stored_copy(etf_env, caplog):
    query = FMPEtfHoldingsQueryParams(symbol="SPY")
    with caplog.at_level(logging.WARNING):
        rows = _run(etf_holdings.FMPCachedEtfHoldingsFetcher.aextract_data(query, None))
    assert sorted(r["symbol"] for r in rows) == ["AAPL", "MSFT"]
    assert len(_stale_warnings(caplog)) == 1


def test_etf_holdings_stale_copy_is_not_a_cache_hit(etf_env, monkeypatch):
    calls = []

    async def fmp(query, symbol, credentials, **kwargs):
        calls.append(symbol)
        return [{"symbol": "NVDA", "weight": 100.0}]

    monkeypatch.setattr(etf_holdings, "_try_fmp", fmp)
    monkeypatch.setattr(etf_holdings, "_store_etf_holdings", lambda *a, **k: None)
    query = FMPEtfHoldingsQueryParams(symbol="SPY")
    rows = _run(etf_holdings.FMPCachedEtfHoldingsFetcher.aextract_data(query, None))
    assert calls == ["SPY"]
    assert [r["symbol"] for r in rows] == ["NVDA"]


# ---------------------------------------------------------------------------
# institutional_ownership: every source failed -> stored rows
# ---------------------------------------------------------------------------


@pytest.fixture
def inst_env(mysqlish_seam, monkeypatch):
    db = mysqlish_seam
    db.conn.executescript(
        "CREATE TABLE institutional_ownership (id INTEGER PRIMARY KEY "
        "AUTOINCREMENT, symbol TEXT, date TEXT, data_json TEXT, "
        "is_valid BOOLEAN DEFAULT 1, cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
    )
    db.conn.execute(
        "INSERT INTO institutional_ownership (symbol, date, data_json, cached_at) "
        "VALUES (?, ?, ?, ?)",
        (
            "AAPL",
            "2025-06-30",
            json.dumps({"symbol": "AAPL", "year": 2025, "quarter": 2, "investors": 9}),
            _ago(days=30),
        ),
    )
    db.conn.commit()
    monkeypatch.setattr(institutional_ownership, "execute_query", db)
    monkeypatch.setattr(institutional_ownership, "init_database", lambda: None)

    async def nothing(*args, **kwargs):
        return []

    for source in ("_try_fmp", "_try_yfinance", "_try_sec_13f"):
        monkeypatch.setattr(institutional_ownership, source, nothing)
    return db


def test_institutional_all_sources_failed_serves_stored_copy(inst_env, caplog):
    query = FMPInstitutionalOwnershipQueryParams(symbol="AAPL", year=2025, quarter=2)
    with caplog.at_level(logging.WARNING):
        rows = _run(
            institutional_ownership.FMPCachedInstitutionalOwnershipFetcher.aextract_data(
                query, {"fmp_api_key": "fake"}
            )
        )
    assert [r["investors"] for r in rows] == [9]
    assert len(_stale_warnings(caplog)) == 1


def test_institutional_stored_copy_respects_year_quarter(inst_env):
    query = FMPInstitutionalOwnershipQueryParams(symbol="AAPL", year=2024, quarter=4)
    rows = _run(
        institutional_ownership.FMPCachedInstitutionalOwnershipFetcher.aextract_data(
            query, {"fmp_api_key": "fake"}
        )
    )
    assert rows == []


# ---------------------------------------------------------------------------
# Review round 1 (#1406)
# ---------------------------------------------------------------------------


def test_peers_store_is_one_transaction(peers_env, monkeypatch):
    """Item 8: a failed insert rolls back the delete; old peers survive."""
    db, _ = peers_env

    def insert_fails(steps):
        broken = [
            (sql.replace("INSERT INTO equity_peers", "INSERT INTO no_such_table"), p)
            for sql, p in steps
        ]
        return db.transaction(broken)

    monkeypatch.setattr(equity_peers, "run_in_transaction", insert_fails)
    with pytest.raises(Exception, match="no_such_table"):
        equity_peers._store_peers("AAPL", [{"symbol": "GOOGL", "mktCap": 2.0}])
    assert [r["symbol"] for r in db.rows("SELECT symbol FROM equity_peers")] == ["MSFT"]


def test_peers_store_replaces_the_parent_set(peers_env):
    db, _ = peers_env
    _peers()
    assert [r["symbol"] for r in db.rows("SELECT symbol FROM equity_peers")] == [
        "GOOGL"
    ]


def test_peers_write_failure_still_returns_fresh_data(peers_env, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("deadlock")

    monkeypatch.setattr(equity_peers, "run_in_transaction", broken)
    with caplog.at_level(logging.WARNING):
        rows = _peers()
    assert [r["symbol"] for r in rows] == ["GOOGL"]
    assert any("Peers cache write failed" in m for m in caplog.messages)


def test_profile_write_failure_still_returns_fresh_data(
    profile_env, monkeypatch, caplog
):
    _, _, rec = profile_env

    def broken(*args, **kwargs):
        raise RuntimeError("deadlock")

    monkeypatch.setattr(equity_profile, "_store_profiles", broken)
    with caplog.at_level(logging.WARNING):
        rows = _profile()
    assert rows[0]["companyName"] == rec["companyName"]
    assert any("Profile cache write failed" in m for m in caplog.messages)


def test_profile_multi_symbol_failure_with_an_uncovered_symbol_raises(
    profile_env, caplog
):
    """Round 2 item 4: AAPL stored, MSFT not; FMP fails -> the error stands."""
    db, up, rec = profile_env
    _seed_profile(db, rec, age_days=30)
    up.fail = True
    query = FMPEquityProfileQueryParams(symbol="AAPL,MSFT")
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        _run(
            equity_profile.FMPCachedEquityProfileFetcher.aextract_data(
                query, {"fmp_api_key": "fake"}
            )
        )
    assert any("no fresh or stored rows for MSFT" in m for m in caplog.messages)


def test_institutional_uncovered_symbol_is_named(inst_env, caplog):
    query = FMPInstitutionalOwnershipQueryParams(
        symbol="AAPL,MSFT", year=2025, quarter=2
    )
    with caplog.at_level(logging.WARNING):
        rows = _run(
            institutional_ownership.FMPCachedInstitutionalOwnershipFetcher.aextract_data(
                query, {"fmp_api_key": "fake"}
            )
        )
    assert [r["investors"] for r in rows] == [9]
    assert any("no fresh or stored rows for MSFT" in m for m in caplog.messages)


# ---------------------------------------------------------------------------
# Review round 4 (#1406)
# ---------------------------------------------------------------------------


def test_etf_holdings_plan_error_serves_stored_copy(etf_env, monkeypatch, caplog):
    """#1416: a 402 still serves the stored rows (one log WARNING) and warns.

    The rejection reaches the caller as a non-fatal ``OpenBBWarning``.
    """
    from openbb_core.app.model.abstract.warning import OpenBBWarning
    from openbb_core.provider.utils.errors import UnauthorizedError

    async def rejected(query, credentials, **kwargs):
        raise UnauthorizedError("Unauthorized FMP request -> 402 -> Payment Required")

    monkeypatch.setattr(etf_holdings, "_try_fmp", _REAL_ETF_TRY_FMP)
    monkeypatch.setattr(
        etf_holdings.FMPEtfHoldingsFetcher, "aextract_data", staticmethod(rejected)
    )
    query = FMPEtfHoldingsQueryParams(symbol="SPY")
    with caplog.at_level(logging.WARNING), pytest.warns(OpenBBWarning) as rec:
        rows = _run(etf_holdings.FMPCachedEtfHoldingsFetcher.aextract_data(query, None))
    assert sorted(r["symbol"] for r in rows) == ["AAPL", "MSFT"]
    log_warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(log_warnings) == 1 and STALE_MSG in log_warnings[0].getMessage()
    msg = str(rec[0].message)
    assert "402" in msg and "SPY" not in msg and "Payment Required" not in msg


def test_etf_holdings_outage_still_serves_stored_copy(etf_env, monkeypatch):
    from openbb_core.provider.utils.errors import UnauthorizedError

    async def outage(query, credentials, **kwargs):
        raise UnauthorizedError("Unauthorized FMP request -> 503 -> Unavailable")

    monkeypatch.setattr(etf_holdings, "_try_fmp", _REAL_ETF_TRY_FMP)
    monkeypatch.setattr(
        etf_holdings.FMPEtfHoldingsFetcher, "aextract_data", staticmethod(outage)
    )
    query = FMPEtfHoldingsQueryParams(symbol="SPY")
    rows = _run(etf_holdings.FMPCachedEtfHoldingsFetcher.aextract_data(query, None))
    assert sorted(r["symbol"] for r in rows) == ["AAPL", "MSFT"]


def test_institutional_plan_error_serves_stored_copy(inst_env, monkeypatch):
    """#1416: a 403 still serves the stored rows and emits a rejection warning."""
    from openbb_core.app.model.abstract.warning import OpenBBWarning
    from openbb_core.provider.utils.errors import UnauthorizedError

    async def rejected(query, credentials, **kwargs):
        raise UnauthorizedError("Unauthorized FMP request -> 403 -> Forbidden")

    monkeypatch.setattr(institutional_ownership, "_try_fmp", _REAL_INST_TRY_FMP)
    monkeypatch.setattr(
        institutional_ownership.FMPInstitutionalOwnershipFetcher,
        "aextract_data",
        staticmethod(rejected),
    )
    query = FMPInstitutionalOwnershipQueryParams(symbol="AAPL", year=2025, quarter=2)
    with pytest.warns(OpenBBWarning) as rec:
        rows = _run(
            institutional_ownership.FMPCachedInstitutionalOwnershipFetcher.aextract_data(
                query, {"fmp_api_key": "fake"}
            )
        )
    assert [r["investors"] for r in rows] == [9]
    msg = str(rec[0].message)
    assert "403" in msg and "AAPL" not in msg and "Forbidden" not in msg


def test_etf_all_tiers_failed_with_nothing_stored_warns_once(etf_env, caplog):
    """Item 4: only the aggregate 'all tiers exhausted' WARNING."""
    etf_env.conn.execute("DELETE FROM etf_holdings")
    etf_env.conn.commit()
    query = FMPEtfHoldingsQueryParams(symbol="SPY")
    with caplog.at_level(logging.WARNING):
        rows = _run(etf_holdings.FMPCachedEtfHoldingsFetcher.aextract_data(query, None))
    assert rows == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "all tiers exhausted" in warnings[0]


def test_profile_freshness_uses_the_database_clock(profile_env):
    """Item 6: fresh on the DB clock is fresh, whatever Python's clock says."""
    db, up, rec = profile_env
    _seed_profile(db, rec, age_days=1)
    db.conn.execute("UPDATE equity_profile SET cached_at = '1999-12-31 00:00:00'")
    db.conn.commit()
    db.clock = "2000-01-01 00:00:00"  # one day old on the DB clock
    assert _profile()[0]["companyName"] == "Stored Inc"
    assert up.calls == 0
