"""#73: engine fetcher seams are forwarded through the real plan/scan routers, off the API schema."""

from __future__ import annotations

import inspect
from datetime import date
from decimal import Decimal

import pytest
from openbb_techtrade.engine import plan_router
from openbb_techtrade.engine.seams import SEAM_NAMES, active_seams, inject_seams
from openbb_techtrade.models import MoverSignal

_AS_OF = date(2024, 1, 12)


def _sig(symbol: str, segment: str | None) -> MoverSignal:
    return MoverSignal(
        symbol=symbol, segment=segment or "Information Technology", as_of=_AS_OF,
        score=0.9, direction="long", votes=[], rank_in_segment=1,
    )


class _Calls:
    def __init__(self) -> None:
        self.signal = 0
        self.level = 0
        self.candidate = 0

    def signal_fetcher(self, symbols=None, segment=None, *, preset="trend_follow", as_of=None):
        self.signal += 1
        return [_sig(s, segment) for s in (symbols or [])]

    def level_fetcher(self, symbol, *, as_of):
        self.level += 1
        return Decimal("121.40"), 1.9

    def candidate_fetcher(self, as_of=None, calendar="XNYS", needs_ohlcv=False, **kw):
        self.candidate += 1
        return [{"symbol": "AAA", "pct_change": 0.05, "volume": 100}]


def test_plan_router_uses_injected_seams():
    calls = _Calls()
    with inject_seams(signal_fetcher=calls.signal_fetcher, level_fetcher=calls.level_fetcher):
        res = plan_router.plan(symbols=["MSFT"], as_of="2024-01-12")
    assert [p.symbol for p in res.results] == ["MSFT"]
    assert calls.signal == 1 and calls.level == 1


def test_scan_router_uses_injected_seams():
    calls = _Calls()
    with inject_seams(
        candidate_fetcher=calls.candidate_fetcher,
        signal_fetcher=calls.signal_fetcher,
        level_fetcher=calls.level_fetcher,
    ):
        res = plan_router.scan(as_of="2024-01-12", simulate=False, limit=3)
    assert len(res.results) == 3
    assert calls.candidate >= 1 and calls.signal >= 1 and calls.level >= 3


def test_seams_reset_after_context_and_reject_unknown():
    with inject_seams(signal_fetcher=print):
        assert "signal_fetcher" in active_seams()
    assert active_seams() == {}
    with pytest.raises(TypeError):
        with inject_seams(bogus=print):
            pass


@pytest.mark.parametrize("fn", [plan_router.plan, plan_router.scan])
def test_seams_not_in_command_signature_or_api_params(fn):
    assert not set(SEAM_NAMES) & set(inspect.signature(fn).parameters)
    from fastapi.routing import APIRoute

    checked = 0
    for route in plan_router.router.api_router.routes:
        # ``simulate`` legitimately takes a ``bars`` forward-window param; only plan/scan matter.
        if isinstance(route, APIRoute) and route.path.rstrip("/").endswith(("/plan", "/scan")):
            names = {p.name for p in route.dependant.query_params}
            names |= {p.name for p in route.dependant.body_params}
            assert not set(SEAM_NAMES) & names
            checked += 1
    assert checked == 2
