"""Tests for the Finra fetchers."""

import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pandas  # noqa: F401
import pytest
from openbb_core.app.service.user_service import UserService
from openbb_finra.models.equity_short_interest import FinraShortInterestFetcher
from openbb_finra.models.otc_aggregate import FinraOTCAggregateFetcher

test_credentials = UserService().default_user_settings.credentials.model_dump(
    mode="json"
)


@pytest.fixture(scope="module")
def vcr_config():
    """VCR configuration."""
    return {
        "filter_headers": [("User-Agent", None)],
        "filter_query_parameters": [
            ("token", "MOCK_TOKEN"),
        ],
    }


@pytest.mark.freeze_time("2026-04-06")
@pytest.mark.record_http
def test_finra_otc_aggregate_fetcher(credentials=test_credentials):
    """Test the Finra OTC Aggregate fetcher."""
    params = {"symbol": "AAPL", "tier": "T1", "is_ats": True}

    fetcher = FinraOTCAggregateFetcher()
    result = fetcher.test(params, credentials)
    assert result is None


class _FrozenDate(datetime.date):
    """A date whose ``today()`` is pinned to the cassette recording date."""

    @classmethod
    def today(cls):
        """Return the recording date."""
        return cls(2021, 10, 21)


@pytest.mark.freeze_time("2021-10-21")
@pytest.mark.record_http
def test_finra_short_interest_fetcher(credentials=test_credentials):
    """Test the Finra Short Interest fetcher.

    The date list is built from ``datetime.date.today()``. The ``freeze_time``
    marker is a no-op when no freezer plugin is installed (e.g. the local CI
    unit gate), which makes the fetcher request dates absent from the cassette.
    Pin ``today()`` explicitly so the requests always match the cassette.
    """
    params = {"symbol": "AAPL"}

    fetcher = FinraShortInterestFetcher()
    frozen = SimpleNamespace(date=_FrozenDate, timedelta=datetime.timedelta)
    with patch("openbb_finra.utils.helpers.datetime", frozen):
        result = fetcher.test(params, credentials)
    assert result is None
