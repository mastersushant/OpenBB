"""Offline tests for the P6.1 backtest bridge (synthetic 5-minute bars only)."""

from __future__ import annotations

import importlib.util
import random
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

HAVE_BT = importlib.util.find_spec("openbb_backtest") is not None
requires_bt = pytest.mark.skipif(not HAVE_BT, reason="[validation] extra not installed")

from openbb_fmp_trading.validation import backtest_bridge as bb  # noqa: E402
from openbb_fmp_trading.validation.backtest_bridge import (  # noqa: E402
    BacktestBridge,
    FmpTradingDependencyError,
    FmpTradingValidationError,
)

BARS_PER_SESSION = 40


def make_bars(n_sessions: int = 12, seed: int = 7, drift: float = 0.0):
    """Deterministic synthetic 5-minute bars (Decimal prices), weekdays only."""
    rng = random.Random(seed)
    price = Decimal("100")
    bars = []
    day = date(2026, 3, 2)
    made = 0
    while made < n_sessions:
        if day.weekday() < 5:
            start = datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc)
            for i in range(BARS_PER_SESSION):
                step = Decimal(str(round(rng.gauss(drift, 0.15), 4)))
                new = max(Decimal("1"), price + step)
                bars.append(
                    {
                        "symbol": "SYN",
                        "interval": "5min",
                        "ts": start + timedelta(minutes=5 * i),
                        "open": price,
                        "high": max(price, new) + Decimal("0.05"),
                        "low": min(price, new) - Decimal("0.05"),
                        "close": new,
                        "volume": 1000 + rng.randint(0, 500),
                        "is_extended": False,
                    }
                )
                price = new
            made += 1
        day += timedelta(days=1)
    return bars


def momentum_score(preset, symbol, rows, as_of):  # noqa: ARG001
    """Cheap deterministic stand-in for the techtrade scorer."""
    if len(rows) < 3:
        return 0.0
    move = rows[-1]["close"] - rows[-3]["close"]
    return max(-1.0, min(1.0, move * 2.0))


def bridge(bars=None, score_fn=momentum_score):
    data = bars if bars is not None else make_bars()
    return BacktestBridge(fetch_bars=lambda s, a, b: data, score_fn=score_fn)


def run(b, **kw):
    args = {
        "preset": "trend_follow",
        "symbols": ["SYN"],
        "start_date": date(2026, 3, 1),
        "end_date": date(2026, 6, 30),
    }
    args.update(kw)
    return b.validate(**args)


@requires_bt
@pytest.mark.parametrize("method", ["wfo", "cpcv"])
def test_report_shape(method):
    rep = run(bridge(), method=method)
    assert rep.verdict in {"robust", "fragile", "overfit"}
    assert 0.0 <= rep.pbo <= 1.0
    assert 0.0 <= rep.deflated_sharpe <= 1.0
    assert rep.n_trials == len(bb.THRESHOLD_GRID)
    assert rep.n_splits >= 1
    assert rep.method == method
    assert rep.to_dict()["verdict"] == rep.verdict


@requires_bt
def test_deterministic_hash_and_report():
    a, b = run(bridge()), run(bridge())
    assert a == b
    assert a.config_hash != run(bridge(), method="cpcv").config_hash


@requires_bt
def test_reuses_backtest_primitives(monkeypatch):
    """PBO / DSR / verdict come from openbb_backtest.validation, not local maths."""
    import openbb_backtest.validation as bt

    monkeypatch.setattr(bt, "pbo", lambda *a, **k: 0.123)
    monkeypatch.setattr(bt, "deflated_sharpe", lambda *a, **k: 0.456)
    monkeypatch.setattr(bt, "verdict", lambda **k: "fragile")
    rep = run(bridge())
    assert (rep.pbo, rep.deflated_sharpe, rep.verdict) == (0.123, 0.456, "fragile")


def test_missing_extra_raises_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "openbb_backtest", None)
    monkeypatch.setitem(sys.modules, "openbb_backtest.validation", None)
    with pytest.raises(FmpTradingDependencyError) as exc:
        run(bridge())
    assert "pip install 'openbb-fmp-trading[validation]'" in str(exc.value)


def test_router_without_extra_does_not_return_success(monkeypatch):
    from openbb_fmp_trading.validation import validate_router

    monkeypatch.setitem(sys.modules, "openbb_backtest", None)
    monkeypatch.setitem(sys.modules, "openbb_backtest.validation", None)
    with pytest.raises(FmpTradingDependencyError):
        validate_router.validate(
            preset="trend_follow",
            symbols="SYN",
            start_date=date(2026, 3, 1),
            end_date=date(2026, 6, 30),
        )


@requires_bt
def test_router_returns_bare_obbject(monkeypatch):
    import inspect

    from openbb_core.app.model.obbject import OBBject
    from openbb_fmp_trading.validation import validate_router

    assert inspect.signature(validate_router.validate).return_annotation in (
        OBBject,
        "OBBject",
    )
    monkeypatch.setattr(
        validate_router.BacktestBridge,
        "__init__",
        lambda self, provider="fmp_cached": setattr(self, "provider", provider)
        or setattr(self, "_fetch_bars", lambda s, a, b: make_bars())
        or setattr(self, "_score", momentum_score),
    )
    out = validate_router.validate(
        preset="trend_follow",
        symbols="SYN",
        start_date=date(2026, 3, 1),
        end_date=date(2026, 6, 30),
    )
    assert isinstance(out, OBBject)
    assert out.results["verdict"] in {"robust", "fragile", "overfit"}


def test_provider_must_be_fmp_cached():
    with pytest.raises(ValueError):
        BacktestBridge(provider="fmp")  # provider-purity-exempt


@requires_bt
def test_no_trades_is_an_error_not_a_zero_report():
    with pytest.raises(FmpTradingValidationError, match="no out-of-sample variance"):
        run(bridge(score_fn=lambda *a: 0.0))


@requires_bt
def test_unknown_preset_and_threshold_and_symbols():
    with pytest.raises(FmpTradingValidationError, match="unknown preset"):
        run(bridge(), preset="intraday_momentum")
    with pytest.raises(FmpTradingValidationError, match="entry_threshold"):
        run(bridge(), entry_threshold=Decimal("0.77"))
    with pytest.raises(FmpTradingValidationError, match="symbol"):
        run(bridge(), symbols=[])


@requires_bt
def test_too_few_sessions():
    with pytest.raises(FmpTradingValidationError, match="sessions"):
        run(bridge(make_bars(n_sessions=3)))


@requires_bt
def test_extended_hours_bars_are_ignored():
    bars = make_bars(n_sessions=3)
    for b_ in bars:
        b_["is_extended"] = True
    with pytest.raises(FmpTradingValidationError, match="intraday bars"):
        run(bridge(bars))


@requires_bt
def test_flat_by_close_no_overnight_return_and_short_sign():
    bars = bb._normalise_bars(make_bars(n_sessions=2))
    scores = [1.0] * len(bars)
    long_r = bb._bar_returns(bars, scores, Decimal("0.4"))
    short_r = bb._bar_returns(bars, [-1.0] * len(bars), Decimal("0.4"))
    # one return per intra-session bar pair; none spans the session boundary
    assert len(long_r) == 2 * (BARS_PER_SESSION - 1)
    boundary_ts = bars[BARS_PER_SESSION].ts
    assert boundary_ts not in {ts for ts, _ in long_r}
    assert [r for _, r in short_r] == [-r for _, r in long_r]
    assert all(isinstance(r, Decimal) for _, r in long_r)


@requires_bt
def test_real_techtrade_scorer_end_to_end():
    pytest.importorskip("openbb_techtrade")
    rep = run(bridge(make_bars(n_sessions=9, seed=3), score_fn=None), method="wfo")
    assert rep.verdict in {"robust", "fragile", "overfit"}


@requires_bt
def test_equivalent_threshold_spellings_hash_identically():
    t = bb.THRESHOLD_GRID[1]
    a = run(bridge(), entry_threshold=Decimal(str(t)))
    b = run(bridge(), entry_threshold=Decimal(str(t)) * Decimal("1.00"))
    c = run(bridge(), entry_threshold=Decimal(f"{t:.4f}"))
    assert str(Decimal(f"{t:.4f}")) != str(t) or str(b.entry_threshold if False else t)
    assert a.config_hash == b.config_hash == c.config_hash


@requires_bt
def test_tuned_file_does_not_change_inputs_or_hash(tmp_path, monkeypatch):
    pytest.importorskip("openbb_techtrade")
    import json
    from dataclasses import asdict, replace

    from openbb_techtrade.engine.indicators import DEFAULT_CONFIG
    from openbb_techtrade.tuning import tuned_defaults as td

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    tuned = tmp_path / ".openbb_platform" / "techtrade_tuned.json"
    monkeypatch.setattr(td, "TUNED_PATH", tuned)

    bars = make_bars(n_sessions=9, seed=3)
    base = run(bridge(bars, score_fn=None), method="wfo")

    seg = td.segment_for_symbol("SYN") or td.segment_for_symbol("AAPL")
    assert seg, "need a segment for the fallback resolver"
    monkeypatch.setattr(td, "segment_for_symbol", lambda _s: seg)
    odd = replace(DEFAULT_CONFIG, rsi_length=DEFAULT_CONFIG.rsi_length + 5)
    tuned.parent.mkdir(parents=True, exist_ok=True)
    tuned.write_text(
        json.dumps(
            {
                "schema_version": td.SCHEMA_VERSION,
                "segments": {
                    seg: {"config": asdict(odd), "meta": {"verdict": "robust"}}
                },
            }
        ),
        encoding="utf-8",
    )
    assert td.lookup_tuned_for_symbol("SYN") == odd  # the trap is armed
    with_file = run(bridge(bars, score_fn=None), method="wfo")
    assert with_file == base
    assert with_file.config_hash == base.config_hash


class _FakeRow:
    """Attribute record shaped like FMPCachedEquityIntradayHistoricalData."""

    def __init__(self, when, close, **extra):
        self.symbol = "SYN"
        self.interval = "5min"
        self.date = when
        self.open = close - 0.5
        self.high = close + 1.0
        self.low = close - 1.0
        self.close = close
        self.volume = 1200
        for key, value in extra.items():
            setattr(self, key, value)


def _patch_obb(monkeypatch, rows):
    """Patch ``obb.fmp_cached.equity_intraday_historical``; return the call log."""
    from types import SimpleNamespace

    import openbb

    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(results=rows)

    fake_obb = SimpleNamespace(
        fmp_cached=SimpleNamespace(equity_intraday_historical=fake)
    )
    monkeypatch.setattr(openbb, "obb", fake_obb, raising=False)
    return calls


def test_default_fetcher_calls_fmp_cached_and_maps_fields(monkeypatch):
    rows = [
        _FakeRow(datetime(2026, 3, 2, 9, 30), 100.5),
        {  # dict row carrying an extended-hours flag
            "date": datetime(2026, 3, 2, 8, 0),
            "open": 1,
            "high": 2,
            "low": 0.5,
            "close": 1.5,
            "volume": 7,
            "is_extended": True,
        },
    ]
    calls = _patch_obb(monkeypatch, rows)
    out = bb.fetch_bars_fmp_cached("SYN", date(2026, 3, 2), date(2026, 3, 3))
    assert calls == [
        {
            "symbol": "SYN",
            "interval": "5min",
            "start_date": date(2026, 3, 2),
            "end_date": date(2026, 3, 3),
            "extended_hours": False,
            "provider": "fmp_cached",
        }
    ]
    assert out[0] == {
        "ts": datetime(2026, 3, 2, 9, 30),
        "open": 100.0,
        "high": 101.5,
        "low": 99.5,
        "close": 100.5,
        "volume": 1200,
        "is_extended": False,
    }
    assert out[1]["is_extended"] is True
    # the bridge drops the extended row and parses the mapped record
    bars = bb._normalise_bars(out)
    assert [b.close for b in bars] == [Decimal("100.5")]


def test_default_fetcher_session_date_across_utc_midnight(monkeypatch):
    """A UTC-aware bar after 00:00Z belongs to the PREVIOUS exchange session."""
    rows = [
        # 19:55 EST Jan 2 == 00:55 UTC Jan 3
        _FakeRow(datetime(2025, 1, 3, 0, 55, tzinfo=timezone.utc), 50.0),
        # naive exchange-local bars are untouched
        _FakeRow(datetime(2025, 1, 3, 15, 55), 51.0),
        # 20:30 UTC in June == 16:30 EDT, still June 2 in New York
        _FakeRow("2025-06-02T20:30:00+00:00", 52.0),
    ]
    _patch_obb(monkeypatch, rows)
    out = bb.fetch_bars_fmp_cached("SYN", date(2025, 1, 2), date(2025, 6, 3))
    bars = bb._normalise_bars(out)
    assert [b.ts for b in bars] == [
        datetime(2025, 1, 2, 19, 55),
        datetime(2025, 1, 3, 15, 55),
        datetime(2025, 6, 2, 16, 30),
    ]


@requires_bt
def test_validate_with_default_fetcher_end_to_end(monkeypatch):
    rows = [
        _FakeRow(
            b["ts"].astimezone(bb._EXCHANGE_TZ).replace(tzinfo=None), float(b["close"])
        )
        for b in make_bars()
    ]
    _patch_obb(monkeypatch, rows)
    rep = run(BacktestBridge(score_fn=momentum_score))
    assert rep.n_trials == len(bb.THRESHOLD_GRID)


def test_router_command_defaults_are_json_serializable():
    """``openbb.build()`` writes command defaults to reference.json (#134)."""
    import inspect
    import json

    from openbb_fmp_trading.fmp_trading_router import router as ext_router

    seen = 0
    for api_route in ext_router.api_router.routes:
        sig = inspect.signature(api_route.endpoint)
        for name, param in sig.parameters.items():
            if param.default is inspect.Parameter.empty:
                continue
            try:
                json.dumps(param.default)
            except TypeError as exc:  # pragma: no cover - failure path
                raise AssertionError(
                    f"{api_route.path}:{name} default {param.default!r} "
                    "is not JSON serializable"
                ) from exc
            seen += 1
    assert seen > 0
