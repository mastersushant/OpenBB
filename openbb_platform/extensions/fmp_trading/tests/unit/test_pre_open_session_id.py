"""#181: pre-open journal session ids are unique per run, stable within one."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from openbb_fmp_trading.agent.backend import ToolCall
from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn
from openbb_fmp_trading.models.config import DailyConfig, RiskConfig

AS_OF = datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc)


def _turn() -> tuple[PreOpenAgentTurn, MagicMock]:
    backend = MagicMock()
    backend.run_turn.return_value = ToolCall(
        name="submit_daily_plan",
        args={
            "as_of": "2026-07-13T13:30:00+00:00",
            "date": "2026-07-13",
            "watchlist": ["MSFT"],
            "preset": "intraday_momentum",
            "alerts": [],
            "session_risk": {},
            "thesis": "t",
            "agent_backend": "claude",
        },
        model_id="m",
    )
    journal = MagicMock()
    cfg = DailyConfig(
        default_watchlist=["SPY"],
        default_preset="trend_follow",
        default_risk=RiskConfig(),
        starting_equity=Decimal("100000"),
    )
    turn = PreOpenAgentTurn(
        config=cfg, backend=backend, bandwidth=MagicMock(), journal=journal
    )
    return turn, journal


def _run_once() -> list[str]:
    turn, journal = _turn()
    turn.run(as_of=AS_OF)
    return [c.args[0].session_id for c in journal.write.call_args_list]


def test_session_ids_unique_across_same_day_runs():
    first, second = _run_once(), _run_once()
    assert first and second
    assert set(first).isdisjoint(second)


def test_session_id_stable_within_run_and_date_prefixed():
    ids = _run_once()
    assert len(set(ids)) == 1
    assert ids[0].startswith("s20260713")


def test_reused_instance_gets_new_id_each_run():
    turn, journal = _turn()
    turn.run(as_of=AS_OF)
    n = len(journal.write.call_args_list)
    turn.run(as_of=AS_OF)
    ids = [c.args[0].session_id for c in journal.write.call_args_list]
    assert set(ids[:n]).isdisjoint(ids[n:])
