"""Tests for PM risk analytics on real holdings (#1503, AC-12).

Synthetic fixtures only: prices come from an in-memory stub (or a SQLite
stand-in for fmp_cached's ``equity_historical``), positions and the owner
configuration from an isolated SQLite sandbox. Nothing touches MySQL or FMP.
"""

# ruff: noqa: D102, D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import logging
import math
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import SqlTarget
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import risk
from portfolio_utils.pm.rollup import Inputs, Position, build
from portfolio_utils.pm.widgets import RISK_WIDGETS

from .test_drift import AS_OF, AUTH, SNAPSHOT, TOKEN, add_positions, publish

START = date(2025, 7, 15)  # 251 weekdays end on 2026-06-30, the day before AS_OF


def _days(n: int, start: date = START) -> list[str]:
    """``n`` weekdays from ``start`` (ISO)."""
    out, day = [], start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _prices(returns: np.ndarray, dates: list[str], base: float = 100.0):
    levels = base * np.cumprod(np.concatenate([[1.0], 1.0 + returns]))
    return list(zip(dates, (float(x) for x in levels)))


def _correlated(rho: float, n: int = 250, seed: int = 7):
    """Two return series whose sample correlation is exactly ``rho``."""
    rng = np.random.default_rng(seed)
    a = rng.normal(0, 0.01, n)
    e = rng.normal(0, 0.01, n)
    ac = a - a.mean()
    ec = e - e.mean()
    ec -= ac * (ec @ ac) / (ac @ ac)  # orthogonal to a
    ec *= np.linalg.norm(ac) / np.linalg.norm(ec)
    return a, a.mean() + rho * ac + math.sqrt(1 - rho**2) * ec


class StubPrices:
    """In-memory daily closes (the equity_historical shape, synthetic)."""

    def __init__(self, series: dict[str, list[tuple[str, float]]], fail=False):
        self.series = series
        self.fail = fail
        self.calls: list[tuple[list[str], str, str]] = []

    def closes(self, symbols, start, end):
        if self.fail:
            raise ConnectionError("synthetic outage")
        self.calls.append((list(symbols), start, end))
        return {
            s: [(d, c) for d, c in self.series[s] if start <= d <= end]
            for s in symbols
            if s in self.series
        }


# -- hand-checked primitives -------------------------------------------------------
def test_drawdown_hand_checked() -> None:
    dates = _days(6)
    dd = risk.drawdown(dates, [100.0, 120.0, 90.0, 108.0, 60.0, 130.0])
    assert dd.curve == pytest.approx([0.0, 0.0, -0.25, -0.10, -0.50, 0.0])
    assert dd.max_drawdown == pytest.approx(-0.50)
    assert (dd.peak, dd.trough, dd.recovered) == (dates[1], dates[4], dates[5])


def test_drawdown_not_recovered_and_first_of_equal_troughs() -> None:
    dates = _days(5)
    dd = risk.drawdown(dates, [100.0, 80.0, 90.0, 80.0, 95.0])
    assert dd.max_drawdown == pytest.approx(-0.20)
    assert (dd.peak, dd.trough, dd.recovered) == (dates[0], dates[1], None)
    back = risk.drawdown(dates[:3], [100.0, 50.0, 100.0])  # back to the peak
    assert back.recovered == dates[2]


def test_pearson_hand_checked() -> None:
    # dx = -1.5,-.5,.5,1.5; dy = -3,-1,0,4: 11 / sqrt(5 * 26)
    assert risk.pearson([1, 2, 3, 4], [2, 4, 5, 9]) == pytest.approx(0.964763, 1e-6)
    assert risk.pearson([1, 1, 1], [1, 2, 3]) is None  # zero variance: unknown


# -- holdings fixture ---------------------------------------------------------------
ACCT = "Brokerage (****0001)"
GOAL_LABEL = "Goal 4111-1111-1111-1111"  # a label that must be masked


def _result(positions=None, group_by="goal"):
    positions = positions or [
        Position(ACCT, "AAA", 600.0, 1, SNAPSHOT),
        Position(ACCT, "BBB", 400.0, 1, SNAPSHOT),
        Position(ACCT, "CCC", 500.0, 1, SNAPSHOT),
    ]
    config = {
        "account": [{"label": "Brokerage ****0001", "tax_type": "taxable"}],
        "holding_map": [
            {"symbol": "AAA", "goal": "Growth"},
            {"symbol": "BBB", "goal": "Growth"},
            {"symbol": "CCC", "goal": GOAL_LABEL},
            {"symbol": "NOPX", "goal": "Growth"},
        ],
    }
    inputs = Inputs(as_of=AS_OF, positions=positions, positions_as_of=SNAPSHOT)
    inputs.config = config
    return build(inputs, group_by)


def _stub(rho: float = 0.6, n: int = 250) -> StubPrices:
    a, b = _correlated(rho, n)
    dates = _days(n + 1)
    return StubPrices(
        {"AAA": _prices(a, dates), "BBB": _prices(a, dates), "CCC": _prices(b, dates)}
    )


def test_bucket_correlation_recovers_known_value() -> None:
    doc = risk.analyse(_result(), _stub(0.6), AS_OF)
    # Growth = AAA + BBB (same returns); the masked goal holds CCC only.
    pair = doc["correlations"][0]
    assert {pair["a"], pair["b"]} == {"Growth", "Goal ****1111"}
    assert pair["correlation"] == pytest.approx(0.6, abs=0.01)
    assert doc["status"] == "ok"


@pytest.mark.parametrize("rho", [-0.9, -0.3, 0.25, 0.95])
def test_holding_correlation_recovers_known_values(rho: float) -> None:
    doc = risk.analyse(_result(), _stub(rho), AS_OF, level="holding")
    got = {frozenset((p["a"], p["b"])): p["correlation"] for p in doc["correlations"]}
    assert got[frozenset(("AAA", "CCC"))] == pytest.approx(rho, abs=0.01)
    assert got[frozenset(("AAA", "BBB"))] == pytest.approx(1.0, abs=1e-9)


def test_basket_drawdown_matches_hand_checked_series() -> None:
    dates = _days(70)
    flat = [100.0] * 70
    # Growth = AAA only; AAA falls 50% from its peak on day 10 to day 30.
    path = [100.0 + i for i in range(11)] + [
        110.0 - 55.0 * i / 20 for i in range(1, 21)
    ]
    path += [55.0 + i for i in range(70 - len(path))]
    prices = StubPrices({"AAA": list(zip(dates, path)), "CCC": list(zip(dates, flat))})
    positions = [
        Position(ACCT, "AAA", 600.0, 1, SNAPSHOT),
        Position(ACCT, "CCC", 500.0, 1, SNAPSHOT),
    ]
    doc = risk.analyse(_result(positions), prices, AS_OF)
    growth = doc["drawdowns"]["Growth"]
    assert growth["max_drawdown"] == pytest.approx(-0.50)
    assert (growth["peak"], growth["trough"]) == (dates[10], dates[30])
    total = doc["drawdowns"][risk.TOTAL]
    # Constant weights 600/1100 and 500/1100, rebalanced daily: shallower.
    assert -0.50 < total["max_drawdown"] < -0.20
    assert doc["drawdowns"]["Goal ****1111"]["max_drawdown"] == 0.0  # really flat


# -- unknown, partial, unavailable ---------------------------------------------------
def test_missing_prices_make_the_bucket_partial_with_a_reason() -> None:
    positions = [
        Position(ACCT, "AAA", 600.0, 1, SNAPSHOT),
        Position(ACCT, "NOPX", 400.0, 1, SNAPSHOT),
        Position(ACCT, "CCC", 500.0, 1, SNAPSHOT),
    ]
    doc = risk.analyse(_result(positions), _stub(), AS_OF)
    growth = doc["drawdowns"]["Growth"]
    assert growth["status"] == "partial"
    assert "1 holding without prices" in growth["reason"]
    assert growth["covered_weight"] == pytest.approx(0.6)
    assert doc["status"] == "partial"


def test_short_history_is_unknown_never_zero() -> None:
    doc = risk.analyse(_result(), _stub(n=20), AS_OF)
    assert doc["status"] == "unknown"
    for series in doc["drawdowns"].values():
        assert series["max_drawdown"] is None
        assert series["status"] == "unknown"
        assert "too short a history" in series["reason"]
    assert all(p["correlation"] is None for p in doc["correlations"])


def test_one_short_history_holding_does_not_truncate_the_bucket() -> None:
    prices = _stub()
    prices.series["BBB"] = prices.series["BBB"][-21:]  # 20 daily returns
    doc = risk.analyse(_result(), prices, AS_OF)
    growth = doc["drawdowns"]["Growth"]
    assert growth["status"] == "partial" and growth["observations"] == 250
    assert "1 holding with too short a history" in growth["reason"]


def test_unknown_value_is_excluded_and_counted() -> None:
    positions = [
        Position(ACCT, "AAA", 600.0, 1, SNAPSHOT),
        Position(ACCT, "BBB", None, 1, SNAPSHOT, status="unknown"),
        Position(ACCT, "CCC", 500.0, 1, SNAPSHOT),
    ]
    doc = risk.analyse(_result(positions), _stub(), AS_OF)
    growth = doc["drawdowns"]["Growth"]
    assert growth["status"] == "partial" and "1 holding with unknown value" in (
        growth["reason"]
    )


def test_cash_is_flat_not_missing() -> None:
    positions = [
        Position(ACCT, "AAA", 600.0, 1, SNAPSHOT),
        Position(ACCT, "CASH", 600.0, 1, SNAPSHOT, source="bank"),
    ]
    doc = risk.analyse(_result(positions, group_by="account"), _stub(), AS_OF)
    total = doc["drawdowns"][risk.TOTAL]
    assert total["status"] == "ok" and total["covered_weight"] == 1.0
    alone = risk.analyse(_result(positions[:1], group_by="account"), _stub(), AS_OF)
    assert total["max_drawdown"] == pytest.approx(
        alone["drawdowns"][risk.TOTAL]["max_drawdown"] / 2, abs=0.02
    )


def test_no_price_reader_is_unavailable() -> None:
    doc = risk.analyse(_result(), None, AS_OF)
    assert doc["status"] == "unavailable"
    assert "not configured" in doc["reason"]
    outage = risk.analyse(_result(), StubPrices({}, fail=True), AS_OF)
    assert outage["status"] == "unavailable" and "ConnectionError" in outage["reason"]


def test_returns_use_the_close_dates_every_symbol_shares() -> None:
    """B has no d3 close: both series get one d2->d4 return, A's d3 move kept."""
    d = _days(5)
    closes = {
        "A": list(zip(d, [100.0, 110.0, 99.0, 121.0, 133.1])),
        "B": [(d[0], 50.0), (d[1], 50.0), (d[3], 55.0), (d[4], 55.0)],
    }
    rets, prev = risk.aligned_returns(closes, ["A", "B"], min_returns=1)
    assert set(rets["A"]) == set(rets["B"]) == {d[1], d[3], d[4]}
    assert rets["A"][d[3]] == pytest.approx(121.0 / 110.0 - 1.0)
    assert rets["B"][d[3]] == pytest.approx(0.10)
    assert prev["A"][d[3]] == prev["B"][d[3]] == d[1]


def test_a_missing_day_does_not_drop_the_other_symbols_move() -> None:
    prices = _stub()  # AAA and BBB have identical returns
    gap = prices.series["BBB"][100][0]
    prices.series["BBB"] = [r for r in prices.series["BBB"] if r[0] != gap]
    doc = risk.analyse(_result(), prices, AS_OF, level="holding")
    got = {frozenset((p["a"], p["b"])): p["correlation"] for p in doc["correlations"]}
    assert got[frozenset(("AAA", "BBB"))] == pytest.approx(1.0, abs=1e-9)
    assert doc["drawdowns"][risk.TOTAL]["observations"] == 249


def test_old_prices_are_stale_and_the_title_shows_the_last_date() -> None:
    assert "stale" in risk.STATUS_ORDER
    prices = _stub()
    for sym in prices.series:
        prices.series[sym] = prices.series[sym][:-10]  # two weeks old
    last = prices.series["AAA"][-1][0]
    doc = risk.analyse(_result(), prices, AS_OF)
    assert doc["status"] == "stale" and last in doc["reason"]
    assert doc["prices_end"] == last
    for view in ("risk_drawdown", "risk_correlation"):
        title = risk.render_result(_result(), view, {}, prices)["layout"]["title"]
        assert f"to {last} ·" in title["text"] and f"to {AS_OF}" not in title["text"]
        assert "stale" in title["text"]
    # 2026-06-30 is the last close: 5 calendar days later is still fresh.
    assert risk.analyse(_result(), _stub(), "2026-07-05")["status"] == "ok"
    assert risk.analyse(_result(), _stub(), "2026-07-06")["status"] == "stale"


def test_window_ends_at_as_of() -> None:
    prices = _stub()
    risk.analyse(_result(), prices, AS_OF)
    _, start, end = prices.calls[0]
    assert end == AS_OF and start == "2025-07-01"


# -- figures -------------------------------------------------------------------------
def test_correlation_heatmap_masks_labels_and_keeps_unknown_null() -> None:
    fig = risk.render_result(_result(), "risk_correlation", {}, _stub())
    trace = fig["data"][0]
    assert trace["type"] == "heatmap"
    assert "Goal ****1111" in trace["x"] and GOAL_LABEL not in str(fig)
    assert trace["z"][0][0] == 1.0
    short = risk.render_result(_result(), "risk_correlation", {}, _stub(n=10))
    assert all(v is None for row in short["data"][0]["z"] for v in row)
    assert "unknown" in short["layout"]["title"]["text"]


def test_drawdown_chart_has_total_and_buckets() -> None:
    fig = risk.render_result(_result(), "risk_drawdown", {}, _stub())
    names = [t["name"] for t in fig["data"]]
    assert names[0].startswith(risk.TOTAL)
    assert any(n.startswith("Growth") for n in names)
    assert all(y <= 0 for t in fig["data"] for y in t["y"])
    empty = risk.render_result(_result(), "risk_drawdown", {}, None)
    assert empty["data"] == [] and "unavailable" in empty["layout"]["title"]["text"]


def test_summary_view_bad_level_is_rejected() -> None:
    with pytest.raises(ValueError):
        risk.render_result(_result(), "risk_correlation", {"level": "x"}, _stub())


def test_logs_carry_counts_only(caplog) -> None:
    caplog.set_level(logging.INFO, logger="portfolio_utils.pm")
    risk.render_result(_result(), "risk_summary", {}, _stub())
    text = " ".join(r.getMessage() for r in caplog.records)
    assert text
    for secret in ("AAA", "CCC", "Growth", "Goal", "600", "1111"):
        assert secret not in text


# -- fmp_cached reader -------------------------------------------------------------------
def test_sql_price_reader_uses_splits_only_and_skips_fills(tmp_path: Path) -> None:
    path = tmp_path / "fmp.sqlite"
    rows = [
        ("AAA", "2026-01-02", 10.0, "1d", "splits_only", 0, 1),
        ("AAA", "2026-01-02", 9.0, "1d", "dividends", 0, 1),
        ("AAA", "2026-01-03", 11.0, "1d", "splits_only", 1, 1),  # holiday fill
        ("AAA", "2026-01-05", 12.0, "1d", "splits_only", 0, 0),  # invalid
        ("AAA", "2026-01-06", 13.0, "1h", "splits_only", 0, 1),  # intraday
        ("AAA", "2026-01-07", 14.0, "1d", "splits_only", 0, 1),
        ("AAA", "2025-01-07", 1.0, "1d", "splits_only", 0, 1),  # out of window
        ("BBB", "2026-01-02", 20.0, "1d", "dividends", 0, 1),  # no splits_only
    ]
    reader = _sql_reader(path, rows)
    got = reader.closes(["AAA", "BBB", "ZZZ"], "2026-01-01", "2026-01-31")
    assert got == {"AAA": [("2026-01-02", 10.0), ("2026-01-07", 14.0)]}
    assert reader.unadjusted == {"BBB"}


def _sql_reader(path: Path, rows: list[tuple]) -> risk.SqlPriceData:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE equity_historical (symbol TEXT, date TEXT, close REAL, "
        "interval_type TEXT, adjustment_type TEXT, is_filled INTEGER, "
        "is_valid INTEGER)"
    )
    conn.executemany("INSERT INTO equity_historical VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return risk.SqlPriceData(SqlTarget("fmp", lambda: sqlite3.connect(path), "sqlite"))


def test_unadjusted_only_symbol_is_missing_not_a_split_crash(tmp_path: Path) -> None:
    stub = _stub()
    rows = [
        (sym, d, c, "1d", "splits_only", 0, 1)
        for sym in ("AAA", "CCC")
        for d, c in stub.series[sym]
    ]
    # BBB only has unadjusted closes, with a 2:1 split halfway through.
    rows += [
        ("BBB", d, c / (2.0 if i >= 125 else 1.0), "1d", "unadjusted", 0, 1)
        for i, (d, c) in enumerate(stub.series["BBB"])
    ]
    reader = _sql_reader(tmp_path / "fmp.sqlite", rows)
    doc = risk.analyse(_result(), reader, AS_OF)
    growth = doc["drawdowns"]["Growth"]
    assert growth["status"] == "partial"
    assert "1 holding with only unadjusted prices" in growth["reason"]
    assert growth["covered_weight"] == pytest.approx(0.6)
    assert doc["method"].endswith("price return (split-adjusted, excl. dividends)")
    fig = risk.render_result(_result(), "risk_drawdown", {}, reader)
    assert "price return (split-adjusted, excl. dividends)" in (
        fig["layout"]["title"]["text"]
    )


# -- HTTP and manifest ----------------------------------------------------------------
@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    from portfolio_utils.import_wizard.publish import sandbox_target

    target = sandbox_target(str(tmp_path / "sandbox.sqlite"))
    publish(target)
    add_positions(target)
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    n = 250
    a, b = _correlated(0.5, n)
    dates = _days(n + 1)
    stub = StubPrices({"VTI": _prices(a, dates), "BND": _prices(b, dates), "FUNDX": []})
    monkeypatch.setattr(risk, "price_data_from_env", lambda: stub)
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    return TestClient(create_app(Wizard(store, target)))


@pytest.mark.parametrize("view_name", risk.VIEWS)
def test_routes_are_token_gated(client: TestClient, monkeypatch, view_name) -> None:
    url = f"/pm/{view_name}"
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(url, headers=AUTH, params={"as_of": AS_OF}).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


def test_http_summary_on_real_holdings(client: TestClient) -> None:
    doc = client.get(
        "/pm/risk_summary", headers=AUTH, params={"as_of": AS_OF, "group_by": "goal"}
    ).json()
    pair = doc["correlations"][0]
    assert {pair["a"], pair["b"]} == {"Growth", "Income"}
    # Growth = VTI (600) + FUNDX (60, no prices): partial, never dropped silently.
    assert doc["drawdowns"]["Growth"]["status"] == "partial"
    assert doc["group_by"] == "goal" and doc["status"] == "partial"
    bad = client.get("/pm/risk_summary", headers=AUTH, params={"group_by": "z"})
    assert bad.status_code == 422


def test_manifest_serves_the_risk_widgets() -> None:
    served = widgets_manifest()
    assert set(RISK_WIDGETS) == {
        "pm_rk_corr",
        "pm_rk_dd",
        "pm_rk_factor",
        "pm_rk_stress",
    }
    for wid, spec in RISK_WIDGETS.items():
        assert served[wid]["endpoint"] == spec["endpoint"]
        assert "MOCK" not in served[wid]["name"]
        names = {p["paramName"] for p in served[wid]["params"]}
        assert {"household_id", "account_scope", "as_of", "group_by"} <= names
