# pylint: disable=too-many-lines
"""Tier-1 cached intraday historical bars fetcher (fmp-day-trading PRD §5.2).

Gap-detection caching over the FMP /stable/historical-chart/{interval}
endpoint. Mirrors equity_historical.py's shape but with:

  * `interval_type` in the cache key (not just `date`)
  * `ts` is a DATETIME(0) bar-start (not a `date`)
  * Same-session tail-invalidation: the most recent bar of the current
    trading session is marked is_valid=FALSE after serving so the next
    call forces re-fetch. The 10:00-10:05 bar isn't finalized at 10:03;
    treating it as complete would leak an incomplete bar to consumers.

The tier-1 upgrade replaces the tier-2 passthrough registered in Phase 0
(see openbb_fmp_cached/__init__.py fetcher_mapping — the entry
"EquityIntradayHistorical" now resolves to THIS class instead of the
create_fallback_fetcher_class-wrapped tier-2 version).
"""

# pylint: disable=logging-fstring-interpolation,import-outside-toplevel,unused-argument

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars
import pandas as pd
from openbb_core.app.model.abstract.error import OpenBBError
from openbb_core.provider.abstract.fetcher import Fetcher
from openbb_fmp.models.equity_intraday_historical import (
    FMPEquityIntradayHistoricalData,
    FMPEquityIntradayHistoricalFetcher,
    FMPEquityIntradayHistoricalQueryParams,
)
from openbb_fmp.utils.definitions import AvailableExchanges

from openbb_fmp_cached.utils.database import execute_many, execute_query, init_database
from openbb_fmp_cached.utils.intraday_utc import (
    _UPSERT_SQL,
    _UPSERT_SQL_UTC,
    _is_nonexistent,
    _parse_ts,
    _to_bars,
    _ts_utc_read_state,
    _ts_utc_state,
    _utc_keys,
    _utc_sort_key,
    logger as _utc_logger,
)
from openbb_fmp_cached.utils.session_calendar import (
    classify_symbol,
    forex_is_closed,
    forex_is_thin_day,
    forex_last_open_bar_start,
    forex_next_open,
    gap_tolerances,
    is_24h_symbol,
    is_sparse_symbol,
)

logger = logging.getLogger(__name__)
_NON_US_SUFFIXES = tuple(
    sorted(
        {
            str(exchange["symbol_suffix"]).upper()
            for exchange in AvailableExchanges.values()
            if exchange.get("symbol_suffix")
        },
        key=len,
        reverse=True,
    )
)


# Public convenience — matches the alias types shipped by the raw fmp fetcher
# so router bindings can reference the cached class interchangeably.
class FMPCachedEquityIntradayHistoricalQueryParams(
    FMPEquityIntradayHistoricalQueryParams
):
    """Cached intraday-bars query params (no additional fields)."""


class FMPCachedEquityIntradayHistoricalData(FMPEquityIntradayHistoricalData):
    """Cached intraday-bars data row (no additional fields)."""


class FMPCachedEquityIntradayHistoricalFetcher(
    Fetcher[
        FMPCachedEquityIntradayHistoricalQueryParams,
        list[FMPCachedEquityIntradayHistoricalData],
    ]
):
    """Tier-1 gap-detection cached intraday bars fetcher."""

    @staticmethod
    def transform_query(
        params: dict[str, Any],
    ) -> FMPCachedEquityIntradayHistoricalQueryParams:
        """Validate cached intraday query parameters."""
        query = FMPCachedEquityIntradayHistoricalQueryParams(**params)
        for name in ("start_date", "end_date"):
            raw = params.get(name)
            object.__setattr__(
                query,
                f"_{name}_date_only",
                isinstance(raw, date)
                and not isinstance(raw, datetime)
                or isinstance(raw, str)
                and len(raw.strip()) == 10,
            )
        return query

    @staticmethod
    async def aextract_data(
        query: FMPCachedEquityIntradayHistoricalQueryParams,
        credentials: dict[str, str] | None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Serve intraday bars from MySQL cache; fetch only missing ranges from FMP."""
        # Credential translation: fmp_cached_api_key -> fmp_api_key.
        fmp_credentials = _translate_credentials(credentials)
        normalized_query = FMPCachedEquityIntradayHistoricalQueryParams(
            symbol=query.symbol,
            interval=query.interval,
            start_date=_local_naive(query.start_date),
            end_date=_local_naive(query.end_date),
            extended_hours=query.extended_hours,
        )
        for name in ("start_date", "end_date"):
            object.__setattr__(
                normalized_query,
                f"_{name}_date_only",
                getattr(query, f"_{name}_date_only", False),
            )
        query = normalized_query

        symbol_text = str(query.symbol)
        symbols = [
            symbol.strip().upper()
            for symbol in symbol_text.split(",")
            if symbol.strip()
        ]
        unsupported = [
            symbol for symbol in symbols if symbol.endswith(_NON_US_SUFFIXES)
        ]
        if unsupported:
            raise OpenBBError(
                "Cached intraday sessions currently support US-listed "
                f"symbols only; use provider=fmp for {unsupported}."
            )

        # DB init; fall back to raw fmp on any DB failure (Phase 0 tier-2 posture).
        try:
            init_database()
        except Exception as exc:
            logger.warning(f"Cache DB init failed, falling back to direct FMP: {exc}")
            fresh = await FMPEquityIntradayHistoricalFetcher.aextract_data(
                query, fmp_credentials, **kwargs
            )
            return _filter_fresh_rows(fresh, query)

        # Multi-symbol fanout — one gap-analysis + optional fetch per symbol.
        all_rows: list[dict[str, Any]] = []
        for symbol in symbols:
            single_query = FMPCachedEquityIntradayHistoricalQueryParams(
                symbol=symbol,
                interval=query.interval,
                start_date=query.start_date,
                end_date=query.end_date,
                extended_hours=query.extended_hours,
            )
            for name in ("start_date", "end_date"):
                object.__setattr__(
                    single_query,
                    f"_{name}_date_only",
                    getattr(query, f"_{name}_date_only", False),
                )
            try:
                cached_rows, has_gap, tail_from = _analyze_intraday_cache_detail(
                    single_query
                )
            except Exception as exc:
                logger.warning(
                    f"Intraday cache analysis failed for {symbol}: {exc}; "
                    "falling back to direct FMP fetch"
                )
                fallback = await FMPEquityIntradayHistoricalFetcher.aextract_data(
                    single_query, fmp_credentials, **kwargs
                )
                if fallback:
                    _safe_upsert_intraday_rows(symbol, query.interval, fallback)
                all_rows.extend(_filter_fresh_rows(fallback, single_query))
                continue

            if has_gap:
                logger.info(
                    f"Cache MISS/PARTIAL for {symbol} intraday ({query.interval}); "
                    f"fetching from FMP"
                )
                fetch_query = single_query
                if tail_from is not None:
                    # Only the unfinished/missing tail is wrong: refetch from
                    # the last valid bar instead of the whole window.
                    fetch_query = _narrow_query(single_query, tail_from)
                    logger.info(
                        f"Tail-only refetch for {symbol} from {tail_from} "
                        f"({query.interval})"
                    )
                fresh = await FMPEquityIntradayHistoricalFetcher.aextract_data(
                    fetch_query, fmp_credentials, **kwargs
                )
                if (
                    tail_from is not None
                    and is_sparse_symbol(symbol)
                    # FMP returns whole days: only bars inside the window count
                    and not any(
                        (_row_ts(row) or tail_from) > tail_from
                        for row in _filter_fresh_rows(fresh or [], fetch_query)
                    )
                ):
                    _note_no_new_bars(symbol, query.interval, tail_from, _ny_now())
                if (
                    fresh
                    and tail_from is not None
                    and is_24h_symbol(symbol)
                    and not is_sparse_symbol(symbol)
                ):
                    _confirm_end_hole(
                        symbol, single_query, cached_rows, fresh, tail_from, _ny_now()
                    )
                if fresh and tail_from is None and is_24h_symbol(symbol):
                    _confirm_holes(
                        symbol, single_query, fetch_query, cached_rows, fresh, _ny_now()
                    )
                persisted = False
                if fresh:
                    persisted = _safe_upsert_intraday_rows(
                        symbol,
                        query.interval,
                        fresh,
                    )
                if query.start_date is None or query.end_date is None:
                    cached_rows = _filter_fresh_rows(fresh, single_query)
                elif persisted:
                    # Re-read now-complete range from cache so
                    # tail-invalidation applies consistently to fresh writes.
                    cached_rows, _ = _analyze_intraday_cache(single_query)
                elif tail_from is not None:
                    cached_rows = _merge_tail(
                        cached_rows, _filter_fresh_rows(fresh, fetch_query)
                    )
                else:
                    cached_rows = _filter_fresh_rows(fresh, single_query)
            else:
                logger.info(
                    f"Cache HIT for {symbol} intraday ({query.interval}): "
                    f"{len(cached_rows)} rows"
                )

            # Correctness: same-session tail bar may still be extending.
            _invalidate_same_session_tail(symbol, query.interval, cached_rows)
            all_rows.extend(cached_rows)

        return all_rows

    @staticmethod
    def transform_data(
        query: FMPCachedEquityIntradayHistoricalQueryParams,
        data: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[FMPCachedEquityIntradayHistoricalData]:
        """Validate raw dicts into typed intraday-bar rows."""
        return [FMPCachedEquityIntradayHistoricalData.model_validate(d) for d in data]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _translate_credentials(
    credentials: dict[str, Any] | None,
) -> dict[str, str] | None:
    """Translate fmp_cached_api_key -> fmp_api_key for the raw fmp fetcher.

    Mirrors the pattern in equity_historical.py; also falls through to the
    UserService when no explicit credentials were passed.
    """
    if credentials and "fmp_cached_api_key" in credentials:
        raw = credentials["fmp_cached_api_key"]
        # Handle SecretStr transparently.
        key_val = (
            raw.get_secret_value() if hasattr(raw, "get_secret_value") else str(raw)
        )
        return {"fmp_api_key": key_val}
    if credentials and "fmp_api_key" in credentials:
        return credentials
    # Neither present; try UserService.
    try:
        from openbb_core.app.service.user_service import UserService

        settings = UserService().default_user_settings
        for attr in ("fmp_cached_api_key", "fmp_api_key"):
            key = getattr(settings.credentials, attr, None)
            if key:
                val = (
                    key.get_secret_value()
                    if hasattr(key, "get_secret_value")
                    else str(key)
                )
                return {"fmp_api_key": val}
    except Exception as exc:
        logger.debug(f"UserService credential lookup skipped: {exc}")
    return credentials


def _analyze_intraday_cache(
    query: FMPCachedEquityIntradayHistoricalQueryParams,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return (cached_rows, has_gap); see ``_analyze_intraday_cache_detail``."""
    cached, has_gap, _ = _analyze_intraday_cache_detail(query, now=now)
    return cached, has_gap


def _narrow_query(
    query: FMPCachedEquityIntradayHistoricalQueryParams, start: datetime
) -> FMPCachedEquityIntradayHistoricalQueryParams:
    narrowed = FMPCachedEquityIntradayHistoricalQueryParams(
        symbol=query.symbol,
        interval=query.interval,
        start_date=start,
        end_date=query.end_date,
        extended_hours=query.extended_hours,
    )
    object.__setattr__(narrowed, "_start_date_date_only", False)
    object.__setattr__(
        narrowed,
        "_end_date_date_only",
        getattr(query, "_end_date_date_only", False),
    )
    return narrowed


def _row_ts(row: dict[str, Any]) -> datetime | None:
    value = row.get("date") or row.get("ts")
    if isinstance(value, str):
        value = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    return value if isinstance(value, datetime) else None


def _merge_tail(
    cached: list[dict[str, Any]], tail: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Merge cached valid bars with the refetched tail (tail wins on a shared bar).

    Bars are keyed on their UTC instant, so both fall-back hours survive.
    """
    merged: dict[datetime, dict[str, Any]] = {}
    for rows in (cached, tail):
        stamped = [(row, _row_ts(row)) for row in rows]
        valid = [(row, ts) for row, ts in stamped if ts is not None]
        keys = _utc_keys([ts for _, ts in valid])
        merged.update({key: row for (row, _), key in zip(valid, keys)})
    return [merged[key] for key in sorted(merged)]


def _tail_start(
    cached: list[dict[str, Any]],
    invalid_ts: list[datetime],
    head_is_clean: Callable[[datetime], bool],
) -> datetime | None:
    """Return where to refetch when only the tail is wrong, else ``None``.

    Requires every invalid row to lie after the last valid bar and the valid
    rows up to that bar to have no start, interior or session problem.
    """
    last_valid = cached[-1]["date"]
    if any(ts <= last_valid for ts in invalid_ts):
        return None
    return last_valid if head_is_clean(last_valid) else None


def _analyze_intraday_cache_detail(
    query: FMPCachedEquityIntradayHistoricalQueryParams,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool, datetime | None]:
    """Return (cached_rows, has_gap, tail_from).

    ``tail_from`` is set when the only problem is an invalid/unfinished tail
    or a tail shortfall: the caller may refetch from that timestamp instead
    of the whole window. Any start or interior problem leaves it ``None``.

    Simple gap detection: any-gap-in-range triggers a refetch of the full
    range from FMP. Intraday bar counts are impractical to enumerate ahead
    of time (holidays, half-days, mid-session halts) — the equity_historical
    pattern uses the same "refetch full range on any gap" heuristic for
    non-daily intervals.

    Crypto (24x7) and forex (24x5) symbols are checked against a continuous
    bar grid instead of NYSE sessions (#1304). ``now`` only bounds that
    check so bars that cannot exist yet are not demanded.
    """
    start = _local_naive(query.start_date)
    end = _local_naive(query.end_date)
    if start is None or end is None:
        # No range constraint — treat as cache miss so we fetch fresh.
        return [], True, None
    end_date_only = getattr(query, "_end_date_date_only", False)
    start_date_only = getattr(query, "_start_date_date_only", False)
    end_exclusive = (
        end + timedelta(days=1) if end_date_only else end + timedelta(seconds=1)
    )
    state = _ts_utc_read_state()
    rows = _read_cached_rows(
        str(query.symbol),
        query.interval,
        start,
        end_exclusive,
        # 24h assets have no regular/extended split; legacy rows may
        # carry is_extended=TRUE from before they were exempted.
        bool(query.extended_hours or is_24h_symbol(query.symbol)),
        state=state,
    )
    if not rows:
        return [], True, None

    cached = _to_bars([row for row in rows if row["is_valid"]])
    invalid_ts: list[datetime] = [row["ts"] for row in rows if not row["is_valid"]]
    has_invalid = bool(invalid_ts)
    if not cached:
        return [], True, None
    interval_delta = _interval_delta(query.interval)
    requested_last = end_exclusive - timedelta(seconds=1)
    if is_24h_symbol(query.symbol):
        symbol = str(query.symbol)
        clock = now or _ny_now()

        def continuous_gap(
            end_ts: datetime, at: datetime, check_end_edge: bool = True
        ) -> bool:
            return _has_continuous_gap(
                cached,
                start=start,
                end=end_ts,
                delta=interval_delta,
                symbol=symbol,
                now=at,
                check_end_edge=check_end_edge,
                utc=state == "utc",
            )

        accepted = (
            not has_invalid
            and is_sparse_symbol(symbol)
            and _end_edge_accepted(symbol, query.interval, cached[-1]["date"], clock)
        )
        if not (has_invalid or continuous_gap(requested_last, clock, not accepted)):
            return cached, False, None
        tail_from = _tail_start(
            cached, invalid_ts, lambda last: not continuous_gap(last, last)
        )
        return cached, True, tail_from

    first_ts = cached[0]["date"]
    expected_start = _align_session_bound(
        start,
        interval_delta,
        query.extended_hours,
        ceiling=True,
    )
    missing_start = not start_date_only and first_ts > expected_start
    has_interior_gap = any(
        current["date"].date() == following["date"].date()
        and following["date"] - current["date"] > interval_delta
        for current, following in zip(cached, cached[1:])
    )

    def edge_or_session_gap(end_ts: datetime, requested_end: datetime, end_only: bool):
        """Return True when the tail or a session boundary is incomplete."""
        expected_end = _align_session_bound(
            end_ts, interval_delta, query.extended_hours, ceiling=False
        )
        missing_end = not end_only and cached[-1]["date"] < expected_end
        return missing_end or _has_session_gap(
            cached,
            start,
            requested_end,
            query.interval,
            query.extended_hours,
        )

    head_bad = missing_start or has_interior_gap
    if not (
        has_invalid
        or head_bad
        or edge_or_session_gap(end, requested_last, end_date_only)
    ):
        return cached, False, None
    if head_bad:
        return cached, True, None
    tail_from = _tail_start(
        cached,
        invalid_ts,
        lambda last: not edge_or_session_gap(last, last, False),
    )
    return cached, True, tail_from


def _upsert_intraday_rows(
    symbol: str,
    interval: str,
    rows: list[dict[str, Any]],
) -> None:
    """UPSERT fresh FMP rows into equity_intraday_historical.

    FMP returns rows keyed by ``date`` (bar-start datetime string) — we
    normalize to our ``ts`` column. ``ON DUPLICATE KEY UPDATE`` covers
    the tail-bar refresh case: same (symbol, interval_type, ts) rewrites
    the OHLCV values and flips is_valid back to TRUE.
    """
    if not rows:
        return
    stamps = [_parse_ts(r.get("date") or r.get("ts")) for r in rows]
    state = _ts_utc_state()
    if state != "utc":
        _warn_fallback_collisions(symbol, interval, stamps)
    else:
        # A spring-forward 02:xx bar does not exist in New York time; its
        # UTC key would equal the 03:xx bar's and overwrite it (#1386).
        skipped = [
            ts for ts in stamps if isinstance(ts, datetime) and _is_nonexistent(ts)
        ]
        if skipped:
            _utc_logger.warning(
                "skipping %d non-existent New York bar(s) for %s %s: %s",
                len(skipped),
                symbol,
                interval,
                ", ".join(str(ts) for ts in skipped),
            )
            kept = [
                i
                for i, ts in enumerate(stamps)
                if not (isinstance(ts, datetime) and _is_nonexistent(ts))
            ]
            rows = [rows[i] for i in kept]
            stamps = [stamps[i] for i in kept]
            if not rows:
                return
    utc_column = state != "old"
    sql = _UPSERT_SQL_UTC if utc_column else _UPSERT_SQL
    utc_by_index: dict[int, datetime] = {}
    if utc_column:
        dated = [i for i, ts in enumerate(stamps) if isinstance(ts, datetime)]
        utc_by_index = dict(zip(dated, _utc_keys([stamps[i] for i in dated])))
    params_list = []
    for i, (r, ts) in enumerate(zip(rows, stamps)):
        is_extended = _is_extended_row(r, ts=ts, symbol=symbol)
        params: tuple = (
            symbol,
            interval,
            ts,
            r.get("open"),
            r.get("high"),
            r.get("low"),
            r.get("close"),
            r.get("volume"),
            bool(is_extended),
        )
        if utc_column:
            params += (utc_by_index.get(i),)
        params_list.append(params)
    execute_many(sql, params_list)


def _read_cached_rows(
    symbol: str,
    interval: str,
    start: datetime,
    end_exclusive: datetime,
    include_extended: bool,
    *,
    state: str | None = None,
) -> list[dict[str, Any]]:
    """Read cached rows in ``[start, end_exclusive)``, ordered by UTC instant."""
    state = state or _ts_utc_read_state()
    sql = """
    SELECT symbol, interval_type, ts,
           open_price, high_price, low_price, close_price, volume,
           is_extended, is_valid
    FROM equity_intraday_historical
    WHERE symbol = %s
      AND interval_type = %s
      AND ts >= %s
      AND ts < %s
      AND (%s = TRUE OR is_extended = FALSE)
    ORDER BY ts ASC
    """
    if state != "old":
        sql = sql.replace("is_valid\n", "is_valid, ts_utc\n", 1)
    rows = list(
        execute_query(sql, (symbol, interval, start, end_exclusive, include_extended))
        or []
    )
    if all(isinstance(row.get("ts"), datetime) for row in rows):
        rows.sort(key=_utc_sort_key)
    return rows


def _warn_fallback_collisions(
    symbol: str, interval: str, stamps: list[datetime]
) -> None:
    """Log bars that the naive ``ts`` key will overwrite on fall-back night.

    Until the UTC key migration (#1386) is applied, two distinct bars that
    share a naive New York ``ts`` collide on the unique key and only the
    last one written survives.
    """
    valid = [ts for ts in stamps if isinstance(ts, datetime)]
    lost = len(valid) - len(set(valid))
    if lost and len(set(_utc_keys(valid))) > len(set(valid)):
        logger.warning(
            "DST fall-back: %d bar(s) for %s %s share a New York wall-clock "
            "time with another bar and will be overwritten (#1386).",
            lost,
            symbol,
            interval,
        )


def _safe_upsert_intraday_rows(
    symbol: str,
    interval: str,
    rows: list[dict[str, Any]],
) -> bool:
    try:
        _upsert_intraday_rows(symbol, interval, rows)
    except Exception as exc:
        logger.warning("Intraday cache write failed for %s: %s", symbol, exc)
        return False
    return True


def _is_extended_row(
    row: dict[str, Any],
    *,
    ts: datetime | None = None,
    symbol: str | None = None,
) -> bool:
    if is_24h_symbol(row.get("symbol") or symbol):
        return False  # 24h assets have no regular/extended session split
    explicit = row.get("is_extended")
    if explicit is not None:
        return bool(explicit)
    value = ts or row.get("date") or row.get("ts")
    if isinstance(value, str):
        value = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    if not isinstance(value, datetime):
        return False
    market_open, market_close = _us_session_bounds(value.date())
    return value.time() < market_open or value.time() >= market_close


def _filter_fresh_rows(
    rows: list[dict[str, Any]],
    query: FMPCachedEquityIntradayHistoricalQueryParams,
) -> list[dict[str, Any]]:
    filtered = (
        rows
        if query.extended_hours
        else [
            row for row in rows if not _is_extended_row(row, symbol=str(query.symbol))
        ]
    )
    start = _local_naive(query.start_date)
    end = _local_naive(query.end_date)
    end_date_only = getattr(query, "_end_date_date_only", False)
    end_exclusive = (
        end + timedelta(days=1)
        if end is not None and end_date_only
        else end + timedelta(seconds=1) if end is not None else None
    )
    result = []
    for row in filtered:
        value = row.get("date") or row.get("ts")
        if isinstance(value, str):
            value = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        if not isinstance(value, datetime):
            continue
        if start is not None and value < start:
            continue
        if end_exclusive is not None and value >= end_exclusive:
            continue
        result.append(row)
    result.sort(
        key=lambda row: (
            str(row.get("symbol", "")),
            str(row.get("date") or row.get("ts") or ""),
        )
    )
    return result


def _interval_delta(interval: str) -> timedelta:
    value = interval.lower()
    if value.endswith("min"):
        return timedelta(minutes=int(value.removesuffix("min")))
    if value.endswith("hour"):
        return timedelta(hours=int(value.removesuffix("hour")))
    return timedelta(days=1)


def _align_session_bound(
    value: datetime,
    interval: timedelta,
    extended_hours: bool,
    *,
    ceiling: bool,
) -> datetime:
    market_open, _ = _us_session_bounds(value.date())
    origin_time = time(4) if extended_hours else market_open
    origin = datetime.combine(value.date(), origin_time)
    elapsed = value - origin
    steps, remainder = divmod(elapsed, interval)
    if ceiling and remainder:
        steps += 1
    return origin + steps * interval


def _floor_to_grid(value: datetime, delta: timedelta) -> datetime:
    midnight = datetime.combine(value.date(), time())
    return midnight + ((value - midnight) // delta) * delta


_NEW_YORK = ZoneInfo("America/New_York")

# A window that ended this long ago can no longer change.
_HISTORICAL_WINDOW_AGE = timedelta(days=1)

# (symbol, interval) -> (last cached bar, until): a refetch for that tail
# returned nothing newer, so a sparse symbol with no recent trades is accepted
# as current until the next interval boundary instead of refetching forever.
_NO_NEW_BARS: dict[tuple[str, str], tuple[datetime, datetime]] = {}


def _ny_now() -> datetime:
    return datetime.now(_NEW_YORK).replace(tzinfo=None)


def _note_no_new_bars(
    symbol: str, interval: str, last_bar: datetime, now: datetime
) -> None:
    delta = _interval_delta(interval)
    _NO_NEW_BARS[(symbol.upper(), interval)] = (
        last_bar,
        _floor_to_grid(now, delta) + delta,
    )


def _end_edge_accepted(
    symbol: str, interval: str, last_bar: datetime, now: datetime
) -> bool:
    memo = _NO_NEW_BARS.get((symbol.upper(), interval))
    return bool(memo and memo[0] == last_bar and now < memo[1])


# --------------------------------------------------------------------------
# Confirmed holes (#1413)
# --------------------------------------------------------------------------

Hole = tuple[datetime, datetime]  # bars are missing strictly between the two

# A hole confirmed empty is re-checked after this long once it lies more
# than _HISTORICAL_WINDOW_AGE in the past (FMP rarely backfills old bars) ...
_HISTORICAL_HOLE_RECHECK = timedelta(days=7)
# ... and after this long (at least one interval) while it is recent.
_RECENT_HOLE_RECHECK = timedelta(minutes=15)
_MAX_CONFIRMED_HOLES = 4096

# (symbol, interval delta) -> {hole: re-check after}. A refetch that covered
# a hole, returned bars on both sides of it and none inside it shows FMP has
# no bars there, so the hole is not requested again until it expires.
_CONFIRMED_HOLES: dict[tuple[str, timedelta], dict[Hole, datetime]] = {}


def _is_confirmed(symbol: str, delta: timedelta, hole: Hole, now: datetime) -> bool:
    """Return True when an unexpired confirmed hole covers ``hole``."""
    entries = _CONFIRMED_HOLES.get((symbol.upper(), delta), {})
    return any(
        lo <= hole[0] and hole[1] <= hi and now < until
        for (lo, hi), until in entries.items()
    )


def _evict_expired_holes(now: datetime) -> None:
    for key in list(_CONFIRMED_HOLES):
        live = {h: u for h, u in _CONFIRMED_HOLES[key].items() if now < u}
        if live:
            _CONFIRMED_HOLES[key] = live
        else:
            del _CONFIRMED_HOLES[key]


def _remember_hole(symbol: str, interval: str, hole: Hole, until: datetime) -> None:
    """Record a confirmed hole; the memo stays bounded."""
    key = (symbol.upper(), _interval_delta(interval))
    _CONFIRMED_HOLES.setdefault(key, {})[hole] = until
    excess = sum(len(v) for v in _CONFIRMED_HOLES.values()) - _MAX_CONFIRMED_HOLES
    if excess > 0:
        soonest = sorted(
            ((u, k, h) for k, v in _CONFIRMED_HOLES.items() for h, u in v.items()),
            key=lambda item: item[0],
        )[:excess]
        for _, k, h in soonest:
            del _CONFIRMED_HOLES[k][h]


def _requested_bounds(
    query: FMPCachedEquityIntradayHistoricalQueryParams,
) -> tuple[datetime, datetime] | None:
    """Return (start, last requested instant) as the cache analysis sees them."""
    start = _local_naive(query.start_date)
    end = _local_naive(query.end_date)
    if start is None or end is None:
        return None
    if getattr(query, "_end_date_date_only", False):
        return start, end + timedelta(days=1) - timedelta(seconds=1)
    return start, end


def _confirm_holes(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    symbol: str,
    query: FMPCachedEquityIntradayHistoricalQueryParams,
    fetch_query: FMPCachedEquityIntradayHistoricalQueryParams,
    cached: list[dict[str, Any]],
    fresh: list[dict[str, Any]],
    now: datetime,
) -> None:
    """Remember the holes in ``cached`` that the refetch proved FMP lacks.

    A hole is confirmed only when the refetch covered all of it, returned a
    bar on each side of it (the window edge stands in for the outer side of
    a start or end hole) and returned nothing inside it. An empty response
    proves nothing.
    """
    _evict_expired_holes(now)
    bounds = _requested_bounds(query)
    fetched = _requested_bounds(fetch_query)
    stamps = sorted(ts for ts in (_row_ts(row) for row in fresh) if ts is not None)
    if bounds is None or fetched is None or not cached or not stamps:
        return
    start, end = bounds
    delta = _interval_delta(query.interval)
    for hole in _continuous_holes(
        cached, start=start, end=end, delta=delta, symbol=symbol, now=now
    ):
        lo, hi = hole
        if lo + delta < fetched[0] or hi - delta > fetched[1]:
            continue  # the refetch did not cover the hole
        if any(lo < ts < hi for ts in stamps):
            continue  # FMP has bars inside it now
        left = lo < start or any(ts <= lo for ts in stamps)
        right = hi > end or any(ts >= hi for ts in stamps)
        if not (left and right):
            continue  # not bracketed by bars this response returned
        recheck = (
            _HISTORICAL_HOLE_RECHECK
            if now - hi > _HISTORICAL_WINDOW_AGE
            else max(delta, _RECENT_HOLE_RECHECK)
        )
        _remember_hole(symbol, query.interval, hole, now + recheck)


def _confirm_end_hole(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    symbol: str,
    query: FMPCachedEquityIntradayHistoricalQueryParams,
    cached: list[dict[str, Any]],
    fresh: list[dict[str, Any]],
    tail_from: datetime,
    now: datetime,
) -> None:
    """Remember the end hole after ``tail_from`` that a tail refetch proved empty.

    Only for a window that ended before today (new bars may still arrive
    today), and only when the response has a bar at or before ``tail_from``
    and none after it inside the window. An empty response proves nothing.
    """
    _evict_expired_holes(now)
    bounds = _requested_bounds(query)
    if bounds is None or not cached or bounds[1].date() >= now.date():
        return
    start, end = bounds
    stamps = [ts for ts in (_row_ts(row) for row in fresh) if ts is not None]
    if not any(ts <= tail_from for ts in stamps):
        return  # nothing on the near side of the hole
    if any(tail_from < ts <= end for ts in stamps):
        return  # FMP has bars after the cached tail now
    delta = _interval_delta(query.interval)
    for hole in _continuous_holes(
        cached, start=start, end=end, delta=delta, symbol=symbol, now=now
    ):
        if hole[0] != tail_from or hole[1] <= end:
            continue  # only the end hole, which runs past the window edge
        recheck = (
            _HISTORICAL_HOLE_RECHECK
            if now - hole[1] > _HISTORICAL_WINDOW_AGE
            else max(delta, _RECENT_HOLE_RECHECK)
        )
        _remember_hole(symbol, query.interval, hole, now + recheck)


def _elapsed(earlier: datetime, later: datetime) -> timedelta:
    """Elapsed time between naive New York labels, without the skipped hour.

    The spring-forward hour does not exist in New York wall time, so bars
    jump 01:55 -> 03:00. The fall-back repeat is not added back: duplicate
    01:xx labels are one cache row, so the span is not a hole either.
    """
    zero = timedelta(0)
    before = earlier.replace(tzinfo=_NEW_YORK).utcoffset() or zero
    after = later.replace(tzinfo=_NEW_YORK).utcoffset() or zero
    shift = after - before
    return (later - earlier) - max(shift, zero)


def _missing_open_time(
    earlier: datetime, later: datetime, delta: timedelta
) -> timedelta:
    """Forex time between two bars that is open and not on a thin day."""
    missing = timedelta(0)
    point = earlier
    while point < later:
        if not forex_is_closed(point) and not forex_is_thin_day(point):
            missing += delta
        point += delta
    return missing


def _has_continuous_gap(
    rows: list[dict[str, Any]],
    *,
    start: datetime,
    end: datetime,
    delta: timedelta,
    symbol: str,
    now: datetime,
    check_end_edge: bool = True,
    utc: bool = False,
) -> bool:
    """Return True when a 24h symbol has a hole not confirmed empty (#1413).

    Expiry of confirmed holes uses the real clock: ``now`` may be moved back
    to bound the grid.
    """
    clock = _ny_now()
    return any(
        not _is_confirmed(symbol, delta, hole, clock)
        for hole in _continuous_holes(
            rows,
            start=start,
            end=end,
            delta=delta,
            symbol=symbol,
            now=now,
            check_end_edge=check_end_edge,
            utc=utc,
        )
    )


def _continuous_holes(
    rows: list[dict[str, Any]],
    *,
    start: datetime,
    end: datetime,
    delta: timedelta,
    symbol: str,
    now: datetime,
    check_end_edge: bool = True,
    utc: bool = False,
) -> list[Hole]:
    """Return the holes of a 24h asset, as (bar before, bar after) pairs.

    Gap check for 24h assets: bars every ``delta`` while the market is open.

    ``utc`` (set once the table is keyed on ``ts_utc``, #1386) measures
    interior holes between UTC instants, so a lost fall-back hour is a hole.

    Crypto is open continuously. Forex skips its closures (weekly, plus the
    New Year window). The grid is anchored at midnight, like the bars FMP
    returns. Recorded data shows FMP omits some no-trade bars and publishes
    the newest bar one to two intervals late. Holes and edge shortfalls up to
    the tolerance (at least three intervals) are therefore accepted, which
    also absorbs the publishing lag; forex holiday days are exempt; and bars
    after ``now`` are not demanded. ``now`` is moved back to the last open
    bar for forex, and bars are compared in elapsed time so the
    spring-forward hour is not a hole. Date-only windows are checked at both
    edges too (to end of day or ``now``), otherwise a stale cache would be a
    HIT. Forex holes are measured as missing open time on non-thin days.
    """
    forex = classify_symbol(symbol) == "forex"
    historical = now - end > _HISTORICAL_WINDOW_AGE
    tolerances = gap_tolerances(symbol, delta, historical=historical)
    first_start = forex_next_open(start) if forex else start
    midnight = datetime.combine(first_start.date(), time())
    expected_first = midnight + -(-(first_start - midnight) // delta) * delta
    last_start = forex_last_open_bar_start(end, delta) if forex else end
    if forex:
        now = forex_last_open_bar_start(now, delta)
    expected_last = min(
        _floor_to_grid(last_start, delta),
        _floor_to_grid(now, delta),
    )
    timestamps = [row["date"] for row in rows]
    # Forex is closed over the fall-back night; only crypto needs UTC holes.
    utc_keys = _utc_keys(timestamps) if utc and not forex else None

    def shortfall(earlier: datetime, later: datetime) -> timedelta:
        """Missing time between two instants: open, non-thin time for forex."""
        if forex:
            return _missing_open_time(earlier, later, delta)
        return _elapsed(earlier, later)

    holes: list[Hole] = []
    if shortfall(expected_first, timestamps[0]) > tolerances.start:
        holes.append((expected_first - delta, timestamps[0]))
    if check_end_edge and shortfall(timestamps[-1], expected_last) > tolerances.end:
        holes.append((timestamps[-1], expected_last + delta))
    for i, (current, following) in enumerate(zip(timestamps, timestamps[1:])):
        expected_next = current + delta
        if forex and forex_is_closed(expected_next):
            expected_next = forex_next_open(expected_next)
        # Migrated table (#1386): both fall-back hours can be cached, so a
        # missing repeat hour is a real hole in elapsed UTC time.
        hole = (
            utc_keys[i + 1] - (utc_keys[i] + delta)
            if utc_keys is not None
            else shortfall(expected_next, following)
        )
        if hole > tolerances.interior:
            holes.append((current, following))
    return holes


def _has_session_gap(
    rows: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    interval: str,
    extended_hours: bool,
) -> bool:
    """Validate expected NYSE sessions and their boundary bars."""
    calendar = exchange_calendars.get_calendar("XNYS")
    sessions = calendar.sessions_in_range(
        pd.Timestamp(start.date()),
        pd.Timestamp(end.date()),
    )
    by_date: dict[date, list[datetime]] = {}
    for row in rows:
        by_date.setdefault(row["date"].date(), []).append(row["date"])
    delta = _interval_delta(interval)
    for session in sessions:
        session_date = session.date()
        timestamps = sorted(by_date.get(session_date, []))
        if not timestamps:
            return True
        if extended_hours:
            expected_open = datetime.combine(session_date, time(4))
            expected_close = datetime.combine(session_date, time(20)) - delta
        else:
            market_open, market_close = _us_session_bounds(session_date)
            expected_open = datetime.combine(session_date, market_open)
            expected_close = datetime.combine(session_date, market_close) - delta
        bounded_open = max(
            expected_open,
            _align_session_bound(
                start,
                delta,
                extended_hours,
                ceiling=True,
            ),
        )
        bounded_close = min(
            expected_close,
            _align_session_bound(
                end,
                delta,
                extended_hours,
                ceiling=False,
            ),
        )
        if timestamps[0] > bounded_open or timestamps[-1] < bounded_close:
            return True
    return False


def _local_naive(value: datetime | None) -> datetime | None:
    """Keep exchange-local wall time while removing an explicit offset."""
    if value and value.tzinfo:
        return value.astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)
    return value


@lru_cache(maxsize=512)
def _us_session_bounds(session_date: date) -> tuple[time, time]:
    """Return NYSE local open/close, including holiday early closes."""
    calendar = exchange_calendars.get_calendar("XNYS")
    session = pd.Timestamp(session_date)
    if not calendar.is_session(session):
        return time.max, time.min
    market_open = calendar.session_open(session).tz_convert("America/New_York")
    market_close = calendar.session_close(session).tz_convert("America/New_York")
    return market_open.time(), market_close.time()


def _invalidate_same_session_tail(
    symbol: str,
    interval: str,
    cached_rows: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> None:
    """Mark the last-bar-of-today is_valid=FALSE so the next call refetches it.

    Critical correctness rule (PRD §5.2): a 5-min bar opened at 10:00 doesn't
    finalize until 10:05. Serving it as complete at 10:03 would give consumers
    an incomplete bar. Prior-session bars stay valid — they're immutable.
    """
    if not cached_rows:
        return
    tail = cached_rows[-1]
    tail_ts = tail.get("date") or tail.get("ts")
    if tail_ts is None:
        return
    if not isinstance(tail_ts, datetime):
        return
    current = now or datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None)
    if tail_ts + _interval_delta(interval) <= current:
        return  # Bar already finished.
    if not is_24h_symbol(symbol):
        if tail_ts.date() != current.date():
            return  # Prior-session bar; leave immutable.
        _, market_close = _us_session_bounds(tail_ts.date())
        session_close = time(20) if tail.get("is_extended") else market_close
        if tail_ts.time() >= session_close:
            return
    # 24h assets have no session close: any unfinished bar may still extend.
    sql = """
    UPDATE equity_intraday_historical
    SET is_valid = FALSE
    WHERE symbol = %s AND interval_type = %s AND ts = %s
    """
    try:
        execute_query(sql, (symbol, interval, tail_ts))
    except Exception as exc:
        logger.warning(f"Tail-invalidation UPDATE failed for {symbol}: {exc}")
