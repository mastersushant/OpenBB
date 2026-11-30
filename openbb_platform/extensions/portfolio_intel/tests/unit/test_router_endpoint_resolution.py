"""Regression tests: routers resolve real endpoints and real return types.

gh-201: smart_money 'senate' leg called a nonexistent obb.regulators.sec.senate_trades.
gh-200: sentiment router reported NameError on SentimentRollupResult.
"""

from __future__ import annotations

import inspect
import re
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from openbb_portfolio_intel.routers import smart_money_router as smr


def _registered_paths() -> set[str]:
    from openbb_core.app.router import (  # pylint: disable=import-outside-toplevel
        RouterLoader,
    )

    router = RouterLoader.from_extensions()
    return {r.path for r in router.api_router.routes}


def test_senate_source_targets_a_registered_route() -> None:
    """Every obb.<a>.<b>.<cmd> path used by _fetch_signals must exist (gh-201)."""
    src = inspect.getsource(smr._fetch_signals)  # pylint: disable=protected-access
    used = re.findall(r"obb\.((?:\w+\.)+\w+)", src)
    assert used, "no obb endpoints found in _fetch_signals"
    paths = _registered_paths()
    missing = [u for u in used if "/" + u.replace(".", "/") not in paths]
    assert not missing, f"unregistered routes: {missing}"


def test_senate_fetch_calls_government_trades_and_filters_window() -> None:
    """Senate leg uses government_trades (fmp_cached) and applies the window."""
    old = SimpleNamespace(symbol="AAPL", transaction_date=date(2020, 1, 1))
    new = SimpleNamespace(symbol="AAPL", transaction_date=date(2026, 1, 1))
    resp = SimpleNamespace(results=[old, new])
    gov = MagicMock(return_value=resp)
    fake_obb = MagicMock()
    fake_obb.equity.ownership.government_trades = gov
    with patch.dict("sys.modules", {"openbb": MagicMock(obb=fake_obb)}):
        out = smr._fetch_signals(  # pylint: disable=protected-access
            "senate", symbols=["AAPL"], start_date=date(2025, 1, 1)
        )
    assert gov.call_args.kwargs["provider"] == "fmp_cached"
    assert out.results == [new]
