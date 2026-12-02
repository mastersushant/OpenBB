"""NFR throughput benchmarks for the backtest engines (design 12 section 2).

Marked ``benchmark`` and excluded from the default run (see ``conftest.py``);
select them with ``pytest -m benchmark`` or ``BACKTEST_RUN_BENCHMARKS=1``.
All data is synthetic and generated in memory (seeded), so the tests are
offline and deterministic; only the wall-clock varies.

The design targets are the *reference-hardware* bars (>= 10k vectorized combos
per minute; a 10y x 500-symbol event-driven run in about 60 s). Wall-clock
asserts flake on laptops and shared runners, so the asserted floors are a small
fraction of those targets and are configurable:

``BACKTEST_NFR_SWEEP_MIN_COMBOS_PER_MIN``
    Floor for the vectorized sweep (default 1000).
``BACKTEST_NFR_EVENT_MAX_SECONDS``
    Ceiling for the event-driven run (default 120).
``BACKTEST_NFR_EVENT_SYMBOLS`` / ``BACKTEST_NFR_EVENT_SESSIONS``
    Event-driven universe size and session count (default 50 x 504; set 500 x
    2520 for the full design workload).
``BACKTEST_NFR_SWEEP_SESSIONS`` / ``BACKTEST_NFR_SWEEP_COMBOS``
    Sweep window and grid size (default 21 sessions, 200 combos).

Measured numbers are printed (run with ``-s``) so drift can be tracked.
"""

from __future__ import annotations

import os
import time
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.benchmark

#: Design reference targets (documented; the asserted floors are configurable).
DESIGN_SWEEP_COMBOS_PER_MIN = 10_000
DESIGN_EVENT_SECONDS = 60.0


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def _env_int(name: str, default: int) -> int:
    return int(_env_float(name, default))


class _SyntheticFeed:
    """Seeded random-walk ``DataFeed`` backed by dense arrays (fast slicing)."""

    def __init__(self, n_symbols: int, n_sessions: int, seed: int = 7) -> None:
        rng = np.random.default_rng(seed)
        self.symbols = [f"S{i:04d}" for i in range(n_symbols)]
        self._sessions = pd.bdate_range("2010-01-04", periods=n_sessions)
        steps = rng.normal(0.0003, 0.01, size=(n_sessions, n_symbols))
        self._close = 100.0 * np.exp(np.cumsum(steps, axis=0))
        self._col = {s: j for j, s in enumerate(self.symbols)}

    @property
    def start(self) -> date:
        return self._sessions[0].date()

    @property
    def end(self) -> date:
        return self._sessions[-1].date()

    def sessions(self, start, end):
        s = self._sessions
        return s[(s >= pd.Timestamp(start)) & (s <= pd.Timestamp(end))]

    def history(self, symbols, end, lookback):
        hi = int(self._sessions.searchsorted(pd.Timestamp(end), side="right"))
        lo = max(0, hi - int(lookback))
        names = [s for s in symbols if s in self._col]
        block = self._close[lo:hi][:, [self._col[s] for s in names]]
        n_t = hi - lo
        flat = block.ravel()
        return pd.DataFrame(
            {
                "symbol": np.tile(np.array(names, dtype=object), n_t),
                "session": np.repeat(self._sessions[lo:hi].to_numpy(), len(names)),
                "open": flat,
                "high": flat,
                "low": flat,
                "close": flat,
                "volume": 1_000_000.0,
                "adj_factor": 1.0,
            }
        )


class _TiltStrategy:
    """Two-name tilt: ``tilt`` to the first symbol, the rest to the second."""

    def __init__(self, symbols: list[str], tilt: float) -> None:
        self.id = f"tilt_{tilt:.4f}"
        self._symbols = symbols[:2]
        self._tilt = float(tilt)

    def generate(self, data) -> pd.DataFrame:
        data.window(self._symbols, lookback=1)
        return pd.DataFrame(
            {"weight": [self._tilt, 1.0 - self._tilt]}, index=self._symbols
        )


class _EqualWeightStrategy:
    """Long-only equal weight over the whole universe."""

    id = "equal_weight"

    def __init__(self, symbols: list[str]) -> None:
        self._symbols = symbols

    def generate(self, data) -> pd.DataFrame:
        w = 1.0 / len(self._symbols)
        return pd.DataFrame({"weight": w}, index=self._symbols)


def _config(feed: _SyntheticFeed, engine: str):
    from openbb_backtest.models import BacktestConfig

    return BacktestConfig(
        strategy="bench",
        universe=feed.symbols,
        start=feed.start,
        end=feed.end,
        engine=engine,
        initial_cash=Decimal("1000000"),
    )


def test_vectorized_sweep_throughput_meets_floor():
    """Vectorized sweep sustains the configured combos/min floor."""
    from openbb_backtest.engine.vectorized import (
        TARGET_COMBOS_PER_MIN,
        benchmark_sweep,
    )

    n_sessions = _env_int("BACKTEST_NFR_SWEEP_SESSIONS", 21)
    n_combos = _env_int("BACKTEST_NFR_SWEEP_COMBOS", 200)
    floor = _env_float("BACKTEST_NFR_SWEEP_MIN_COMBOS_PER_MIN", 1000)
    feed = _SyntheticFeed(n_symbols=10, n_sessions=n_sessions)
    cfg = _config(feed, "vectorized")
    grid = {"tilt": list(np.linspace(0.0, 1.0, n_combos))}

    # Warm-up (imports, JIT) is excluded from the measurement, per the design.
    benchmark_sweep(
        lambda tilt: _TiltStrategy(feed.symbols, tilt), {"tilt": [0.0, 1.0]}, cfg, feed
    )
    bench = benchmark_sweep(
        lambda tilt: _TiltStrategy(feed.symbols, tilt), grid, cfg, feed
    )

    print(  # noqa: T201
        f"\n[nfr] vectorized sweep: {bench.n_combos} combos x {n_sessions} sessions "
        f"in {bench.elapsed_s:.3f}s = {bench.combos_per_min:,.0f} combos/min "
        f"(floor {floor:,.0f}; design {DESIGN_SWEEP_COMBOS_PER_MIN:,})"
    )
    assert TARGET_COMBOS_PER_MIN == DESIGN_SWEEP_COMBOS_PER_MIN
    assert bench.n_combos == n_combos
    assert bench.combos_per_min >= floor


def test_event_driven_run_within_time_ceiling():
    """One event-driven backtest finishes inside the configured time ceiling."""
    from openbb_backtest.engine.event_driven import EventDrivenEngine
    from openbb_backtest.engine.execution import RealisticBroker

    n_symbols = _env_int("BACKTEST_NFR_EVENT_SYMBOLS", 50)
    n_sessions = _env_int("BACKTEST_NFR_EVENT_SESSIONS", 504)
    ceiling = _env_float("BACKTEST_NFR_EVENT_MAX_SECONDS", 120)
    feed = _SyntheticFeed(n_symbols=n_symbols, n_sessions=n_sessions)
    cfg = _config(feed, "event")
    broker = RealisticBroker(cfg.commission, cfg.slippage)

    start = time.perf_counter()
    result = EventDrivenEngine().run(
        _EqualWeightStrategy(feed.symbols), cfg, feed, broker
    )
    elapsed = time.perf_counter() - start

    print(  # noqa: T201
        f"\n[nfr] event-driven: {n_symbols} symbols x {n_sessions} sessions "
        f"in {elapsed:.2f}s (ceiling {ceiling:.0f}s; design "
        f"{DESIGN_EVENT_SECONDS:.0f}s for 500 x 2520)"
    )
    assert len(result.equity_curve) > 0
    assert elapsed <= ceiling
