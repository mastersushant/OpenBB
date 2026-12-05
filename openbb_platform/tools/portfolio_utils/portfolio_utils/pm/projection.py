"""Seeded, deterministic Monte Carlo goal projection (#1504, AC-13).

A PROJECTION, NOT ADVICE: the output is a statistical illustration under the
stated capital-market assumptions, never a forecast or a recommendation.

Method
------
* **Portfolio assumptions.** A goal's asset-class mix (its AC-02 profile mix,
  else the household ``asset_class_targets``) is combined with per-class
  annual expected return and volatility (:data:`DEFAULT_ASSUMPTIONS`, or the
  owner's ``market_assumption`` items) and the labelled default correlations
  (:data:`DEFAULT_CORRELATIONS`): ``r = sum(w_i r_i)``,
  ``sigma^2 = sum_ij w_i w_j rho_ij sigma_i sigma_j``.
* **Paths.** Monthly steps. Each month's gross return is lognormal with mean
  ``(1 + r) ** (1/12)`` and the annual volatility scaled by ``sqrt(1/12)``
  (log-space ``s^2 = ln(1 + sigma^2 / (1 + r)^2) / 12``,
  ``mu = ln(1 + r) / 12 - s^2 / 2``). The planned monthly contribution is
  added at the END of each month: ``V_t = V_{t-1} * G_t + C``.
* **Zero volatility** gives ``G_t = (1 + r) ** (1/12)`` exactly, so the
  projection equals the closed-form future value (:func:`future_value`):
  ``PV (1+i)^n + C ((1+i)^n - 1) / i`` (``PV + C n`` when ``i == 0``).
* **Outputs.** P10/P50/P90 of the value at every 12th month and at the
  horizon, and the success probability ``P(V_n >= target)``.
* **Determinism.** :func:`simulate` draws from ``numpy.random.default_rng``
  seeded with ``(seed, sha256(key))``: the same seed and key give the same
  numbers on every run, independent of the goal order.
* **Caps** keep the route fast: at most :data:`MAX_SIMULATIONS` paths and
  :data:`MAX_HORIZON_MONTHS` months; nominal values, no inflation, no taxes
  or fees.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass, field

import numpy as np

DISCLAIMER = (
    "Projection, not advice: a statistical illustration under the stated "
    "assumptions (nominal, before taxes and fees), not a forecast."
)
DEFAULT_SEED = 1504
DEFAULT_SIMULATIONS = 1000
MAX_SIMULATIONS = 2000
MAX_HORIZON_MONTHS = 50 * 12
PERCENTILES = (10, 50, 90)
ASSUMPTIONS_VERSION = "cma-default-2026-12"

# Labelled default capital-market assumptions (annual, nominal, percent). The
# owner overrides any class with a ``market_assumption`` config item.
DEFAULT_ASSUMPTIONS: dict[str, tuple[float, float]] = {
    "equity": (7.0, 16.0),
    "bonds": (4.0, 6.0),
    "cash": (3.0, 1.0),
    "other": (5.0, 12.0),
}
# Labelled default pairwise correlations; every other pair is 0.
DEFAULT_CORRELATIONS: dict[frozenset[str], float] = {
    frozenset({"equity", "bonds"}): 0.2,
    frozenset({"equity", "other"}): 0.6,
    frozenset({"bonds", "other"}): 0.2,
}


class CannotProject(ValueError):
    """The inputs do not support a projection; the message is the reason."""


@dataclass(frozen=True)
class Assumptions:
    """Per-class annual return and volatility (percent) and their source."""

    classes: Mapping[str, tuple[float, float]]
    version: str
    source: str  # "default" or "owner"
    owner_classes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        """JSON-ready assumptions (for the AI context and the table)."""
        return {
            "version": self.version,
            "source": self.source,
            "owner_classes": list(self.owner_classes),
            "classes": {
                c: {"expected_return_pct": r, "volatility_pct": v}
                for c, (r, v) in sorted(self.classes.items())
            },
            "correlations": {
                "/".join(sorted(k)): v
                for k, v in sorted(DEFAULT_CORRELATIONS.items(), key=str)
            },
        }


def assumptions(
    owner_items: list[dict[str, object]], config_version: int | None = None
) -> Assumptions:
    """Return the defaults, overridden per class by the owner's items."""
    classes = dict(DEFAULT_ASSUMPTIONS)
    owned = []
    for item in owner_items:
        cls = str(item["asset_class"])
        classes[cls] = (
            float(item["expected_return_pct"]),  # type: ignore[arg-type]
            float(item["volatility_pct"]),  # type: ignore[arg-type]
        )
        owned.append(cls)
    if not owned:
        return Assumptions(classes, ASSUMPTIONS_VERSION, "default")
    return Assumptions(
        classes,
        f"owner-config-v{config_version}+{ASSUMPTIONS_VERSION}",
        "owner",
        tuple(sorted(owned)),
    )


def portfolio_params(
    mix: Mapping[str, float], assume: Assumptions
) -> tuple[float, float]:
    """Annual expected return and volatility (fractions) of a percent mix."""
    total = sum(float(v) for v in mix.values())
    if total <= 0:
        raise CannotProject("allocation mix is empty")
    weights = {c: float(v) / total for c, v in mix.items() if float(v) > 0}
    unknown = sorted(c for c in weights if c not in assume.classes)
    if unknown:
        raise CannotProject(f"no capital-market assumption for {unknown[0]}")
    ret = sum(w * assume.classes[c][0] / 100 for c, w in weights.items())
    var = 0.0
    for a, wa in weights.items():
        for b, wb in weights.items():
            rho = 1.0 if a == b else DEFAULT_CORRELATIONS.get(frozenset({a, b}), 0.0)
            var += wa * wb * rho * assume.classes[a][1] * assume.classes[b][1] / 1e4
    return ret, math.sqrt(max(var, 0.0))


def monthly_rate(annual_return: float) -> float:
    """Monthly rate equivalent to an annual return."""
    return (1.0 + annual_return) ** (1.0 / 12.0) - 1.0


def future_value(
    present: float, monthly_contribution: float, annual_return: float, months: int
) -> float:
    """Closed-form future value (end-of-month contributions)."""
    i = monthly_rate(annual_return)
    growth = (1.0 + i) ** months
    annuity = months if i == 0 else (growth - 1.0) / i
    return present * growth + monthly_contribution * annuity


@dataclass
class Projection:  # pylint: disable=too-many-instance-attributes
    """Percentile bands and success probability of one goal."""

    months: int
    simulations: int
    seed: int
    annual_return: float
    annual_volatility: float
    band_months: list[int]
    bands: dict[int, list[float]] = field(default_factory=dict)
    success_probability: float | None = None

    def at_horizon(self) -> dict[str, float]:
        """P10/P50/P90 at the horizon."""
        return {f"p{p}": self.bands[p][-1] for p in PERCENTILES}


def _rng(seed: int, key: str) -> np.random.Generator:
    digest = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)
    return np.random.default_rng([seed, digest])


def simulate(  # pylint: disable=too-many-arguments
    *,
    present: float,
    monthly_contribution: float,
    annual_return: float,
    annual_volatility: float,
    months: int,
    target: float | None = None,
    simulations: int = DEFAULT_SIMULATIONS,
    seed: int = DEFAULT_SEED,
    key: str = "",
) -> Projection:
    """Seeded Monte Carlo of a goal's value; see the module docstring."""
    if months < 1:
        raise CannotProject("target date is not after the as-of date")
    if months > MAX_HORIZON_MONTHS:
        raise CannotProject("horizon is longer than 50 years")
    if not 1 <= simulations <= MAX_SIMULATIONS:
        raise CannotProject(f"simulations must be 1-{MAX_SIMULATIONS}")
    if annual_return <= -1.0 or annual_volatility < 0:
        raise CannotProject("return or volatility assumption out of range")
    s2 = math.log1p(annual_volatility**2 / (1.0 + annual_return) ** 2) / 12.0
    mu = math.log1p(annual_return) / 12.0 - s2 / 2.0
    if s2 == 0:
        gross = np.full((simulations, months), (1.0 + annual_return) ** (1 / 12))
    else:
        draws = _rng(seed, key).standard_normal((simulations, months))
        gross = np.exp(mu + math.sqrt(s2) * draws)
    values = np.empty((simulations, months))
    current = np.full(simulations, float(present))
    for m in range(months):
        current = current * gross[:, m] + monthly_contribution
        values[:, m] = current
    band_months = sorted({*range(12, months + 1, 12), months})
    cols = values[:, [m - 1 for m in band_months]]
    out = Projection(
        months=months,
        simulations=simulations,
        seed=seed,
        annual_return=annual_return,
        annual_volatility=annual_volatility,
        band_months=band_months,
    )
    for p in PERCENTILES:
        out.bands[p] = [round(float(v), 2) for v in np.percentile(cols, p, axis=0)]
    if target is not None:
        out.success_probability = round(float(np.mean(values[:, -1] >= target)), 4)
    return out
