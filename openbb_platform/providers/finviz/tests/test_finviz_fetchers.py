"""Finviz Fetcher Tests."""

import importlib.util

import pytest
from openbb_core.app.service.user_service import UserService

# finvizfinance is declared by openbb-finviz but may be missing from a dev venv.
# Skip each test (rather than the whole module) so the tests are still
# collected; a module-level skip makes pytest exit 5 ("no tests collected").
HAS_FINVIZFINANCE = importlib.util.find_spec("finvizfinance") is not None
pytestmark = pytest.mark.skipif(
    not HAS_FINVIZFINANCE,
    reason="finvizfinance is declared by openbb-finviz but not installed in this environment",
)

if HAS_FINVIZFINANCE:
    from openbb_finviz.models.compare_groups import FinvizCompareGroupsFetcher
    from openbb_finviz.models.equity_profile import FinvizEquityProfileFetcher
    from openbb_finviz.models.equity_screener import FinvizEquityScreenerFetcher
    from openbb_finviz.models.key_metrics import FinvizKeyMetricsFetcher
    from openbb_finviz.models.price_performance import (
        FinvizPricePerformanceFetcher,
    )
    from openbb_finviz.models.price_target import FinvizPriceTargetFetcher

test_credentials = UserService().default_user_settings.credentials.model_dump(
    mode="json"
)


@pytest.fixture(scope="module")
def vcr_config():
    """VCR configuration."""
    return {
        "filter_headers": [
            ("User-Agent", None),
            ("Cookie", "MOCK_COOKIE"),
            ("Set-Cookie", "MOCK_COOKIE"),
        ],
        "filter_query_parameters": [
            ("Cookie", "MOCK_COOKIE"),
            ("Set-Cookie", "MOCK_COOKIE"),
        ],
    }


@pytest.mark.record_http
def test_finviz_price_target_fetcher(credentials=test_credentials):
    """Test Finviz Price Target Fetcher."""
    params = {"symbol": "AAPL"}

    fetcher = FinvizPriceTargetFetcher()
    result = fetcher.test(params, credentials)
    assert result is None


@pytest.mark.record_http
def test_finviz_price_performance_fetcher(credentials=test_credentials):
    """Test Finviz Price Performance Fetcher."""
    params = {"symbol": "AAPL"}

    fetcher = FinvizPricePerformanceFetcher()
    result = fetcher.test(params, credentials)
    assert result is None


@pytest.mark.record_http
def test_finviz_key_metrics_fetcher(credentials=test_credentials):
    """Test Finviz Key Metrics Fetcher."""
    params = {"symbol": "AAPL"}

    fetcher = FinvizKeyMetricsFetcher()
    result = fetcher.test(params, credentials)
    assert result is None


@pytest.mark.record_http
def test_finviz_equity_profile_fetcher(credentials=test_credentials):
    """Test Finviz Equity Profile Fetcher."""
    params = {"symbol": "AAPL"}

    fetcher = FinvizEquityProfileFetcher()
    result = fetcher.test(params, credentials)
    assert result is None


@pytest.mark.record_http
def test_finviz_compare_groups_fetcher(credentials=test_credentials):
    """Test Finviz Compare Groups Fetcher."""
    params = {"group": "country", "metric": "performance"}

    fetcher = FinvizCompareGroupsFetcher()
    result = fetcher.test(params, credentials)
    assert result is None


@pytest.mark.record_http
def test_finviz_equity_screener_fetcher(credentials=test_credentials):
    """Test Finviz Equity Screener Fetcher."""
    params = {"signal": "most_active", "limit": 20}

    fetcher = FinvizEquityScreenerFetcher()
    result = fetcher.test(params, credentials)
    assert result is None
