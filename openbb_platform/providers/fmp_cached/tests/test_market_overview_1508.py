"""Trading Intelligence market overview: sector heat default date and breadth (#1508).

Synthetic data only. The heat route replays a recorded cassette (fake key);
breadth reads a synthetic 10-name cache through a patched reader, never MySQL.
"""

# ruff: noqa: D103
# pylint: disable=protected-access,redefined-outer-name

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_fmp_cached import fmp_cached_provider
from openbb_fmp_cached.models import sector_performance
from openbb_fmp_cached.utils import trading_days

SNAPSHOT_MODELS = (
    "SectorPerformanceSnapshot",
    "IndustryPerformanceSnapshot",
    "SectorPeSnapshot",
    "IndustryPeSnapshot",
)


@pytest.fixture
def no_db_holidays(monkeypatch):
    """Use the computed holiday fallback only (no market_holidays table read)."""
    monkeypatch.setattr(
        trading_days,
        "_holidays",
        lambda start, end: {date(2026, 7, 3), date(2026, 11, 26), date(2026, 12, 25)},
    )


# --- latest trading day -------------------------------------------------------


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (date(2026, 7, 17), date(2026, 7, 17)),  # Friday: itself
        (date(2026, 7, 18), date(2026, 7, 17)),  # Saturday -> Friday
        (date(2026, 7, 19), date(2026, 7, 17)),  # Sunday -> Friday
        (date(2026, 7, 5), date(2026, 7, 2)),  # Sunday after the observed July 4th
        (date(2026, 11, 26), date(2026, 11, 25)),  # Thanksgiving -> Wednesday
    ],
)
def test_latest_trading_day_skips_weekends_and_holidays(
    no_db_holidays, today, expected
):
    assert trading_days.latest_trading_day(today) == expected


def test_previous_trading_day_steps_over_the_weekend(no_db_holidays):
    assert trading_days.previous_trading_day(date(2026, 7, 20)) == date(2026, 7, 17)


# --- snapshot date default -----------------------------------------------------


@pytest.mark.parametrize("model", SNAPSHOT_MODELS)
def test_snapshot_query_no_longer_requires_a_date(model):
    query = fmp_cached_provider.fetcher_dict[model].transform_query({})
    assert query.date is None


def _fake_fetch(answers: dict[str, list[dict]], seen: list[str]):
    async def fetch(cls, query, credentials):  # noqa: ARG001
        seen.append(query.date)
        return answers.get(query.date, [])

    return classmethod(fetch)


def test_snapshot_without_date_uses_latest_trading_day(monkeypatch, no_db_holidays):
    seen: list[str] = []
    row = {"date": "2026-07-17", "sector": "Technology", "averageChange": 0.5}
    monkeypatch.setattr(trading_days, "market_today", lambda: date(2026, 7, 18))
    fetcher = fmp_cached_provider.fetcher_dict["SectorPerformanceSnapshot"]
    monkeypatch.setattr(
        fetcher, "_fetch_query", _fake_fetch({"2026-07-17": [row]}, seen)
    )
    query = fetcher.transform_query({})
    rows = asyncio.run(fetcher.aextract_data(query, {}))
    assert rows == [row]
    assert seen == ["2026-07-17"]


def test_snapshot_without_date_walks_back_over_an_empty_session(
    monkeypatch, no_db_holidays
):
    """Before the close FMP has no snapshot for today: use the last one it has."""
    seen: list[str] = []
    row = {"date": "2026-07-16", "sector": "Energy", "averageChange": -1.0}
    monkeypatch.setattr(trading_days, "market_today", lambda: date(2026, 7, 17))
    fetcher = fmp_cached_provider.fetcher_dict["SectorPeSnapshot"]
    monkeypatch.setattr(
        fetcher, "_fetch_query", _fake_fetch({"2026-07-16": [row]}, seen)
    )
    rows = asyncio.run(fetcher.aextract_data(fetcher.transform_query({}), {}))
    assert rows == [row]
    assert seen == ["2026-07-17", "2026-07-16"]


def test_snapshot_walk_back_is_bounded_and_stays_empty(monkeypatch, no_db_holidays):
    seen: list[str] = []
    monkeypatch.setattr(trading_days, "market_today", lambda: date(2026, 7, 17))
    fetcher = fmp_cached_provider.fetcher_dict["SectorPerformanceSnapshot"]
    monkeypatch.setattr(fetcher, "_fetch_query", _fake_fetch({}, seen))
    rows = asyncio.run(fetcher.aextract_data(fetcher.transform_query({}), {}))
    assert rows == []
    assert len(seen) == sector_performance.SNAPSHOT_WALKBACK_SESSIONS


def test_explicit_snapshot_date_never_walks_back(monkeypatch, no_db_holidays):
    seen: list[str] = []
    fetcher = fmp_cached_provider.fetcher_dict["SectorPerformanceSnapshot"]
    monkeypatch.setattr(fetcher, "_fetch_query", _fake_fetch({}, seen))
    query = fetcher.transform_query({"date": "2026-07-17"})
    assert asyncio.run(fetcher.aextract_data(query, {})) == []
    assert seen == ["2026-07-17"]


@pytest.mark.record_http
def test_heat_route_without_date_returns_200(monkeypatch, no_db_holidays):
    """The sector heat route with no date answers 200 from the cassette (#1508)."""
    from openbb_fmp_cached.routers.market_performance_router import router

    monkeypatch.setattr(trading_days, "market_today", lambda: date(2026, 7, 19))
    app = FastAPI()
    app.include_router(router.api_router)
    client = TestClient(app)
    # The REST app sends an (empty) JSON body for provider-model GET routes.
    response = client.request(
        "GET",
        "/sector_performance_snapshot",
        params={"provider": "fmp_cached"},
        json={},
    )
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert results, "an empty heat map from a recorded snapshot = broken path"
    assert {row["date"] for row in results} == {"2026-07-17"}
    assert all(row.get("sector") for row in results)


# --- breadth --------------------------------------------------------------------


def _sessions(end: date, count: int) -> list[date]:
    days: list[date] = []
    day = end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return sorted(days)


AS_OF = date(2026, 7, 17)


def _bars(closes: list[float], *, end: date = AS_OF, volume: float = 1_000.0):
    from openbb_fmp_cached.market_breadth import Bar

    return [
        Bar(day, close, volume)
        for day, close in zip(_sessions(end, len(closes)), closes, strict=True)
    ]


def _flat(n: int, level: float = 100.0) -> list[float]:
    return [level] * n


@pytest.fixture
def ten_name_cache():
    """Synthetic 10-name cache with a hand count for every metric.

    =====  ==========================================  ==========================
    Name   Bars (last close vs previous)               Hand count
    =====  ==========================================  ==========================
    AAA    260 flat at 100, then 110                   adv, >50d, new high
    BBB    260 flat at 100, then 90                    dec, <50d, new low
    CCC    260 flat at 100, then 100                   unchanged, not >50d
    DDD    260 rising 1..260, last 261                 adv, >50d, new high
    EEE    60 bars flat 50, then 55                    adv, >50d, no 52w history
    FFF    30 bars flat 20, then 19                    dec, no 50d, no 52w
    GGG    260 flat at 100, then 105 (volume 3000)     adv, >50d, new high
    HHH    260 flat 100, ends one session early        stale (lagging)
    III    no bars                                     missing
    JJJ    260 flat at 100, then 95                    dec, <50d, new low
    =====  ==========================================  ==========================
    """
    from openbb_fmp_cached.market_breadth import Bar

    bars = {
        "AAA": _bars([*_flat(260), 110.0]),
        "BBB": _bars([*_flat(260), 90.0]),
        "CCC": _bars([*_flat(260), 100.0]),
        "DDD": _bars([float(i) for i in range(1, 262)]),
        "EEE": _bars([*_flat(60, 50.0), 55.0]),
        "FFF": _bars([*_flat(30, 20.0), 19.0]),
        "GGG": _bars([*_flat(260), 105.0], volume=3_000.0),
        "HHH": _bars(_flat(261), end=AS_OF - timedelta(days=1)),
        "JJJ": _bars([*_flat(260), 95.0]),
    }
    # GGG's earlier bars carry the default volume; only its last bar is 3000.
    ggg = bars["GGG"]
    bars["GGG"] = [Bar(b.date, b.close, 1_000.0) for b in ggg[:-1]] + [ggg[-1]]
    universe = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH", "III", "JJJ"]
    return universe, bars


def _by_metric(rows):
    return {row["metric"]: row for row in rows}


def test_breadth_on_a_synthetic_ten_name_cache_equals_the_hand_count(ten_name_cache):
    from openbb_fmp_cached.market_breadth import compute_breadth

    universe, bars = ten_name_cache
    rows = _by_metric(
        compute_breadth(universe, bars, as_of=AS_OF, expected_session=AS_OF)
    )
    # 8 names have a bar on the breadth date and a previous bar.
    assert rows["Advancers"]["value"] == 4  # AAA DDD EEE GGG
    assert rows["Decliners"]["value"] == 3  # BBB FFF JJJ
    assert rows["Unchanged"]["value"] == 1  # CCC
    for name in ("Advancers", "Decliners", "Unchanged"):
        assert rows[name]["of"] == 8
    # 50-day: 7 names have >= 50 bars (FFF has 31); above: AAA DDD EEE GGG.
    assert rows["Above 50-day average"]["value"] == 4
    assert rows["Above 50-day average"]["of"] == 7
    assert rows["Above 50-day average"]["pct"] == pytest.approx(57.14, abs=0.01)
    # 52-week: 6 names have 252+ bars (AAA BBB CCC DDD GGG JJJ).
    assert rows["New 52-week highs"]["value"] == 3  # AAA DDD GGG
    assert rows["New 52-week lows"]["value"] == 2  # BBB JJJ
    assert rows["New 52-week highs"]["of"] == 6
    # Up volume: advancers 1000+1000+1000+3000, decliners 3000 -> 6000/9000.
    assert rows["Up volume share"]["pct"] == pytest.approx(66.67, abs=0.01)
    coverage = rows["Coverage"]
    assert (coverage["value"], coverage["of"]) == (8, 10)
    assert "1 lagging" in coverage["note"] and "1 missing" in coverage["note"]
    assert {row["as_of"] for row in rows.values()} == {"2026-07-17"}
    # 80% coverage is below the bar for a full read: every row says partial.
    assert {row["status"] for row in rows.values()} == {"partial"}


def test_full_coverage_reads_ok(ten_name_cache):
    from openbb_fmp_cached.market_breadth import compute_breadth

    universe, bars = ten_name_cache
    covered = [s for s in universe if s not in ("HHH", "III")]
    rows = compute_breadth(covered, bars, as_of=AS_OF, expected_session=AS_OF)
    assert {row["status"] for row in rows} == {"ok"}


def test_breadth_more_than_a_session_behind_is_stale(ten_name_cache, no_db_holidays):
    from openbb_fmp_cached.market_breadth import compute_breadth

    universe, bars = ten_name_cache
    covered = [s for s in universe if s not in ("HHH", "III")]
    rows = compute_breadth(
        covered, bars, as_of=date(2026, 7, 21), expected_session=date(2026, 7, 21)
    )
    assert {row["status"] for row in rows} == {"stale"}
    assert {row["as_of"] for row in rows} == {"2026-07-17"}
    # Stale values are still the real counts, never zeroed.
    assert _by_metric(rows)["Advancers"]["value"] == 4


def test_one_session_behind_is_not_stale(ten_name_cache, no_db_holidays):
    """Today's bars land after the close: yesterday's breadth is current."""
    from openbb_fmp_cached.market_breadth import compute_breadth

    universe, bars = ten_name_cache
    covered = [s for s in universe if s not in ("HHH", "III")]
    rows = compute_breadth(
        covered, bars, as_of=date(2026, 7, 20), expected_session=date(2026, 7, 20)
    )
    assert {row["status"] for row in rows} == {"ok"}


def test_empty_cache_is_unavailable_not_zero():
    from openbb_fmp_cached.market_breadth import compute_breadth

    rows = compute_breadth(["AAA", "BBB"], {}, as_of=AS_OF, expected_session=AS_OF)
    assert rows
    for row in rows:
        assert row["status"] == "unavailable"
        assert row["value"] is None
        assert row["pct"] is None
        assert row["as_of"] is None


def test_metric_without_eligible_names_is_unavailable(ten_name_cache):
    """Short histories: no name qualifies for 52-week highs, so no count (not 0)."""
    from openbb_fmp_cached.market_breadth import compute_breadth

    universe, bars = ten_name_cache
    rows = _by_metric(
        compute_breadth(["EEE", "FFF"], bars, as_of=AS_OF, expected_session=AS_OF)
    )
    assert rows["New 52-week highs"]["value"] is None
    assert rows["New 52-week highs"]["status"] == "unavailable"
    assert rows["Advancers"]["value"] == 1


def test_bars_after_as_of_are_ignored(ten_name_cache):
    from openbb_fmp_cached.market_breadth import compute_breadth

    universe, bars = ten_name_cache
    earlier = AS_OF - timedelta(days=1)
    rows = _by_metric(
        compute_breadth(universe, bars, as_of=earlier, expected_session=earlier)
    )
    # On 07-16 every flat name (and HHH) was unchanged; DDD still rose.
    assert rows["Advancers"]["value"] == 1
    assert {row["as_of"] for row in rows.values()} == {"2026-07-16"}


def test_name_missing_the_prior_session_is_not_compared(ten_name_cache):
    """A gap in the cache is never read as a one-day move (#1508 review).

    KKK has a bar on the breadth date but none on the prior session; its
    previous cached bar is a week old. Comparing against it would invent a
    +100% "advance", so KKK is left out of the daily counts.
    """
    from openbb_fmp_cached.market_breadth import Bar, compute_breadth

    universe, bars = ten_name_cache
    full = _bars([*_flat(259, 50.0), 50.0, 100.0])
    # Drop the four sessions before the breadth date: the prior bar is stale.
    bars = {**bars, "KKK": [*full[:-5], Bar(full[-1].date, 100.0, 1_000.0)]}
    rows = _by_metric(
        compute_breadth([*universe, "KKK"], bars, as_of=AS_OF, expected_session=AS_OF)
    )
    assert rows["Advancers"]["value"] == 4  # unchanged: KKK is not an advancer
    assert rows["Advancers"]["of"] == 8
    assert rows["Coverage"]["value"] == 8
    assert "1 without the prior session" in rows["Coverage"]["note"]


class _Request:  # minimal stand-in, the route has no request-dependent logic
    pass


def test_breadth_route_reads_the_cache_only(
    monkeypatch, ten_name_cache, no_db_holidays
):
    from openbb_fmp_cached import market_breadth
    from openbb_fmp_cached.routers.market_breadth_router import router

    universe, bars = ten_name_cache
    calls: dict[str, object] = {}

    def read_universe(name):
        calls["universe"] = name
        return universe

    def read_closes(symbols, start, end):
        calls["closes"] = (tuple(symbols), start, end)
        return bars

    monkeypatch.setattr(market_breadth, "read_universe", read_universe)
    monkeypatch.setattr(market_breadth, "read_cached_bars", read_closes)
    monkeypatch.setattr(trading_days, "market_today", lambda: AS_OF)

    def no_live(*_a, **_k):
        raise AssertionError("breadth must never fetch live data")

    from openbb_fmp_cached.models import equity_historical

    monkeypatch.setattr(equity_historical, "_fetch_from_fmp_sync", no_live)
    monkeypatch.setattr(equity_historical, "_fetch_from_fmp_direct", no_live)

    app = FastAPI()
    app.include_router(router.api_router)
    response = TestClient(app).get("/market_breadth", params={"as_of": "2026-07-17"})
    assert response.status_code == 200, response.text
    rows = _by_metric(response.json()["results"])
    assert rows["Advancers"]["value"] == 4
    assert calls["universe"] == "sp500"
    symbols, start, end = calls["closes"]
    assert set(symbols) == set(universe)
    assert end == AS_OF and (end - start).days >= 365


def test_breadth_route_reports_an_unreadable_cache_as_unavailable(monkeypatch):
    from openbb_fmp_cached import market_breadth
    from openbb_fmp_cached.routers.market_breadth_router import router

    def broken(_name):
        raise ConnectionError("db host 10.0.0.1 refused")

    monkeypatch.setattr(market_breadth, "read_universe", broken)
    app = FastAPI()
    app.include_router(router.api_router)
    response = TestClient(app).get("/market_breadth", params={"as_of": "2026-07-17"})
    assert response.status_code == 200
    rows = response.json()["results"]
    assert {row["status"] for row in rows} == {"unavailable"}
    assert all(row["value"] is None for row in rows)
    # The note names the failing source, never the exception text.
    assert "10.0.0.1" not in response.text


def test_breadth_route_rejects_a_bad_as_of():
    from openbb_fmp_cached.routers.market_breadth_router import router

    app = FastAPI()
    app.include_router(router.api_router)
    response = TestClient(app).get("/market_breadth", params={"as_of": "today"})
    assert response.status_code == 422


def test_cached_bar_reader_uses_one_parameterised_query_per_chunk(monkeypatch):
    from openbb_fmp_cached import market_breadth

    seen: list[tuple[str, tuple]] = []

    def fake_execute(sql, params=()):
        seen.append((sql, params))
        if len(seen) > 1:
            return []
        return [
            {"symbol": "AAA", "date": date(2026, 7, 16), "close": 1.0, "volume": 5},
            {"symbol": "AAA", "date": date(2026, 7, 17), "close": None, "volume": 5},
        ]

    monkeypatch.setattr(market_breadth, "execute_query", fake_execute)
    symbols = [f"S{i}" for i in range(market_breadth.READ_CHUNK + 1)]
    out = market_breadth.read_cached_bars(symbols, date(2026, 1, 1), AS_OF)
    assert len(seen) == 2
    sql, params = seen[0]
    assert "S0" not in sql and "is_filled" in sql and "equity_historical" in sql
    assert params[: market_breadth.READ_CHUNK] == tuple(
        symbols[: market_breadth.READ_CHUNK]
    )
    # Null closes are dropped, never read as 0.
    assert [b.close for b in out["AAA"]] == [1.0]
