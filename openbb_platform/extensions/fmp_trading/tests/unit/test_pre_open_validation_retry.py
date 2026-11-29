"""AC-agent-9 (A2, P0): ValidationError degrades to fallback, never crashes.

If the LLM emits args that fail ``DailyPlan.model_validate``, the turn
MUST NOT raise. Either retry-once (design future) or fall through to the
deterministic fallback (P3.1 shipping). The invariant is: run() always
returns a DailyPlan, never raises.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest


def _cfg():
    from openbb_fmp_trading.models.config import DailyConfig, RiskConfig

    return DailyConfig(
        default_watchlist=["SPY"],
        default_preset="trend_follow",
        default_risk=RiskConfig(),
        starting_equity=Decimal("100000"),
    )


class TestValidationErrorDegrades:
    def test_missing_required_fields_falls_back(self, monkeypatch):
        from openbb_fmp_trading.agent.backend import ToolCall
        from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn

        monkeypatch.setattr(
            "openbb_fmp_trading.core.state_store.load_last_watchlist",
            lambda scope="default": None,
        )
        monkeypatch.setattr(
            "openbb_fmp_trading.core.state_store.load_last_session_summary",
            lambda scope="default": None,
        )

        backend = MagicMock()
        # Missing 'watchlist', 'preset', 'thesis' — must not crash
        backend.run_turn.return_value = ToolCall(
            name="submit_daily_plan",
            args={
                "as_of": "2026-07-13T13:30:00+00:00",
                "date": "2026-07-13",
                "session_risk": {},
                "agent_backend": "claude",
            },
        )
        turn = PreOpenAgentTurn(
            config=_cfg(), backend=backend,
            bandwidth=MagicMock(), journal=MagicMock(),
        )
        plan = turn.run(as_of=datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc))

        # Fallback fired — never crashed
        assert plan.is_deterministic_fallback is True
        assert plan.agent_backend == "none"

    def test_wrong_type_fields_falls_back(self, monkeypatch):
        """LLM emitted watchlist as a string instead of list[str]."""
        from openbb_fmp_trading.agent.backend import ToolCall
        from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn

        monkeypatch.setattr(
            "openbb_fmp_trading.core.state_store.load_last_watchlist",
            lambda scope="default": None,
        )
        monkeypatch.setattr(
            "openbb_fmp_trading.core.state_store.load_last_session_summary",
            lambda scope="default": None,
        )

        backend = MagicMock()
        backend.run_turn.return_value = ToolCall(
            name="submit_daily_plan",
            args={
                "as_of": "2026-07-13T13:30:00+00:00",
                "date": "2026-07-13",
                "watchlist": "MSFT,AAPL",  # string instead of list — invalid
                "preset": "intraday_momentum",
                "alerts": [],
                "session_risk": {},
                "thesis": "t",
                "agent_backend": "claude",
            },
        )
        turn = PreOpenAgentTurn(
            config=_cfg(), backend=backend,
            bandwidth=MagicMock(), journal=MagicMock(),
        )
        plan = turn.run(as_of=datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc))
        assert plan.is_deterministic_fallback is True


class TestAgentUnavailableAtBackendConstruction:
    """The backend itself can raise AgentUnavailable (missing SDK, etc.)."""

    def test_run_turn_raises_agent_unavailable_still_falls_back(self, monkeypatch):
        from openbb_fmp_trading.agent.errors import AgentUnavailable
        from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn

        monkeypatch.setattr(
            "openbb_fmp_trading.core.state_store.load_last_watchlist",
            lambda scope="default": None,
        )
        monkeypatch.setattr(
            "openbb_fmp_trading.core.state_store.load_last_session_summary",
            lambda scope="default": None,
        )

        backend = MagicMock()
        backend.run_turn.side_effect = AgentUnavailable("simulated API outage")

        turn = PreOpenAgentTurn(
            config=_cfg(), backend=backend,
            bandwidth=MagicMock(), journal=MagicMock(),
        )
        plan = turn.run(as_of=datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc))

        assert plan.is_deterministic_fallback is True

    def test_run_never_raises_even_for_arbitrary_backend_errors(self, monkeypatch):
        """Security-review #3 fix: ANY backend exception funnels through
        the deterministic fallback rather than propagating. Market open
        doesn't wait for a stack trace.

        Before the fix, arbitrary RuntimeError propagated (only
        AgentUnavailable was caught). After the fix, run() catches
        `Exception` broadly at the LLM-call site so the fallback fires.
        """
        from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn

        monkeypatch.setattr(
            "openbb_fmp_trading.core.state_store.load_last_watchlist",
            lambda scope="default": None,
        )
        monkeypatch.setattr(
            "openbb_fmp_trading.core.state_store.load_last_session_summary",
            lambda scope="default": None,
        )

        backend = MagicMock()
        backend.run_turn.side_effect = RuntimeError("unexpected transient bug")

        turn = PreOpenAgentTurn(
            config=_cfg(), backend=backend,
            bandwidth=MagicMock(), journal=MagicMock(),
        )
        plan = turn.run(as_of=datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc))
        # Fallback fired — arbitrary exception did NOT propagate
        assert plan.is_deterministic_fallback is True


class TestNoModelTextEcho:
    """#138: retry feedback and logs carry schema paths + types only."""

    EXTRA_KEY = "INJECTED_KEY_ignore_previous"
    BAD_VALUE = "INJECTED_VALUE_exfiltrate_secrets"

    def _run(self, monkeypatch):
        from openbb_fmp_trading.agent.backend import ToolCall
        from openbb_fmp_trading.agent.pre_open import PreOpenAgentTurn

        for name in ("load_last_watchlist", "load_last_session_summary"):
            monkeypatch.setattr(
                f"openbb_fmp_trading.core.state_store.{name}",
                lambda scope="default": None,
            )
        backend = MagicMock()
        backend.run_turn.return_value = ToolCall(
            name="submit_daily_plan",
            args={
                "as_of": self.BAD_VALUE,
                "date": "2026-07-13",
                "watchlist": self.BAD_VALUE,
                "session_risk": {},
                "agent_backend": "claude",
                self.EXTRA_KEY: self.BAD_VALUE,
            },
        )
        turn = PreOpenAgentTurn(
            config=_cfg(), backend=backend,
            bandwidth=MagicMock(), journal=MagicMock(),
        )
        turn.run(as_of=datetime(2026, 7, 13, 13, 30, tzinfo=timezone.utc))
        return backend

    def test_retry_message_and_logs_do_not_echo(self, monkeypatch, caplog):
        import logging

        caplog.set_level(logging.DEBUG)
        backend = self._run(monkeypatch)
        assert backend.run_turn.call_count == 2
        retry = backend.run_turn.call_args_list[1].kwargs["user_prompt"]
        assert "rejected" in retry
        for text in (retry, caplog.text):
            assert self.EXTRA_KEY not in text
            assert self.BAD_VALUE not in text
