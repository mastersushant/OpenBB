"""Regime history route for Trading Intelligence (#1508).

Synthetic SPY/VIX frames only; ``obb`` is patched, nothing is fetched.
"""

# pylint: disable=redefined-outer-name

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openbb_regime.detector import MarketRegime
from openbb_regime.history import regime_history
from openbb_regime.regime_router import history, router


def _frame(values, end="2026-07-17") -> pd.DataFrame:
    dates = pd.bdate_range(end=end, periods=len(values))
    return pd.DataFrame({"close": np.asarray(values, dtype=float)}, index=dates)


def _bull_then_crisis(n: int = 300, crisis_days: int = 6):
    """SPY trending up 100 -> 130; VIX 15, then 35 for the last ``crisis_days``."""
    spy = _frame(np.linspace(100, 130, n))
    vix = _frame([15.0] * (n - crisis_days) + [35.0] * crisis_days)
    return spy, vix


def _obb(spy: pd.DataFrame, vix: pd.DataFrame) -> MagicMock:
    mock = MagicMock()
    mock.equity.price.historical.return_value.to_df.return_value = spy
    mock.index.price.historical.return_value.to_df.return_value = vix
    return mock


def test_history_rows_carry_the_label_and_its_inputs():
    spy, vix = _bull_then_crisis()
    rows = regime_history(spy, vix, sessions=10, as_of=date(2026, 7, 17))
    assert len(rows) == 10
    newest = rows[0]
    assert newest["date"] == "2026-07-17"
    assert [r["date"] for r in rows] == sorted((r["date"] for r in rows), reverse=True)
    sma = float(spy["close"].iloc[-200:].mean())
    assert newest["spy_close"] == pytest.approx(130.0)
    assert newest["spy_sma200"] == pytest.approx(sma, rel=1e-6)
    assert newest["spy_vs_sma200_pct"] == pytest.approx(
        100 * (130.0 - sma) / sma, abs=0.01
    )
    assert newest["vix_close"] == pytest.approx(35.0)
    assert newest["daily_signal"] == MarketRegime.CRISIS.value
    assert newest["status"] == "ok"


def test_history_applies_hysteresis_per_day():
    """VIX jumps for 6 sessions: the label flips only once it held 3 days."""
    spy, vix = _bull_then_crisis()
    rows = regime_history(spy, vix, sessions=8, as_of=date(2026, 7, 17))
    by_age = [r["regime"] for r in rows]  # newest first
    signals = [r["daily_signal"] for r in rows]
    assert signals[:6] == [MarketRegime.CRISIS.value] * 6
    assert signals[6:] == [MarketRegime.TRENDING_BULL.value] * 2
    # Day 1 and 2 of the spike still read bull; from day 3 on, crisis.
    assert by_age[:4] == [MarketRegime.CRISIS.value] * 4
    assert by_age[4:] == [MarketRegime.TRENDING_BULL.value] * 4


def test_history_without_enough_bars_is_unknown_not_a_regime():
    spy = _frame(np.linspace(100, 110, 150))
    vix = _frame([15.0] * 150)
    rows = regime_history(spy, vix, sessions=3, as_of=date(2026, 7, 17))
    assert rows and all(r["regime"] == MarketRegime.UNKNOWN.value for r in rows)
    assert all(r["status"] == "unknown" for r in rows)
    assert all(r["spy_sma200"] is None for r in rows)


def test_history_whose_newest_bar_is_old_is_stale():
    spy, vix = _bull_then_crisis()
    rows = regime_history(spy, vix, sessions=2, as_of=date(2026, 7, 24))
    assert {r["status"] for r in rows} == {"stale"}
    assert rows[0]["date"] == "2026-07-17"


def test_history_over_a_weekend_is_current():
    spy, vix = _bull_then_crisis()
    rows = regime_history(spy, vix, sessions=2, as_of=date(2026, 7, 20))
    assert {r["status"] for r in rows} == {"ok"}


def test_missing_vix_day_leaves_the_input_unknown():
    spy, vix = _bull_then_crisis()
    vix = vix.drop(vix.index[-1])
    rows = regime_history(spy, vix, sessions=1, as_of=date(2026, 7, 17))
    assert rows[0]["vix_close"] is None
    assert rows[0]["daily_signal"] == MarketRegime.UNKNOWN.value


def test_history_route_fetches_through_fmp_cached_and_clamps_sessions():
    spy, vix = _bull_then_crisis()
    mock = _obb(spy, vix)
    with patch("openbb.obb", mock):
        result = history(as_of=date(2026, 7, 17), sessions=10_000)
    rows = result.results
    assert len(rows) <= 520 and rows[0]["date"] == "2026-07-17"
    kwargs = mock.equity.price.historical.call_args.kwargs
    assert kwargs["provider"] == "fmp_cached"
    assert kwargs["end_date"] == "2026-07-17"
    assert mock.index.price.historical.call_args.kwargs["symbol"] == "^VIX"


def test_history_route_reports_a_failed_fetch_as_unavailable():
    mock = MagicMock()
    mock.equity.price.historical.side_effect = RuntimeError("apikey=SECRET 500")
    with patch("openbb.obb", mock):
        result = history(as_of=date(2026, 7, 17))
    (row,) = result.results
    assert row["regime"] == MarketRegime.UNKNOWN.value
    assert row["status"] == "unavailable"
    assert row["spy_close"] is None
    assert "SECRET" not in str(row)


def test_history_route_is_served_with_an_as_of_param():
    app = FastAPI()
    app.include_router(router.api_router)
    spec = TestClient(app).get("/openapi.json").json()
    params = {p["name"] for p in spec["paths"]["/history"]["get"]["parameters"]}
    assert {"as_of", "sessions"} <= params
    bad = TestClient(app).get("/history", params={"as_of": "today"})
    assert bad.status_code == 422


def test_history_route_stays_out_of_mcp_but_keeps_its_widget():
    """The widget route is served to Workspace, never as an MCP tool (#1508)."""
    route = next(r for r in router.api_router.routes if r.path == "/history")
    extra = route.openapi_extra or {}
    assert extra["mcp_config"] == {"expose": False}
    assert extra["widget_config"]["name"] == "Market Regime History"
