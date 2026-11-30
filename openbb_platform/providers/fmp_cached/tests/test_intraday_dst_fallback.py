"""DST fall-back night handling for cached intraday bars (#1386).

On the November fall-back night 01:00-01:59 New York time happens twice.
FMP returns naive wall-clock strings for both hours, so the bars can only be
told apart by their order in the response.
"""

# pylint: disable=protected-access

import logging
from datetime import datetime, timedelta, timezone

import pytest

from openbb_fmp_cached.models import equity_intraday_historical as mod
from openbb_fmp_cached.utils import intraday_utc


@pytest.fixture(autouse=True)
def _old_schema(monkeypatch):
    """Pre-migration table: no ``ts_utc`` column (state check fails closed)."""
    monkeypatch.setattr(intraday_utc, "_schema_query", lambda sql: [])

LOGGER = "openbb_fmp_cached.models.equity_intraday_historical"


def _fallback_night(day: str, descending: bool) -> list[dict]:
    """Hourly 00:00..03:00 bars as FMP sends them: 01:00 appears twice."""
    utc_start = datetime.fromisoformat(f"{day} 04:00").replace(tzinfo=timezone.utc)
    rows = []
    for i in range(5):  # 00:00 EDT, 01:00 EDT, 01:00 EST, 02:00 EST, 03:00 EST
        instant = utc_start + timedelta(hours=i)
        local = instant.astimezone(mod._NEW_YORK).replace(tzinfo=None)
        rows.append(
            {"date": local.strftime("%Y-%m-%d %H:%M:%S"), "open": i, "close": i}
        )
    return list(reversed(rows)) if descending else rows


@pytest.mark.parametrize("day", ["2025-11-02", "2026-11-01"])
@pytest.mark.parametrize("descending", [True, False])
def test_utc_keys_keep_both_fallback_hours(day, descending):
    rows = _fallback_night(day, descending)
    keys = mod._utc_keys([mod._parse_ts(r["date"]) for r in rows])
    assert len(set(keys)) == len(rows), "fall-back hour collapsed onto one key"
    by_open = sorted(zip(keys, (r["open"] for r in rows)))
    assert [o for _, o in by_open] == [0, 1, 2, 3, 4]
    assert by_open[1][0].hour == 5 and by_open[2][0].hour == 6  # EDT, then EST


def test_utc_keys_ordinary_day_matches_fixed_offset():
    stamps = [datetime(2026, 7, 1, 10, 0), datetime(2026, 7, 1, 10, 5)]
    keys = mod._utc_keys(stamps)
    assert keys == [datetime(2026, 7, 1, 14, 0), datetime(2026, 7, 1, 14, 5)]


@pytest.mark.parametrize("day", ["2025-11-02", "2026-11-01"])
def test_upsert_warns_when_fallback_hour_would_collide(day, monkeypatch, caplog):
    sent: list = []
    monkeypatch.setattr(mod, "execute_many", lambda sql, params: sent.extend(params))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        mod._upsert_intraday_rows("BTCUSD", "1hour", _fallback_night(day, True))
    assert len(sent) == 5  # unchanged write path: every bar is still sent
    hits = [r for r in caplog.records if "DST fall-back" in r.getMessage()]
    assert len(hits) == 1
    assert "1 bar" in hits[0].getMessage()


def test_upsert_silent_on_ordinary_day(monkeypatch, caplog):
    monkeypatch.setattr(mod, "execute_many", lambda sql, params: None)
    rows = [{"date": "2026-07-01 10:00:00"}, {"date": "2026-07-01 10:05:00"}]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        mod._upsert_intraday_rows("BTCUSD", "5min", rows)
    assert not [r for r in caplog.records if "DST fall-back" in r.getMessage()]
