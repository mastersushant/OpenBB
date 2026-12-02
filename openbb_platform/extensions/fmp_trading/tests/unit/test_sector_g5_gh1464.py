"""G5 sector cap on TechTrade plans: sector is resolved at plan build (#1464).

Synthetic bars and injected profile fetchers only; no network.
"""

from __future__ import annotations

import logging
import types
from decimal import Decimal

import pytest
from openbb_fmp_trading.core import tick_loop
from openbb_fmp_trading.core.risk_manager import RiskManager
from openbb_fmp_trading.core.sector_lookup import (
    SectorResolver,
    session_sector_resolver,
)
from openbb_fmp_trading.models import RiskConfig

# Reuse the #1463 synthetic-bar helpers and its offline autouse fixture.
from tests.unit import test_techtrade_seams_gh1463 as seams
from tests.unit.test_techtrade_seams_gh1463 import (  # noqa: F401
    _bars,
    _offline,
    _tick,
)

SECTOR = "Information Technology"


def _plan(sector_lookup):
    tick = _tick({"UP": _bars("UP", 0.05)})
    sig = seams.TestPlanSeam._signal("UP", 0.05, tick)
    plan = tick_loop._build_techtrade_plan(sig, tick, sector_lookup=sector_lookup)
    return tick, plan


def _rm():
    return RiskManager(config=RiskConfig(), starting_equity=Decimal("100000"))


def _profile(sector):
    return lambda symbol: types.SimpleNamespace(
        results=[types.SimpleNamespace(sector=sector)]
    )


def test_plan_carries_looked_up_sector():
    _, plan = _plan(lambda symbol: SECTOR)
    assert plan.sector == plan["sector"] == SECTOR


def test_g5_rejects_plan_that_breaches_sector_cap():
    tick, plan = _plan(lambda symbol: SECTOR)
    rm = _rm()
    rm.open_positions_by_sector[SECTOR] = rm.config.max_positions_per_sector

    decision = rm.propose_trade(plan, tick)

    assert decision.verdict == "REJECTED"
    assert decision.reason_code == "G5"


def test_g5_skips_plan_without_sector():
    tick, plan = _plan(None)
    rm = _rm()
    rm.open_positions_by_sector[SECTOR] = 99

    assert plan.sector is None
    assert rm.propose_trade(plan, tick).reason_code != "G5"


def test_lookup_is_cached_per_symbol():
    calls = []

    def fetch(symbol):
        calls.append(symbol)
        return _profile("Energy")(symbol)

    resolver = SectorResolver(fetch)
    assert [resolver("XOM"), resolver("XOM"), resolver("XOM")] == ["Energy"] * 3
    assert calls == ["XOM"]
    resolver("CVX")
    assert calls == ["XOM", "CVX"]


@pytest.mark.parametrize("failure", ["raises", "empty_sector"])
def test_unresolved_is_none_logged_once_and_not_refetched(failure, caplog):
    calls = []

    def fetch(symbol):
        calls.append(symbol)
        if failure == "raises":
            raise RuntimeError("no profile")
        return _profile(None)(symbol)

    resolver = SectorResolver(fetch)
    with caplog.at_level(logging.WARNING, logger="openbb_fmp_trading"):
        assert resolver("ZZZ") is None
        assert resolver("ZZZ") is None

    assert calls == ["ZZZ"]
    warnings = [r for r in caplog.records if "sector unresolved" in r.getMessage()]
    assert len(warnings) == 1


def test_session_resolver_is_reused():
    session = types.SimpleNamespace()
    assert session_sector_resolver(session) is session_sector_resolver(session)
