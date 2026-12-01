"""Read-only replay of a techtrade journal into ``TradePlan`` objects (#157 part B).

Rebuilds the ``list[TradePlan]`` a scan / plan run produced from its journal events, without
re-running the signal chain. The journal is treated purely as data: it is parsed through the typed
payload models and nothing in it is ever executed, imported, or used to open further files.

Reconstruction: every plan-level event carries a ``plan_id`` (``segment:symbol``), so events are
correlated by id, never by symbol position. ``signal_ranked`` starts a plan and gives the
``MoverSignal``; ``plan_sized`` the position size and ``EntryExitRule``; ``order_generated`` the
``Order`` list; ``fill_simulated`` the ``Fill`` list; ``recommendation_built`` the final
``Recommendation`` (the last one wins -- the post-fill rebuild follows the pre-fill one). A scan
journals a final ``scan_completed`` event listing the plan ids it returned, in order; replay returns
exactly those plans (flat plans and plans cut by ``limit`` are therefore not returned). Without that
event (a plain ``plan`` run) all complete plans are returned in journal order. A journal file
reused across runs replays only its last run (the writer appends; runs differ by ``session_id``).
A journal with no events at all is refused; one with events but no plans replays as ``[]``.

Errors raised here carry fixed, generic messages: no absolute path and no journal content ever
reaches a caller; details are logged at debug level only (and never include content).

Path policy (:func:`resolve_replay_path`): the public command takes a path, so unlike the
in-process ``journal_context`` an *absolute* path is rejected. A relative path resolves under
``~/.openbb_platform/journals``; ``..`` traversal and symlink escapes are rejected; the file must
end in ``.ndjson`` / ``.jsonl`` and must already exist.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from openbb_core_journal import JournalReader, SchemaVersionError
from pydantic import ValidationError

from openbb_techtrade.engine.journaling import default_journal_dir, resolve_journal_path
from openbb_techtrade.journal_events import (
    FillSimulatedPayload,
    OrderGeneratedPayload,
    PlanSizedPayload,
    RecommendationBuiltPayload,
    ScanCompletedPayload,
    SignalRankedPayload,
)
from openbb_techtrade.models import MoverSignal, TradePlan

_log = logging.getLogger(__name__)

_PLAN_EVENT_TYPES = frozenset(
    {
        "signal_ranked",
        "plan_sized",
        "order_generated",
        "fill_simulated",
        "recommendation_built",
    }
)


def resolve_replay_path(journal_path: str | Path, base_dir: Path | None = None) -> Path:
    """Resolve a public replay path under the journal directory (relative only, must exist).

    Raises
    ------
    ValueError
        For an absolute path, a bad suffix, or a path escaping the journal directory (generic
        message, no path echoed).
    FileNotFoundError
        When the resolved journal file does not exist (generic message).
    """
    if Path(journal_path).is_absolute():
        _log.debug("replay: absolute journal path rejected")
        raise ValueError("invalid journal path")
    try:
        resolved = resolve_journal_path(journal_path, base_dir or default_journal_dir())
    except (ValueError, OSError) as exc:
        _log.debug("replay: journal path rejected (%s)", type(exc).__name__)
        raise ValueError("invalid journal path") from None
    if not resolved.is_file():
        _log.debug("replay: journal file not found")
        raise FileNotFoundError("journal not found")
    return resolved


class _PredatesReplay(Exception):
    """Plan event without a ``plan_id`` (journal written before plan ids)."""


class _Inconsistent(Exception):
    """Duplicate plan id or a scan selection naming an unknown plan."""


_PREDATES_MSG = "journal predates replay support; re-run the scan with journaling"


def _new_state(signal: MoverSignal) -> dict[str, Any]:
    return {"signal": signal, "orders": [], "fills": [], "sized": None, "rec": None}


def _apply(
    kind: str,
    payload: dict[str, Any],
    plans: dict[str, dict[str, Any]],
) -> None:
    """Fold one plan-level event into ``plans`` (keyed by ``plan_id``)."""
    plan_id = payload.get("plan_id")
    if not isinstance(plan_id, str):
        raise _PredatesReplay
    if kind == "signal_ranked":
        if plan_id in plans:
            raise _Inconsistent
        plans[plan_id] = _new_state(SignalRankedPayload.model_validate(payload).signal)
        return
    state = plans.get(plan_id)
    if state is None:
        return
    if kind == "plan_sized":
        state["sized"] = PlanSizedPayload.model_validate(payload)
    elif kind == "order_generated":
        state["orders"].append(OrderGeneratedPayload.model_validate(payload).order)
    elif kind == "fill_simulated":
        state["fills"].append(FillSimulatedPayload.model_validate(payload).fill)
    elif kind == "recommendation_built":
        state["rec"] = RecommendationBuiltPayload.model_validate(payload).recommendation


def _build(state: dict[str, Any]) -> TradePlan | None:
    if state["sized"] is None or state["rec"] is None:
        return None
    return TradePlan(
        symbol=state["signal"].symbol,
        segment=state["signal"].segment,
        as_of=state["sized"].as_of,
        signal=state["signal"],
        rule=state["sized"].rule,
        position_size=state["sized"].position_size,
        orders=state["orders"],
        simulated_fills=state["fills"],
        recommendation=state["rec"],
    )


def replay_events(path: Path) -> list[TradePlan]:
    """Rebuild the ``TradePlan`` list from the journal file at an already-validated ``path``.

    Raises
    ------
    ValueError
        For an unsupported schema version, an unreadable journal, or a malformed event; the
        message is generic and never contains a path or journal content.
    """
    plans: dict[str, dict[str, Any]] = {}
    selection: list[str] | None = None
    selection_position = 0
    position = 0
    run_id: str | None = None
    try:
        for position, event in enumerate(JournalReader(path).stream(), start=1):
            is_scan = event.event_type == "scan_completed"
            if not (is_scan or event.event_type in _PLAN_EVENT_TYPES):
                continue
            # The writer appends, so a reused file holds several runs; only the
            # last run (its session_id) is replayed -- a new id restarts state.
            if event.session_id != run_id:
                run_id = event.session_id
                plans, selection = {}, None
            if is_scan:
                selection = ScanCompletedPayload.model_validate(event.payload).plan_ids
                selection_position = position
            else:
                _apply(event.event_type, event.payload, plans)
    except _PredatesReplay:
        _log.debug("replay: plan event without plan_id at position %d", position)
        raise ValueError(_PREDATES_MSG) from None
    except _Inconsistent:
        _log.debug("replay: inconsistent journal at position %d", position)
        raise ValueError(f"malformed journal event at position {position}") from None
    except SchemaVersionError:
        _log.debug("replay: unsupported journal schema version")
        raise ValueError("unsupported journal schema version") from None
    except ValidationError as exc:
        _log.debug("replay: malformed event %d (%s)", position, type(exc).__name__)
        raise ValueError(f"malformed journal event at position {position}") from None
    except OSError as exc:
        _log.debug("replay: journal unreadable (%s)", type(exc).__name__)
        raise ValueError("journal could not be read") from None
    if position == 0:
        raise ValueError("journal contains no events")
    if selection is not None and any(i not in plans for i in selection):
        _log.debug("replay: scan selection names an unknown plan")
        raise ValueError(f"malformed journal event at position {selection_position}")
    ids = list(plans) if selection is None else selection
    built = (_build(plans[i]) for i in ids)
    return [plan for plan in built if plan is not None]


def replay_plans(
    journal_path: str | Path, base_dir: Path | None = None
) -> list[TradePlan]:
    """Replay the journal at ``journal_path`` (public path policy) into ``TradePlan`` objects."""
    return replay_events(resolve_replay_path(journal_path, base_dir))
