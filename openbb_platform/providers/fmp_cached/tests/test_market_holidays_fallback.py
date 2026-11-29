"""Regression tests for the computed NYSE holiday fallback (#1392)."""

# pylint: disable=protected-access
from datetime import date
from unittest.mock import patch

import pytest
from openbb_fmp_cached.models import equity_historical as eh


def _computed(start: int, end: int) -> set[date]:
    """Force the computed fallback by making the DB lookup fail."""
    with patch.object(eh, "execute_query", side_effect=RuntimeError("no db")):
        return eh._get_basic_market_holidays(start, end)


@pytest.mark.parametrize("year", [2011, 2022, 2028])
def test_saturday_new_year_has_no_prior_dec31_holiday(year):
    assert date(year, 1, 1).weekday() == 5
    holidays = _computed(year - 1, year)
    assert date(year - 1, 12, 31) not in holidays
    assert date(year, 1, 1) not in holidays  # Saturday itself is no weekday


def test_2021_12_31_is_trading_day():
    holidays = _computed(2021, 2022)
    assert eh._is_trading_day(date(2021, 12, 31), holidays)


def test_saturday_july4_observed_friday():
    assert date(2026, 7, 4).weekday() == 5
    holidays = _computed(2026, 2026)
    assert date(2026, 7, 3) in holidays


def test_saturday_christmas_and_juneteenth_observed_friday():
    # 2021-12-25 and 2027-06-19 are Saturdays
    assert _computed(2021, 2021) >= {date(2021, 12, 24)}
    assert date(2027, 6, 18) in _computed(2027, 2027)


def test_sunday_new_year_observed_monday():
    assert date(2023, 1, 1).weekday() == 6
    holidays = _computed(2023, 2023)
    assert date(2023, 1, 2) in holidays


def test_matches_exchange_calendars_when_available():
    xcals = pytest.importorskip("exchange_calendars")
    cal = xcals.get_calendar("XNYS")
    holidays = _computed(2020, 2026)
    for d in holidays:
        if d.weekday() < 5 and d != date(2025, 1, 9) and d != date(2018, 12, 5):
            assert not cal.is_session(d.isoformat()), d


def _db_rows(*dates: date) -> list[dict]:
    return [{"holiday_date": d, "holiday_name": "x"} for d in dates]


def test_db_rows_covering_every_year_are_used():
    rows = _db_rows(date(2024, 12, 25), date(2025, 12, 25))
    with patch.object(eh, "execute_query", return_value=rows):
        assert eh._get_basic_market_holidays(2024, 2025) == {
            date(2024, 12, 25),
            date(2025, 12, 25),
        }


def test_db_partial_year_coverage_is_rejected_and_computed():
    # DB only knows 2024; 2025 is missing, so the DB answer is incomplete.
    rows = _db_rows(date(2024, 12, 25))
    with patch.object(eh, "execute_query", return_value=rows):
        result = eh._get_basic_market_holidays(2024, 2025)
    assert date(2025, 12, 25) in result
    assert date(2025, 1, 1) in result
    assert date(2024, 7, 4) in result
