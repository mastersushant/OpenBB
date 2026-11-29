"""Read-only replay of a techtrade journal into ``TradePlan`` objects (#157 part B).

Rebuilds the ``list[TradePlan]`` a scan / plan run produced from its journal events, without
re-running the signal chain. The journal is treated purely as data: it is parsed through the typed
payload models and nothing in it is ever executed, imported, or used to open further files.

Reconstruction: events are grouped per symbol and plans ordered by the file position of their
``signal_ranked`` event. ``signal_ranked`` gives the ``MoverSignal``; ``plan_sized`` the position size
and ``EntryExitRule``; ``order_generated`` the ``Order`` list; ``fill_simulated`` the ``Fill`` list
(matched to a symbol's plans in order); ``recommendation_built`` the final ``Recommendation`` (the
last one wins -- the post-fill rebuild follows the pre-fill one). Each ``signal_ranked`` starts a
new plan.

Path policy (:func:`resolve_replay_path`): the public command takes a path, so unlike the
in-process ``journal_context`` an *absolute* path is rejected. A relative path resolves under
``~/.openbb_platform/journals``; ``..`` traversal and symlink escapes are rejected; the file must
end in ``.ndjson`` / ``.jsonl`` and must already exist.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openbb_core_journal import JournalReader

from openbb_techtrade.engine.journaling import default_journal_dir, resolve_journal_path
from openbb_techtrade.journal_events import (
    FillSimulatedPayload,
    OrderGeneratedPayload,
    PlanSizedPayload,
    RecommendationBuiltPayload,
    SignalRankedPayload,
)
from openbb_techtrade.models import MoverSignal, TradePlan


def resolve_replay_path(journal_path: str | Path, base_dir: Path | None = None) -> Path:
    """Resolve a public replay path under the journal directory (relative only, must exist).

    Raises
    ------
    ValueError
        For an absolute path, a bad suffix, or a path escaping the journal directory.
    FileNotFoundError
        When the resolved journal file does not exist.
    """
    if Path(journal_path).is_absolute():
        raise ValueError(
            "replay journal_path must be relative to the journal directory"
        )
    resolved = resolve_journal_path(journal_path, base_dir or default_journal_dir())
    if not resolved.is_file():
        raise FileNotFoundError(f"journal not found: {journal_path!s}")
    return resolved


def _new_state(signal: MoverSignal) -> dict[str, Any]:
    return {
        "signal": signal,
        "orders": [],
        "fills": [],
        "sized": None,
        "recommendation": None,
        "closed": False,
    }


def _fill_target(states: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the earliest plan of a symbol still awaiting its post-fill rebuild.

    ``scan`` simulates plans in order, emitting each plan's fills then its ``filled=True``
    recommendation; the same symbol can appear in several segments, so fills are matched to plans
    in that order (only plans that carry orders are ever simulated).
    """
    for state in states:
        if state["orders"] and not state["closed"]:
            return state
    return None


def replay_events(path: Path) -> list[TradePlan]:
    """Rebuild the ``TradePlan`` list from the journal file at an already-validated ``path``."""
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    ordered: list[dict[str, Any]] = []
    for event in JournalReader(path).stream():
        kind = event.event_type
        payload = event.payload
        if kind == "signal_ranked":
            signal = SignalRankedPayload.model_validate(payload).signal
            state = _new_state(signal)
            by_symbol.setdefault(signal.symbol, []).append(state)
            ordered.append(state)
            continue
        symbol = payload.get("symbol")
        states = by_symbol.get(symbol) if isinstance(symbol, str) else None
        if not states:
            continue
        if kind == "plan_sized":
            states[-1]["sized"] = PlanSizedPayload.model_validate(payload)
        elif kind == "order_generated":
            states[-1]["orders"].append(
                OrderGeneratedPayload.model_validate(payload).order
            )
        elif kind == "fill_simulated":
            target = _fill_target(states)
            if target is not None:
                target["fills"].append(
                    FillSimulatedPayload.model_validate(payload).fill
                )
        elif kind == "recommendation_built":
            rec = RecommendationBuiltPayload.model_validate(payload)
            target = _fill_target(states) if rec.filled else states[-1]
            if target is not None:
                target["recommendation"] = rec.recommendation
                target["closed"] = target["closed"] or rec.filled
    return [
        TradePlan(
            symbol=s["signal"].symbol,
            segment=s["signal"].segment,
            as_of=s["sized"].as_of,
            signal=s["signal"],
            rule=s["sized"].rule,
            position_size=s["sized"].position_size,
            orders=s["orders"],
            simulated_fills=s["fills"],
            recommendation=s["recommendation"],
        )
        for s in ordered
        if s["sized"] is not None and s["recommendation"] is not None
    ]


def replay_plans(
    journal_path: str | Path, base_dir: Path | None = None
) -> list[TradePlan]:
    """Replay the journal at ``journal_path`` (public path policy) into ``TradePlan`` objects."""
    return replay_events(resolve_replay_path(journal_path, base_dir))
