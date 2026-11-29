"""Shared fixtures for the portfolio extension tests."""

import pytest


@pytest.fixture(autouse=True)
def _legacy_query_profile(monkeypatch):
    """Legacy copilot tests assume the default profile, whatever shell runs them.

    The #1343 query-delegation tests set ``OPENBB_WORKSPACE_QUERY_PROFILE`` themselves.
    """
    monkeypatch.delenv("OPENBB_WORKSPACE_QUERY_PROFILE", raising=False)
