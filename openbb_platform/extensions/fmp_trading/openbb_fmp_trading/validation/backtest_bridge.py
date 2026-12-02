"""Bridge from a techtrade confluence preset to openbb-backtest's overfitting maths.

``obb.fmp_trading.validate`` asks: *if this confluence preset had traded every
session of ``[start_date, end_date]`` on 5-minute bars, was the edge robust,
fragile or overfit?*

Design (issue #134, P6.1):

* The preset is replayed **here**, flat-by-close, over intraday bars from
  ``fmp_cached`` (the tick loop's own bar source). The openbb-backtest *engine*
  is deliberately NOT used: its Nautilus backend runs daily bars with reviewed
  strategies only (``buy_and_hold`` / ``target_weight_rebalance``) and its legacy
  engine is daily-bar too, so an intraday confluence strategy would need a new
  reviewed strategy or a gate bypass. Neither is done.
* PBO, Deflated Sharpe, the verdict gate and the WFO / CPCV splitters are the
  standalone ``openbb_backtest.validation`` primitives, reused unchanged.
* ``openbb_backtest`` is imported lazily. When the ``[validation]`` extra is
  missing, :class:`FmpTradingDependencyError` is raised; no success-shaped
  result is ever returned.

Candidate configurations (the PBO columns / DSR trials) are the preset's
confluence weights crossed with :data:`THRESHOLD_GRID` entry thresholds.
Money and quantities stay :class:`~decimal.Decimal`; they only become floats at
the statistics boundary (numpy), as the validation primitives require.
"""

# pylint: disable=import-outside-toplevel

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

import numpy as np
from openbb_core.app.model.abstract.error import OpenBBError
from pydantic import BaseModel, ConfigDict

PROVIDER = "fmp_cached"
INTERVAL = "5min"
_EXCHANGE_TZ = ZoneInfo("America/New_York")

#: Trailing bars handed to the techtrade indicator builder per signal.
SIGNAL_LOOKBACK_BARS = 100
#: Minimum bars before the first signal (indicator warm-up).
WARMUP_BARS = 30
#: Entry thresholds crossed with the preset: the PBO columns / DSR trials.
THRESHOLD_GRID: tuple[Decimal, ...] = tuple(
    Decimal(x) for x in ("0.25", "0.30", "0.40", "0.50", "0.60")
)
DEFAULT_ENTRY_THRESHOLD = Decimal("0.40")
#: Trading sessions per year, for annualising a per-session Sharpe.
SESSIONS_PER_YEAR = 252
_PBO_MAX_GROUPS = 16
_PIP_HINT = "pip install 'openbb-fmp-trading[validation]'"

Direction = Literal["long", "short", "flat"]
#: ``(preset, symbol, trailing_rows, as_of) -> composite score in [-1, 1]``.
ScoreFn = Callable[[str, str, list[dict[str, float]], date], float]
#: ``(symbol, start_date, end_date) -> intraday bars`` (dict or attr records).
BarFetcher = Callable[[str, date, date], Sequence[Any]]


class FmpTradingDependencyError(OpenBBError):
    """An optional extra (``openbb-backtest``) is required but not installed."""

    def __init__(self, extra: str = "validation") -> None:
        super().__init__(
            f"obb.fmp_trading.validate requires the '{extra}' extra "
            f"(openbb-backtest), which is not installed. Install it with: "
            f"{_PIP_HINT}"
        )
        self.extra = extra


class FmpTradingValidationError(OpenBBError):
    """Validation could not be computed (bad input, too little data, no trades)."""


class ValidationReport(BaseModel):
    """Robustness verdict for one preset over one date range."""

    model_config = ConfigDict(frozen=True)

    verdict: Literal["robust", "fragile", "overfit"]
    pbo: float
    deflated_sharpe: float
    n_splits: int
    n_trials: int
    oos_sharpe_mean: float
    oos_sharpe_std: float
    method: Literal["wfo", "cpcv"]
    preset_name: str
    symbols: list[str]
    start_date: str
    end_date: str
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe dict for ``OBBject.results``."""
        return self.model_dump(mode="json")


def _require_validation() -> Any:
    """Lazily import the standalone openbb-backtest validation primitives."""
    try:
        from openbb_backtest import validation as bt
    except ImportError as exc:
        raise FmpTradingDependencyError("validation") from exc
    return bt


def resolve_indicator_config(
    preset: str,  # pylint: disable=unused-argument
) -> Any:
    """Deterministic indicator config for ``preset`` (never the user-local tuned file).

    Presets only reweight the confluence votes; their indicator periods are
    techtrade's shipped ``DEFAULT_CONFIG``. Passing it explicitly stops
    ``build_indicator_panel`` consulting ``~/.openbb_platform/techtrade_tuned.json``,
    which would make results machine-dependent and in-sample.
    """
    from openbb_techtrade.engine.indicators import DEFAULT_CONFIG

    return DEFAULT_CONFIG


def techtrade_score(
    preset: str, symbol: str, rows: list[dict[str, float]], as_of: date
) -> float:
    """Composite confluence score of the last bar (techtrade engine, no new maths)."""
    from openbb_techtrade.engine.confluence import composite_score
    from openbb_techtrade.engine.indicators import build_indicator_panel
    from openbb_techtrade.strategies.presets import resolve_preset

    panel = build_indicator_panel(
        symbol, as_of, rows, config=resolve_indicator_config(preset)
    )
    score, _votes = composite_score(panel, weights=resolve_preset(preset))
    return float(score)


def _direction(score: float, entry_threshold: Decimal) -> Direction:
    threshold = float(entry_threshold)
    if score >= threshold:
        return "long"
    if score <= -threshold:
        return "short"
    return "flat"


def _exchange_naive(value: Any) -> datetime:
    """Bar-start as tz-naive America/New_York wall-clock (the session clock).

    ``fmp_cached`` already returns exchange-local naive timestamps (its UTC key
    column is not exposed); a tz-aware value (e.g. UTC) is converted so the
    session date is never the UTC date.
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is not None:
        value = value.astimezone(_EXCHANGE_TZ).replace(tzinfo=None)
    return value


def fetch_bars_fmp_cached(symbol: str, start: date, end: date) -> Sequence[Any]:
    """Default bar source: ``obb.fmp_cached.equity_intraday_historical``.

    Maps the fetcher's ``date`` (bar start) to the bridge's ``ts`` and keeps
    OHLCV; ``is_extended`` rows (if any) are passed through for filtering.
    """
    from openbb import obb

    results = obb.fmp_cached.equity_intraday_historical(  # type: ignore[union-attr]
        symbol=symbol,
        interval=INTERVAL,
        start_date=start,
        end_date=end,
        extended_hours=False,
        provider=PROVIDER,
    ).results
    return [
        {
            "ts": _exchange_naive(_field(rec, "date")),
            "open": _field(rec, "open"),
            "high": _field(rec, "high"),
            "low": _field(rec, "low"),
            "close": _field(rec, "close"),
            "volume": _field(rec, "volume"),
            "is_extended": bool(
                rec.get("is_extended", False)
                if isinstance(rec, Mapping)
                else getattr(rec, "is_extended", False)
            ),
        }
        for rec in results or []
    ]


def _field(record: Any, name: str) -> Any:
    if isinstance(record, Mapping):
        return record[name]
    return getattr(record, name)


class _Bar:  # pylint: disable=too-few-public-methods
    __slots__ = ("ts", "open", "high", "low", "close", "volume")

    def __init__(self, record: Any) -> None:
        ts = _field(record, "ts")
        self.ts: datetime = _exchange_naive(ts)
        self.open = Decimal(str(_field(record, "open")))
        self.high = Decimal(str(_field(record, "high")))
        self.low = Decimal(str(_field(record, "low")))
        self.close = Decimal(str(_field(record, "close")))
        self.volume = int(_field(record, "volume"))

    def row(self) -> dict[str, float]:
        """Float OHLCV row for the techtrade indicator builder."""
        return {
            "open": float(self.open),
            "high": float(self.high),
            "low": float(self.low),
            "close": float(self.close),
            "volume": float(self.volume),
        }


def _normalise_bars(records: Sequence[Any]) -> list[_Bar]:
    bars = []
    for rec in records:
        extended = (
            rec.get("is_extended", False)
            if isinstance(rec, Mapping)
            else getattr(rec, "is_extended", False)
        )
        if extended:
            continue  # regular session only: flat-by-close discipline
        bars.append(_Bar(rec))
    bars.sort(key=lambda b: b.ts)
    return bars


def _bar_returns(
    bars: list[_Bar], scores: list[float | None], entry_threshold: Decimal
) -> list[tuple[datetime, Decimal]]:
    """Per-bar strategy returns, flat at every session boundary.

    The signal at bar ``t``'s close earns ``close[t+1] / close[t] - 1`` (long) or
    its negation (short) when ``t+1`` is in the same session; the last bar of a
    session never carries a position overnight.
    """
    out: list[tuple[datetime, Decimal]] = []
    for i in range(len(bars) - 1):
        score = scores[i]
        if score is None or bars[i].ts.date() != bars[i + 1].ts.date():
            continue
        direction = _direction(score, entry_threshold)
        if direction == "flat" or bars[i].close == 0:
            continue
        move = (bars[i + 1].close - bars[i].close) / bars[i].close
        out.append((bars[i + 1].ts, move if direction == "long" else -move))
    return out


def _sharpe(x: np.ndarray) -> float | None:
    if x.size < 2:
        return None
    sd = float(np.std(x, ddof=1))
    if sd == 0.0 or not math.isfinite(sd):
        return None
    return float(np.mean(x)) / sd


class BacktestBridge:
    """Replay a techtrade preset on intraday bars and test it for overfitting."""

    def __init__(
        self,
        provider: str = PROVIDER,
        *,
        fetch_bars: BarFetcher | None = None,
        score_fn: ScoreFn | None = None,
    ) -> None:
        if provider != PROVIDER:
            raise ValueError(
                f"BacktestBridge only supports {PROVIDER!r}, got {provider!r}"
            )
        self.provider = provider
        self._fetch_bars = fetch_bars or fetch_bars_fmp_cached
        self._score = score_fn or techtrade_score

    def _session_matrix(
        self,
        symbols: list[str],
        preset: str,
        start_date: date,
        end_date: date,
    ) -> tuple[list[date], np.ndarray]:
        """``(sessions, daily_returns[T, N])``: one column per threshold config."""
        per_config: list[dict[datetime, list[Decimal]]] = [
            defaultdict(list) for _ in THRESHOLD_GRID
        ]
        all_sessions: set[date] = set()
        for symbol in symbols:
            bars = _normalise_bars(self._fetch_bars(symbol, start_date, end_date))
            bars = [b for b in bars if start_date <= b.ts.date() <= end_date]
            if len(bars) <= WARMUP_BARS + 1:
                raise FmpTradingValidationError(
                    f"{symbol}: {len(bars)} intraday bars in "
                    f"[{start_date}, {end_date}]; need more than "
                    f"{WARMUP_BARS + 1}"
                )
            all_sessions.update(b.ts.date() for b in bars)
            rows = [b.row() for b in bars]
            scores: list[float | None] = [None] * len(bars)
            for i in range(WARMUP_BARS, len(bars)):
                window = rows[max(0, i + 1 - SIGNAL_LOOKBACK_BARS) : i + 1]
                scores[i] = self._score(preset, symbol, window, bars[i].ts.date())
            for k, threshold in enumerate(THRESHOLD_GRID):
                for ts, ret in _bar_returns(bars, scores, threshold):
                    per_config[k][ts].append(ret)
        sessions = sorted(all_sessions)
        index = {d: i for i, d in enumerate(sessions)}
        matrix = np.zeros((len(sessions), len(THRESHOLD_GRID)), dtype=float)
        for k, by_ts in enumerate(per_config):
            for ts, rets in by_ts.items():
                # equal-weight across symbols at the same bar, summed per session
                matrix[index[ts.date()], k] += float(sum(rets) / len(rets))
        return sessions, matrix

    @staticmethod
    def _indicator_config_payload(preset: str) -> Any:
        """Return the resolved indicator config for the hash (``None`` if techtrade is absent)."""
        try:
            return asdict(resolve_indicator_config(preset))
        except ImportError:
            return None

    @staticmethod
    def _config_hash(payload: Mapping[str, Any]) -> str:
        blob = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    @staticmethod
    def _check_inputs(  # pylint: disable=too-many-positional-arguments
        preset: str,
        symbols: Sequence[str],
        start_date: date,
        end_date: date,
        method: str,
        entry_threshold: Decimal,
    ) -> list[str]:
        if method not in ("wfo", "cpcv"):
            raise FmpTradingValidationError(
                f"method must be 'wfo' or 'cpcv', got {method!r}"
            )
        if end_date < start_date:
            raise FmpTradingValidationError("end_date precedes start_date")
        syms = [s.strip().upper() for s in symbols if s.strip()]
        if not syms:
            raise FmpTradingValidationError("at least one symbol is required")
        if entry_threshold not in THRESHOLD_GRID:
            raise FmpTradingValidationError(
                f"entry_threshold must be one of "
                f"{[str(t) for t in THRESHOLD_GRID]}, got {entry_threshold}"
            )
        from openbb_techtrade.strategies.presets import PRESETS

        if preset not in PRESETS:
            raise FmpTradingValidationError(
                f"unknown preset {preset!r}; valid presets: "
                f"{', '.join(sorted(PRESETS))}"
            )
        return syms

    def validate(  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
        self,
        preset: str,
        symbols: Sequence[str],
        start_date: date,
        end_date: date,
        method: Literal["wfo", "cpcv"] = "wfo",
        entry_threshold: Decimal = DEFAULT_ENTRY_THRESHOLD,
    ) -> ValidationReport:
        """Run the preset through WFO/CPCV + PBO + Deflated Sharpe.

        Raises
        ------
        FmpTradingDependencyError
            ``openbb-backtest`` (``[validation]`` extra) is not installed.
        FmpTradingValidationError
            Bad input, too little data, or an undefined statistic (e.g. the
            preset never trades). Never returns a placeholder report.
        """
        bt = _require_validation()
        entry_threshold = Decimal(str(entry_threshold))
        syms = self._check_inputs(
            preset, symbols, start_date, end_date, method, entry_threshold
        )

        sessions, matrix = self._session_matrix(syms, preset, start_date, end_date)
        n_sessions, n_trials = matrix.shape
        if n_sessions < 8:
            raise FmpTradingValidationError(
                f"only {n_sessions} sessions of bars; need at least 8 for "
                "walk-forward / CPCV / PBO"
            )
        cand = list(THRESHOLD_GRID).index(entry_threshold)

        n_groups = min(_PBO_MAX_GROUPS, n_sessions - (n_sessions % 2))
        try:
            pbo = float(bt.pbo(matrix, n_groups=n_groups))
        except ValueError as exc:
            raise FmpTradingValidationError(f"PBO undefined: {exc}") from exc

        if method == "cpcv":
            folds = bt.cpcv(sessions)
        else:
            test = max(1, n_sessions // 4)
            folds = bt.walk_forward(sessions, max(1, n_sessions // 2), test, test)
        fold_sharpes: list[float] = []
        oos_idx: set[int] = set()
        for fold in folds:
            test_idx = np.asarray(fold.test_idx, dtype=int)
            oos_idx.update(int(i) for i in test_idx)
            sharpe = _sharpe(matrix[test_idx, cand])
            if sharpe is not None:
                fold_sharpes.append(sharpe * math.sqrt(SESSIONS_PER_YEAR))
        oos = matrix[sorted(oos_idx), cand]
        per_obs = _sharpe(oos)
        if per_obs is None or not fold_sharpes:
            raise FmpTradingValidationError(
                "the preset produced no out-of-sample variance (no trades "
                "taken); Sharpe is undefined"
            )

        trial_sharpes = [
            s for s in (_sharpe(matrix[:, k]) for k in range(n_trials)) if s is not None
        ]
        sr_var = float(np.var(trial_sharpes, ddof=1)) if len(trial_sharpes) > 1 else 0.0
        centred = oos - oos.mean()
        m2 = float(np.mean(centred**2))
        skew = float(np.mean(centred**3) / m2**1.5)
        kurt = float(np.mean(centred**4) / m2**2)
        dsr = float(
            bt.deflated_sharpe(
                per_obs, n_trials, skew, kurt, int(oos.size), sr_variance=sr_var
            )
        )
        annual = per_obs * math.sqrt(SESSIONS_PER_YEAR)
        label = bt.verdict(pbo=pbo, dsr=dsr, oos_sharpe=annual)

        return ValidationReport(
            verdict=label,
            pbo=pbo,
            deflated_sharpe=dsr,
            n_splits=len(folds),
            n_trials=n_trials,
            oos_sharpe_mean=float(np.mean(fold_sharpes)),
            oos_sharpe_std=(
                float(np.std(fold_sharpes, ddof=1)) if len(fold_sharpes) > 1 else 0.0
            ),
            method=method,
            preset_name=preset,
            symbols=syms,
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
            config_hash=self._config_hash(
                {
                    "preset": preset,
                    "symbols": syms,
                    "start": start_date,
                    "end": end_date,
                    "method": method,
                    "interval": INTERVAL,
                    "provider": self.provider,
                    "grid": [str(t) for t in THRESHOLD_GRID],
                    "entry_threshold": str(THRESHOLD_GRID[cand]),
                    "indicator_config": self._indicator_config_payload(preset),
                    "lookback": SIGNAL_LOOKBACK_BARS,
                }
            ),
        )
