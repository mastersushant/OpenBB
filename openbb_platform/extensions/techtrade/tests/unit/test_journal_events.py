"""#157 part A: typed journal events + opt-in (context-only) journaling for scan / plan / simulate."""

from __future__ import annotations

import inspect
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from openbb_core_journal import JournalReader
from openbb_techtrade.engine import plan_router
from openbb_techtrade.engine.journaling import (
    emit,
    journal_context,
    journaling_active,
    resolve_journal_path,
)
from openbb_techtrade.engine.plan import build_plans
from openbb_techtrade.engine.seams import inject_seams
from openbb_techtrade.execution.broker import simulate
from openbb_techtrade.journal_events import EVENT_TYPES, MoverRanked
from openbb_techtrade.models import IndicatorVote, MoverSignal

_AS_OF = date(2024, 1, 12)
_NINE = {
    "mover_ranked",
    "indicator_computed",
    "vote_cast",
    "signal_ranked",
    "plan_sized",
    "order_generated",
    "fill_simulated",
    "recommendation_built",
    "scan_completed",
    "tune_applied",
}


def _sig(symbol: str, segment: str | None) -> MoverSignal:
    return MoverSignal(
        symbol=symbol,
        segment=segment or "Information Technology",
        as_of=_AS_OF,
        score=0.9,
        direction="long",
        votes=[
            IndicatorVote(family="trend", name="ema_cross", vote=1.0, weight=0.5),
            IndicatorVote(family="momentum", name="rsi", vote=0.6, weight=0.5),
        ],
        rank_in_segment=1,
    )


def _signals(symbols=None, segment=None, *, preset="trend_follow", as_of=None):
    return [_sig(s, segment) for s in (symbols or [])]


def _levels(symbol, *, as_of):
    return Decimal("121.40"), 1.9


def _candidates(as_of=None, calendar="XNYS", needs_ohlcv=False, **kw):
    return [{"symbol": "AAA", "pct_change": 0.05, "volume": 100}]


def _bars():
    return {
        "AAA": [
            {
                "date": date(2024, 1, 16),
                "open": 121.5,
                "high": 125,
                "low": 119,
                "close": 123,
                "volume": 10,
            },
            {
                "date": date(2024, 1, 17),
                "open": 123,
                "high": 130,
                "low": 122,
                "close": 129,
                "volume": 10,
            },
        ]
    }


def _scan(**kw):
    with inject_seams(
        candidate_fetcher=_candidates,
        signal_fetcher=_signals,
        level_fetcher=_levels,
        bars=_bars(),
    ):
        return plan_router.scan(as_of="2024-01-12", limit=2, **kw).results


def test_journaling_off_writes_nothing_and_results_identical(tmp_path):
    assert not journaling_active()
    off = _scan()
    path = tmp_path / "j.ndjson"
    with journal_context(path):
        on = _scan()
    assert [p.model_dump(mode="json") for p in off] == [
        p.model_dump(mode="json") for p in on
    ]
    # off-run created no file anywhere under tmp_path besides the explicit one
    assert [p.name for p in tmp_path.iterdir()] == ["j.ndjson"]
    emit("vote_cast")  # no-op (no payload validation) when off
    assert not journaling_active()


def test_scan_journal_event_types_order_and_schema(tmp_path):
    path = tmp_path / "scan.ndjson"
    with journal_context(path, session_id="s1"):
        plans = _scan()
    events = list(JournalReader(path).read_all())
    types = [e.event_type for e in events]
    assert plans and types
    assert set(types) <= _NINE
    assert all(e.schema_version == 1 and e.session_id == "s1" for e in events)
    assert types[0] == "mover_ranked"
    first_plan = types.index("indicator_computed")
    assert types[first_plan : first_plan + 4] == [
        "indicator_computed",
        "vote_cast",
        "vote_cast",
        "signal_ranked",
    ]
    assert types.index("plan_sized") < types.index("order_generated")
    assert types.index("order_generated") < types.index("recommendation_built")
    assert "fill_simulated" in types
    # a post-fill recommendation rebuild follows the fills
    last_rec = max(i for i, t in enumerate(types) if t == "recommendation_built")
    assert last_rec > types.index("fill_simulated")


def test_plan_and_simulate_journal(tmp_path):
    path = tmp_path / "ps.ndjson"
    with journal_context(path):
        with inject_seams(signal_fetcher=_signals, level_fetcher=_levels):
            plans = plan_router.plan(symbols=["AAA"], as_of="2024-01-12").results
        fills = plan_router.simulate(plans[0].orders, _bars()["AAA"]).results
    types = [e.event_type for e in JournalReader(path).read_all()]
    assert types.count("signal_ranked") == 1
    assert types.count("fill_simulated") == len(fills) > 0


def test_simulate_engine_level_emits_fill_events(tmp_path):
    plans = build_plans(symbols=["AAA"], signal_fetcher=_signals, level_fetcher=_levels)
    path = tmp_path / "f.ndjson"
    with journal_context(path):
        fills = simulate(plans[0].orders, _bars()["AAA"])
    events = list(JournalReader(path).read_all())
    assert [e.event_type for e in events] == ["fill_simulated"] * len(fills)


def test_payload_validation_round_trip_and_rejection():
    ev = MoverRanked(
        ts=datetime.now(timezone.utc),
        session_id="s",
        payload={
            "segment": "Energy",
            "metric": "volume",
            "as_of": _AS_OF,
            "symbol": "X",
            "rank": 1,
            "pct_change": 0.1,
            "volume": Decimal("5"),
        },
    )
    again = MoverRanked.model_validate_json(ev.model_dump_json())
    assert again.payload == ev.payload and again.schema_version == 1
    with pytest.raises(ValueError):
        MoverRanked(ts=datetime.now(timezone.utc), session_id="s", payload={"x": 1})
    assert set(EVENT_TYPES) == _NINE
    for name, cls in EVENT_TYPES.items():
        assert cls.model_fields["event_type"].default == name


def test_path_policy(tmp_path):
    base = tmp_path / "journals"
    assert (
        resolve_journal_path("a/b.ndjson", base) == (base / "a" / "b.ndjson").resolve()
    )
    for bad in ("../x.ndjson", "a/../../x.ndjson"):
        with pytest.raises(ValueError):
            resolve_journal_path(bad, base)
    with pytest.raises(ValueError):
        resolve_journal_path("evil.sh", base)
    absolute = tmp_path / "abs.ndjson"
    assert resolve_journal_path(absolute, base) == absolute.resolve()
    with pytest.raises(ValueError), journal_context("../escape.ndjson", base_dir=base):
        pass
    assert not (tmp_path / "escape.ndjson").exists()


@pytest.mark.parametrize(
    "fn", [plan_router.plan, plan_router.scan, plan_router.simulate]
)
def test_no_journal_param_in_router_signature_or_api(fn):
    assert not any("journal" in p for p in inspect.signature(fn).parameters)
    from fastapi.routing import APIRoute

    for route in plan_router.router.api_router.routes:
        # replay (#157 part B) is read-only and takes the path by design (path policy enforced)
        if isinstance(route, APIRoute) and not route.path.endswith("/replay"):
            names = {p.name for p in route.dependant.query_params}
            names |= {p.name for p in route.dependant.body_params}
            assert not any("journal" in n for n in names)
