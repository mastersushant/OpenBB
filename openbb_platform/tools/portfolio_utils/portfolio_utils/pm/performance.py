"""Portfolio Manager performance: TWR, MWR and benchmark per group (#1502, AC-11).

Built on the AC-09 rollup (:func:`rollup.load` + :func:`rollup.build`, so the
buckets, account scope and masking rules are the rollup's own) and the AC-04
Fidelity account history (``account_activity``). Views, served under
``/pm/<view>`` by the import-wizard backend behind its bearer-token gate:

=============  ==================================================================
``returns``    table: per group of the pivot (plus a ``Total`` row) the linked
               TWR, the MWR (XIRR), net flows and the benchmark return/excess
``benchmark``  chart: the managed assets (or one ``bucket``) vs the benchmark
               blend, both rebased to 100 at the start of the period
=============  ==================================================================

Method
------
* **Valuations** are the ``Portfolio_Positions`` snapshot dates in the period
  (per account, the latest snapshot on or before each date, as the rollup
  reads them), all grouped under the configuration in force at ``as_of``.
  The period starts at the latest snapshot on or before its start date (at
  most :data:`GRACE_DAYS` before it); otherwise at the first snapshot after
  it, and the row is ``partial`` with ``measured_from`` showing the date.
* **Per-account cadence.** Accounts are exported on their own schedules, so
  at a valuation date an account may still show an older snapshot, and its
  value only moves on its own snapshot dates. A flow stays in the
  sub-period that contains its trade date (weighted by that date) when the
  valuation ending that sub-period already reflects it, i.e. the account
  has a snapshot between the trade date and that valuation. Otherwise the
  account is stale there, and the flow is booked on the account's NEXT
  snapshot on or after the trade date (the first value that reflects it),
  so it falls in the sub-period that ends at that fresh snapshot. A flow
  already in the opening value is outside the period; a flow after the
  account's last snapshot is not valued yet: it is left out and the
  account's ``flow_coverage`` is ``partial``. So a monthly account next to a
  daily one (or a newly exported account) never turns a contribution into a
  loss; its market moves between exports land on its export dates. The MWR
  uses the same booking dates.
* **TWR** chain-links Modified Dietz sub-period returns between consecutive
  valuations: ``r = (V1 - V0 - F) / (V0 + sum(w_i F_i))`` with
  ``w_i = (d1 - t_i) / (d1 - d0)``. Snapshots are end-of-day, so a flow on a
  valuation date belongs to the sub-period that ends on it (weight 0).
* **MWR** is the XIRR of ``-V0`` at the start, ``-F`` for each flow and
  ``+V_end`` at the end: ``mwr_annualized``, and ``mwr`` over the period
  (``(1 + r) ** (days / 365) - 1``), comparable with the TWR.
* **Flows per group.** External flows (contribution, distribution,
  transfer) go to the bucket of the account's cash (its Fidelity core
  position, else ``CASH``). Buys, sells, reinvestments, dividends, interest
  and capital-gain distributions on a security move money between the
  security's bucket and the cash bucket (only when they differ), so a
  dividend reinvested in the same bucket is no flow at all, and the Total
  row sees external flows only. Fees and withheld tax stay in the return.
* **Never an invented 0.** An unknown value makes the TWR ``None``
  (``unknown``). Without any activity for the accounts the MWR is ``None``
  and ``flow_coverage`` is ``flows not imported`` (the TWR is then a
  value-only figure and the row is ``partial``). Accounts whose history
  starts more than :data:`FLOW_GRACE_DAYS` after the start, external rows
  without an amount and unrecognized actions make ``flow_coverage``
  ``partial``. Bank cash (``bank_transactions``) is not part of these
  returns: it has no Fidelity history.
* **Benchmark.** A blend of tickers, daily rebalanced to fixed weights, from
  the fmp_cached ``equity_historical`` daily closes (total return
  ``splits_and_dividends`` first, else ``splits_only`` as price return),
  read-only through ``PM_FMP_CACHE_DATABASE``. Precedence: the request's
  ``blend`` (``SPY:60,AGG:40``), the owner's AC-02 ``benchmark`` entry for
  the bucket, the household ``benchmark``, then :data:`DEFAULT_BLEND`
  (``benchmark_source`` says which). No price source or a failed read is
  ``unavailable``; a ticker without prices is ``unknown``.
* **Privacy.** Group names leave through the shared
  :func:`~portfolio_utils.import_wizard.masking.mask_label`; logs carry
  counts only.
"""

from __future__ import annotations

import logging
import math
import os
import re
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Protocol

from portfolio_utils.import_wizard.importers import ACTIVITY_TABLE, POSITIONS_TABLE
from portfolio_utils.import_wizard.masking import mask_label

from .rollup import (
    CASH_SYMBOL,
    Inputs,
    Position,
    Rollup,
    assign,
    build,
    check_dimension,
    check_scope,
    load,
    mask_label as rollup_mask,
    match_account,
    read_positions,
)

LOG = logging.getLogger("portfolio_utils.pm")

VIEWS = ("returns", "benchmark")
PERIODS = ("mtd", "qtd", "ytd", "1y", "3y", "all")
DEFAULT_PERIOD = "ytd"
GRACE_DAYS = 7
FLOW_GRACE_DAYS = 31
MAX_VALUATIONS = 400
TOTAL = "Total"
CENT = 0.01
# Owner decision pending (#1502): the demo showed 70/30 and 60/40. PM uses 60/40.
DEFAULT_BLEND: tuple[tuple[str, float], ...] = (("SPY", 60.0), ("AGG", 40.0))
MAX_BLEND = 10
EXTERNAL_ACTIONS = frozenset({"contribution", "distribution", "transfer"})
TRADE_ACTIONS = frozenset(
    {"buy", "sell", "reinvestment", "dividend", "interest", "cap_gain_dist"}
)
INTERNAL_ACTIONS = frozenset({"fee", "tax_withheld"})
CORE_SYMBOLS = frozenset({"SPAXX", "FDRXX", "FZFXX", "FCASH", "SPRXX", "FZDXX", "CORE"})
_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9.^=/-]{0,14}")

Flow = tuple[date, float]


# -- pure math ----------------------------------------------------------------------
def _dietz_parts(
    start_value: float, end_value: float, flows: list[Flow], start: date, end: date
) -> tuple[float, float]:
    days = (end - start).days
    net = sum(a for _d, a in flows)
    base = start_value + sum(a * (end - d).days / days for d, a in flows)
    return end_value - start_value - net, base


def modified_dietz(
    start_value: float, end_value: float, flows: list[Flow], start: date, end: date
) -> float | None:
    """Return the Modified Dietz return of one sub-period (None: no capital at risk)."""
    if (end - start).days <= 0:
        return None
    gain, base = _dietz_parts(start_value, end_value, flows, start, end)
    return gain / base if base > 0 else None


def twr_index(
    points: list[tuple[date, float | None]], flows: list[Flow]
) -> tuple[list[float | None], str]:
    """Cumulative growth of 1 at each valuation, chain-linking Modified Dietz.

    A sub-period with no capital at risk (an empty bucket funded on its last
    day) is skipped when it has no gain. An unknown value, or a gain without
    capital, makes the rest of the index ``None`` and the status ``unknown``.
    """
    if not points or points[0][1] is None:
        return [None] * len(points), "unknown"
    level: float | None = 1.0
    index: list[float | None] = [1.0]
    measured = 0
    for (d0, v0), (d1, v1) in zip(points, points[1:]):
        if level is None or v0 is None or v1 is None:
            level = None
            index.append(None)
            continue
        sub = [(d, a) for d, a in flows if d0 < d <= d1]
        r = modified_dietz(v0, v1, sub, d0, d1)
        if r is None:
            gain, _base = _dietz_parts(v0, v1, sub, d0, d1)
            if abs(gain) >= CENT:
                level = None
                index.append(None)
                continue
            r = 0.0  # nothing invested in this sub-period: not a measured return
        else:
            measured += 1
        level *= 1 + r
        index.append(level)
    if level is None or (len(points) > 1 and not measured):
        return index, "unknown"
    return index, "ok"


def xirr(cashflows: list[Flow]) -> float | None:
    """Annualized internal rate of return (ACT/365); None when it has no root."""
    if not any(a > 0 for _d, a in cashflows) or not any(a < 0 for _d, a in cashflows):
        return None
    t0 = min(d for d, _a in cashflows)
    terms = [((d - t0).days / 365.0, a) for d, a in cashflows]
    t_max = max(t for t, _a in terms)
    last = sum(a for t, a in terms if t == t_max)

    def npv(rate: float) -> float:
        growth = math.log1p(rate)
        if -t_max * growth > 700:
            return math.copysign(math.inf, last)
        return sum(a * math.exp(-t * growth) for t, a in terms)

    lo, hi = -0.9999999, 1.0
    f_lo, f_hi = npv(lo), npv(hi)
    while f_lo * f_hi > 0 and hi < 1e9:
        hi *= 4
        f_hi = npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(400):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if f_mid == 0 or hi - lo < 1e-14:
            return mid
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


def mwr(
    start: tuple[date, float | None], end: tuple[date, float | None], flows: list[Flow]
) -> tuple[float | None, float | None]:
    """``(period MWR, annualized XIRR)`` of a bucket; None when unknown."""
    (d0, v0), (d1, v1) = start, end
    if v0 is None or v1 is None or d1 <= d0:
        return None, None
    rate = xirr([(d0, -v0)] + [(d, -a) for d, a in flows if d0 < d <= d1] + [(d1, v1)])
    if rate is None:
        return None, None
    return (1 + rate) ** ((d1 - d0).days / 365.0) - 1, rate


def _years_back(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 29 February
        return day.replace(year=day.year - years, day=28)


def period_start(period: str, as_of: date) -> date | None:
    """Last day before the period (its opening valuation); None for ``all``."""
    if period == "mtd":
        return as_of.replace(day=1) - timedelta(days=1)
    if period == "qtd":
        first = 3 * ((as_of.month - 1) // 3) + 1
        return as_of.replace(month=first, day=1) - timedelta(days=1)
    if period == "ytd":
        return date(as_of.year - 1, 12, 31)
    if period in ("1y", "3y"):
        return _years_back(as_of, int(period[0]))
    if period == "all":
        return None
    raise ValueError(f"period must be one of {', '.join(PERIODS)}")


def parse_blend(text: str) -> list[tuple[str, float]]:
    """``SPY:60,AGG:40`` -> ``[("SPY", 60.0), ("AGG", 40.0)]``; ValueError if bad."""
    out: list[tuple[str, float]] = []
    parts = [p.strip() for p in (text or "").split(",") if p.strip()]
    if not parts or len(parts) > MAX_BLEND:
        raise ValueError(f"blend must list 1 to {MAX_BLEND} SYMBOL:weight entries")
    for part in parts:
        symbol, sep, weight = part.partition(":")
        symbol = symbol.strip().upper()
        if not sep or not _SYMBOL.fullmatch(symbol):
            raise ValueError("blend entries are SYMBOL:weight")
        try:
            pct = float(weight)
        except ValueError as exc:
            raise ValueError("blend weights must be numbers") from exc
        if not 0 < pct <= 100 or symbol in {s for s, _w in out}:
            raise ValueError("blend weights are 0-100 per distinct symbol")
        out.append((symbol, pct))
    if abs(sum(w for _s, w in out) - 100) > CENT:
        raise ValueError("blend weights must sum to 100")
    return out


def blend_label(blend: Iterable[tuple[str, float]]) -> str:
    """``SPY 60 / AGG 40``."""
    return " / ".join(f"{s} {w:g}" for s, w in blend)


# -- benchmark prices -----------------------------------------------------------------
class PriceSource(Protocol):  # pylint: disable=too-few-public-methods
    """Daily closes of a ticker: ``([(iso date, close)], basis)``."""

    def closes(self, symbol: str, start: str, end: str) -> tuple[list, str]:
        """Return the closes in ``[start, end]`` and their basis."""


class SqlPrices:  # pylint: disable=too-few-public-methods
    """Read-only fmp_cached ``equity_historical`` reader (daily closes)."""

    ADJUSTMENTS = (
        ("splits_and_dividends", "total return"),
        ("splits_only", "price return"),
    )

    def __init__(self, target: Any) -> None:
        self.target = target

    def closes(self, symbol: str, start: str, end: str) -> tuple[list, str]:
        """Total-return closes when cached, else price-return closes."""
        for adjustment, basis in self.ADJUSTMENTS:
            rows = self.target.query(
                "SELECT date, close FROM equity_historical WHERE symbol = %s "
                "AND date >= %s AND date <= %s AND interval_type = '1d' "
                "AND adjustment_type = %s AND is_valid = 1 ORDER BY date",
                (symbol, start, end, adjustment),
            )
            got = [(str(d)[:10], float(c)) for d, c in rows if c is not None]
            if got:
                return got, basis
        return [], "none"


def prices_from_env() -> PriceSource | None:
    """Return the fmp_cached reader for ``PM_FMP_CACHE_DATABASE`` (None if unset)."""
    database = os.environ.get("PM_FMP_CACHE_DATABASE", "").strip()
    if not database:
        return None
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard.publish import mysql_target

    return SqlPrices(mysql_target(database))


@dataclass
class BenchSeries:
    """A benchmark blend rebased to 100 at its first date."""

    status: str
    dates: list[str] = field(default_factory=list)
    values: list[float] = field(default_factory=list)
    basis: str = ""
    note: str = ""

    def label(self, blend: Iterable[tuple[str, float]]) -> str:
        """``SPY 60 / AGG 40 (total return, daily rebalanced)``."""
        basis = f"{self.basis}, " if self.basis else ""
        return f"{blend_label(blend)} ({basis}daily rebalanced)"

    @property
    def total_return(self) -> float | None:
        """Return over the series (None when there is none)."""
        if self.status in ("unknown", "unavailable") or not self.values:
            return None
        return self.values[-1] / 100 - 1


def blend_index(  # pylint: disable=too-many-locals
    prices: PriceSource | None,
    blend: list[tuple[str, float]],
    start: date,
    end: date,
) -> BenchSeries:
    """Daily-rebalanced blend of closes from ``start`` to ``end``, rebased to 100."""
    if prices is None:
        return BenchSeries("unavailable", note="benchmark prices not configured")
    closes: dict[str, dict[str, float]] = {}
    bases = set()
    try:
        for symbol, _w in blend:
            rows, basis = prices.closes(
                symbol,
                (start - timedelta(days=GRACE_DAYS)).isoformat(),
                end.isoformat(),
            )
            closes[symbol] = {d: c for d, c in rows if c and c > 0}
            bases.add(basis)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("pm benchmark prices unavailable: %s", type(exc).__name__)
        return BenchSeries("unavailable", note="benchmark prices unavailable")
    missing = [s for s, c in closes.items() if not c]
    if missing:
        return BenchSeries("unknown", note=f"no prices for {len(missing)} tickers")
    status = "ok"
    first = start.isoformat()
    opening = [max((d for d in c if d <= first), default="") for c in closes.values()]
    if all(opening):
        base = max(opening)
    else:
        base = max(min(c) for c in closes.values())
        status = "partial"
    grid = sorted({d for c in closes.values() for d in c if d >= base})
    last = dict.fromkeys(closes, 0.0)
    for symbol, c in closes.items():
        last[symbol] = c[max(d for d in c if d <= base)]
    level, values = 100.0, [100.0]
    for day in grid[1:]:
        step = 0.0
        for symbol, weight in blend:
            now = closes[symbol].get(day, last[symbol])
            step += weight / 100 * (now / last[symbol] - 1)
            last[symbol] = now
        level *= 1 + step
        values.append(level)
    if (end - date.fromisoformat(grid[-1])).days > GRACE_DAYS:
        status = "partial"
    basis = "total return" if bases == {"total return"} else "price return"
    return BenchSeries(status, grid, values, basis)


# -- store reads --------------------------------------------------------------------
def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _number(raw: Any) -> float | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return float(str(raw).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _is_core(symbol: str) -> bool:
    text = (symbol or "").upper()
    return text.endswith("**") or text.rstrip("*") in CORE_SYMBOLS


def _valuation_dates(
    target: Any, start: date | None, as_of: date
) -> tuple[list[date], bool, dict[str, list[date]]]:
    """Snapshot dates of the period, whether its start is late (partial), and
    every account's own snapshot dates up to ``as_of``.
    """
    rows = target.query(
        f"SELECT DISTINCT account_name, snapshot_date FROM {POSITIONS_TABLE} "  # noqa: S608
        "WHERE snapshot_date <= %s",
        (f"{as_of.isoformat()} 23:59:59",),
    )
    own: dict[str, set[date]] = {}
    for account, raw in rows:
        if (d := _day(raw)) is not None:
            own.setdefault(str(account or ""), set()).add(d)
    snaps = {a: sorted(ds) for a, ds in own.items()}
    days = sorted({d for ds in snaps.values() for d in ds})
    if not days:
        return [], False, snaps
    late = False
    if start is None:
        first = days[0]
    else:
        before = [d for d in days if d <= start]
        if before and (start - before[-1]).days <= GRACE_DAYS:
            first = before[-1]
        else:
            after = [d for d in days if d > start]
            if not after:
                return [], True, snaps
            first, late = after[0], True
    picked = [d for d in days if d >= first]
    if len(picked) > MAX_VALUATIONS:  # keep the last snapshot of each month
        monthly = {(d.year, d.month): d for d in picked[1:]}
        picked = [picked[0]] + sorted(monthly.values())
    return picked, late, snaps


def _booking_day(snaps: list[date], grid: list[date], day: date) -> date | None:
    """Date a flow of one account counts on (None: no snapshot reflects it yet).

    The trade date when the valuation ending its sub-period (the first grid
    date on or after it) already reflects the flow, else the account's next
    snapshot on or after the trade date.
    """
    at = bisect_left(snaps, day)
    if at == len(snaps):
        return None
    fresh = snaps[at]
    ends = bisect_left(grid, day)
    return day if ends < len(grid) and fresh <= grid[ends] else fresh


@dataclass
class _Mapper:
    """Buckets of (account, symbol) pairs under the rollup's own assignment."""

    inputs: Inputs
    dim: str
    scope: str
    accounts: list[str]
    core: dict[str, set[str]]
    cache: dict[tuple[str, str], str | None] = field(default_factory=dict)

    def label(self, account: str) -> str:
        """Return the positions' label for an activity account (same account)."""
        for known in self.accounts:
            if known == account or match_account(account, [{"label": known}]):
                return known
        return account

    def bucket(self, account: str, symbol: str) -> str | None:
        """Return the pair's bucket, or None when the account is out of scope."""
        key = (account, symbol)
        if key not in self.cache:
            probe = Position(account, symbol, 0.0, 1, self.inputs.as_of)
            held, _out = assign(replace(self.inputs, positions=[probe]), self.scope)
            self.cache[key] = held[0].bucket(self.dim) if held else None
        return self.cache[key]

    def cash_bucket(self, account: str) -> str | None:
        """Bucket of the account's cash (its core position, else ``CASH``)."""
        cores = self.core.get(account, set())
        return self.bucket(
            account, next(iter(cores)) if len(cores) == 1 else CASH_SYMBOL
        )


@dataclass
class _Flows:
    by_group: dict[str, list[Flow]] = field(default_factory=dict)
    problems: dict[str, int] = field(default_factory=dict)  # account -> rows
    rows: int = 0

    def add(self, group: str | None, day: date, amount: float) -> None:
        if group is not None and amount:
            self.by_group.setdefault(group, []).append((day, amount))

    def flag(self, account: str) -> None:
        self.problems[account] = self.problems.get(account, 0) + 1


def _attribute(
    rows: list[tuple], mapper: _Mapper, snaps: dict[str, list[date]], grid: list[date]
) -> _Flows:
    """Flows per group, each booked when its account's value reflects it."""
    out = _Flows()
    for account, raw_day, action, symbol, amount in rows:
        traded = _day(raw_day)
        if traded is None:
            continue
        acct = mapper.label(str(account or ""))
        cash = mapper.cash_bucket(acct)
        if cash is None:
            continue  # account outside the scope
        amt = _number(amount)
        day = _booking_day(snaps.get(acct, []), grid, traded)
        if day is None:
            if amt:
                out.flag(acct)  # after the account's last snapshot: not valued
            continue
        if day <= grid[0]:
            continue  # already in the opening value
        out.rows += 1
        sym = str(symbol or "").strip().upper()
        security = bool(sym) and sym != CASH_SYMBOL and not _is_core(sym)
        act = str(action or "")
        if act in EXTERNAL_ACTIONS:
            if amt is None:
                out.flag(acct)  # e.g. an in-kind transfer without a value
            else:
                out.add(mapper.bucket(acct, sym) if security else cash, day, amt)
        elif act in TRADE_ACTIONS:
            if security and amt is None:
                out.flag(acct)
            elif security and amt is not None:
                own = mapper.bucket(acct, sym)
                if own != cash:
                    out.add(cash, day, amt)
                    out.add(own, day, -amt)
        elif act not in INTERNAL_ACTIONS and amt:
            out.flag(acct)  # unrecognized action that moved money
    return out


# -- returns per group ----------------------------------------------------------------
@dataclass
class _Run:  # pylint: disable=too-many-instance-attributes
    """Everything one request computed (shared by both views)."""

    as_of: date
    period: str
    dim: str
    dates: list[date]
    late: bool
    status: str  # "ok" or "unavailable"
    base: Inputs | None = None
    values: dict[str, list[float | None]] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    flows: _Flows = field(default_factory=_Flows)
    coverage: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.order = self.order or [TOTAL]


def _group_values(result: Rollup) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for g in result.all_groups():
        out[g.name] = g.value if not g.unknown_values else None
    unknown = any(h.value is None for h in result.holdings)
    out[TOTAL] = None if unknown else (result.total_value or 0.0)
    return out


def _coverage(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    accounts: set[str],
    spans: dict[str, date] | None,
    flows: _Flows,
    first: date,
    mapper: _Mapper,
) -> str:
    if spans is None:
        return "unavailable"
    covered = {}
    for acct in accounts:
        starts = [d for a, d in spans.items() if mapper.label(a) == acct]
        covered[acct] = min(starts) if starts else None
    if not accounts or all(v is None for v in covered.values()):
        return "flows not imported"
    late = any(
        v is None or (v - first).days > FLOW_GRACE_DAYS for v in covered.values()
    )
    return "partial" if late or any(a in flows.problems for a in accounts) else "full"


def _run(  # pylint: disable=too-many-locals
    target: Any, params: dict[str, str]
) -> _Run:
    as_of = _as_of(params.get("as_of", ""))
    period = (params.get("period") or DEFAULT_PERIOD).strip().lower()
    start = period_start(period, as_of)
    dim = check_dimension(params.get("group_by", ""))
    scope = check_scope(params.get("account_scope", ""))
    base = load(
        target, as_of=as_of.isoformat(), household_id=params.get("household_id", "")
    )
    run = _Run(as_of, period, dim, [], False, base.store_status, base)
    if base.store_status != "ok":
        return run
    try:
        run.dates, run.late, snaps = _valuation_dates(target, start, as_of)
        snapshots = [read_positions(target, day.isoformat()) for day in run.dates]
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("pm returns store unavailable: %s", type(exc).__name__)
        run.status, run.dates = "unavailable", []
        return run
    rollups: list[Rollup] = []
    positions: list[Position] = []
    for day, (snap_as_of, held) in zip(run.dates, snapshots):
        positions += held
        inputs = replace(
            base,
            as_of=day.isoformat(),
            positions=held,
            positions_as_of=snap_as_of,
            notes=[],
        )
        rollups.append(build(inputs, dim, scope))
    names: list[str] = [TOTAL]
    for result in reversed(rollups):
        names += [g.name for g in result.all_groups() if g.name not in names]
    run.order = names
    per_day = [_group_values(r) for r in rollups]
    for name in names:
        present = any(name in v for v in per_day)
        run.values[name] = [v.get(name, 0.0 if present else None) for v in per_day]
    core: dict[str, set[str]] = {}
    for pos in positions:
        if _is_core(pos.symbol):
            core.setdefault(pos.account, set()).add(pos.symbol)
    accounts = sorted({p.account for p in positions})
    mapper = _Mapper(replace(base, positions=[]), dim, scope, accounts, core)
    if not run.dates:
        return run
    # Flows after an account's opening snapshot (it may predate the period's
    # first valuation) are not in its opening value.
    opening = [
        max(d for d in ds if d <= run.dates[0])
        for ds in snaps.values()
        if ds and ds[0] <= run.dates[0]
    ]
    since = min(opening, default=run.dates[0])
    spans: dict[str, date] | None
    try:
        rows = target.query(
            "SELECT account_name, trade_date, action, symbol, amount "  # noqa: S608
            f"FROM {ACTIVITY_TABLE} WHERE trade_date > %s AND trade_date <= %s",
            (since.isoformat(), run.dates[-1].isoformat()),
        )
        span_rows = target.query(
            f"SELECT account_name, MIN(trade_date) FROM {ACTIVITY_TABLE} "  # noqa: S608
            "WHERE trade_date <= %s GROUP BY account_name",
            (run.dates[-1].isoformat(),),
        )
        spans = {str(a): d for a, raw in span_rows if (d := _day(raw)) is not None}
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("pm returns activity unavailable: %s", type(exc).__name__)
        rows, spans = [], None
    run.flows = _attribute(list(rows), mapper, snaps, run.dates)
    in_scope = {a for a in accounts if mapper.cash_bucket(a) is not None}
    members: dict[str, set[str]] = {name: set() for name in names}
    for result in rollups:
        for h in result.holdings:
            raw = next(
                (a for a in accounts if a == h.account or rollup_mask(a) == h.account),
                h.account,
            )
            members.setdefault(h.bucket(dim), set()).add(raw)
    members[TOTAL] = in_scope
    for name in names:
        run.coverage[name] = _coverage(
            members.get(name, set()) & in_scope, spans, run.flows, run.dates[0], mapper
        )
    return run


def _as_of(value: str) -> date:
    text = (value or "").strip()
    return date.fromisoformat(text[:10]) if text else datetime.now(timezone.utc).date()


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 10)


def _blend_for(
    run: _Run, name: str, requested: list[tuple[str, float]] | None
) -> tuple[list[tuple[str, float]], str]:
    if requested:
        return requested, "request"
    entries = (run.base.config if run.base else {}).get("benchmark", [])
    own = [
        e for e in entries if e.get("dimension") == run.dim and e.get("bucket") == name
    ]
    house = [e for e in entries if not e.get("dimension")]
    chosen = own if name != TOTAL and own else house
    if chosen:
        return [(e["symbol"], float(e["weight_pct"])) for e in chosen], "config"
    return list(DEFAULT_BLEND), "default"


def _group_flows(run: _Run, name: str) -> list[Flow]:
    if name == TOTAL:
        return [f for flows in run.flows.by_group.values() for f in flows]
    return run.flows.by_group.get(name, [])


def _row(  # pylint: disable=too-many-locals
    run: _Run, name: str, bench: BenchSeries, blend: tuple[list, str]
) -> dict[str, Any]:
    points = list(zip(run.dates, run.values.get(name, [])))
    flows = _group_flows(run, name)
    index, twr_status = twr_index(points, flows)
    coverage = run.coverage.get(name, "flows not imported")
    twr = index[-1] - 1 if index and index[-1] is not None and len(points) > 1 else None
    period_mwr, annual = (None, None)
    if points and coverage not in ("flows not imported", "unavailable"):
        period_mwr, annual = mwr(points[0], points[-1], flows)
    if run.status != "ok":
        status = "unavailable"
    elif twr is None or twr_status != "ok":
        status = "unknown"
    elif run.late or coverage != "full" or bench.status == "partial":
        status = "partial"
    else:
        status = "ok"
    bench_return = _round(bench.total_return)
    twr = _round(twr)
    in_window = [a for d, a in flows if points and points[0][0] < d <= points[-1][0]]
    return {
        "group": mask_label(name),
        "period": run.period,
        "twr": twr,
        "mwr": _round(period_mwr),
        "mwr_annualized": _round(annual),
        "benchmark": blend_label(blend[0]),
        "benchmark_source": blend[1],
        "benchmark_return": bench_return,
        "benchmark_status": bench.status,
        "benchmark_basis": bench.basis,
        "excess": (
            _round(twr - bench_return)
            if twr is not None and bench_return is not None
            else None
        ),
        "start_value": points[0][1] if points else None,
        "end_value": points[-1][1] if points else None,
        "net_flows": round(sum(in_window), 2) if points else None,
        "measured_from": points[0][0].isoformat() if points else None,
        "measured_to": points[-1][0].isoformat() if points else None,
        "flow_coverage": coverage,
        "status": status,
        "config_version": run.base.config_version if run.base else None,
    }


def _benchmarks(
    run: _Run, prices: PriceSource | None, requested: list | None
) -> tuple[dict[str, BenchSeries], dict[str, tuple[list, str]]]:
    series: dict[tuple, BenchSeries] = {}
    blends = {name: _blend_for(run, name, requested) for name in run.order}
    out: dict[str, BenchSeries] = {}
    for name, (blend, _source) in blends.items():
        key = tuple(blend)
        if key not in series:
            series[key] = (
                blend_index(prices, blend, run.dates[0], run.dates[-1])
                if len(run.dates) > 1
                else BenchSeries("unknown", note="no period to measure")
            )
        out[name] = series[key]
    return out, blends


def returns_rows(
    target: Any, params: dict[str, str], prices: PriceSource | None = None
) -> list[dict[str, Any]]:
    """Build the ``returns`` table (see the module docstring)."""
    requested = (
        parse_blend(params["blend"]) if params.get("blend", "").strip() else None
    )
    run = _run(target, params)
    benches, blends = _benchmarks(run, prices, requested)
    rows = [_row(run, name, benches[name], blends[name]) for name in run.order]
    LOG.info(
        "pm returns %s/%s: %d groups, %d valuations, %d activity rows, %d flagged",
        run.dim,
        run.period,
        len(rows),
        len(run.dates),
        run.flows.rows,
        sum(run.flows.problems.values()),
    )
    return rows


def benchmark_figure(
    target: Any, params: dict[str, str], prices: PriceSource | None = None
) -> dict[str, Any]:
    """Build the ``benchmark`` chart: growth of 100, managed vs the blend."""
    requested = (
        parse_blend(params["blend"]) if params.get("blend", "").strip() else None
    )
    run = _run(target, params)
    wanted = (params.get("bucket") or "").strip()
    name = next(
        (n for n in run.order if wanted and wanted in (n, mask_label(n))), TOTAL
    )
    blend = _blend_for(run, name, requested)
    if len(run.dates) > 1:
        bench = blend_index(prices, blend[0], run.dates[0], run.dates[-1])
    else:
        bench = BenchSeries("unknown", note="no period to measure")
    points = list(zip(run.dates, run.values.get(name, [])))
    index, _status = twr_index(points, _group_flows(run, name))
    row = _row(run, name, bench, blend)
    label = mask_label(name) or TOTAL
    traces = [
        {
            "type": "scatter",
            "mode": "lines+markers",
            "name": label,
            "x": [d.isoformat() for d in run.dates],
            "y": [None if v is None else round(100 * v, 6) for v in index],
        },
        {
            "type": "scatter",
            "mode": "lines",
            "name": bench.label(blend[0]),
            "x": bench.dates,
            "y": [round(v, 6) for v in bench.values],
        },
    ]
    title = (
        f"Growth of 100 · {label} vs {bench.label(blend[0])} [{blend[1]}] · "
        f"{row['measured_from'] or 'no valuations'} → {row['measured_to'] or '-'} · "
        f"managed {row['status']} · benchmark {bench.status}"
    )
    LOG.info(
        "pm benchmark %s/%s: %d valuations, %d benchmark points",
        run.dim,
        run.period,
        len(run.dates),
        len(bench.values),
    )
    return {
        "data": traces,
        "layout": {"title": {"text": title}, "yaxis": {"title": "Index (start = 100)"}},
    }


def render(
    target: Any, view: str, params: dict[str, str], prices: PriceSource | None = None
) -> Any:
    """Output of one view. KeyError: unknown view; ValueError: bad params."""
    if view not in VIEWS:
        raise KeyError(view)
    source = prices if prices is not None else prices_from_env()
    if view == "returns":
        return returns_rows(target, params, source)
    return benchmark_figure(target, params, source)
