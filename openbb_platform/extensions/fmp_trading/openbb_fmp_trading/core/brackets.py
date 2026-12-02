"""Bracket (OCO) exit state for an entry's protective legs (#1465).

TechTrade's ``materialize_orders`` returns a plan's entry leg plus its
contingent exits: ``exit_stop`` (stop order), ``exit_target`` (limit order)
and ``exit_time`` (market order after ``time_stop_bars`` bars). This module
only holds the state that ties those legs to one filled entry. Every fill
decision (does the bar trigger the leg, and at what price) stays with the
broker (``PaperBroker.submit``); every order still goes through
``IntradaySession._process_signal`` (G3 / NG2, the broker chokepoint).

Semantics, mirroring TechTrade's ``simulate`` walk:

* A bracket is armed only after the entry FILLED; an unfilled or vetoed
  entry arms nothing.
* The bar the entry filled on is bar 1 of the holding window but is never
  evaluated for exits: exits start on the next closed bar (no same-bar
  ambiguity, #1465).
* On each later closed bar the legs are tried in :data:`LEG_ORDER`: stop,
  then target, then (once the window reaches ``time_stop_bars`` bars,
  counting the entry bar) the time exit at that bar's open. Stop first is
  TechTrade's conservative stop-wins tie-break when one bar touches both.
* The first leg that fills completes the bracket; its siblings are
  cancelled. An exit never closes more than the session's open position.
* ``exit_signal`` is not armed: it has no price trigger (TechTrade's
  ``simulate`` skips it too); opposite-signal exits are a separate path.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

#: Exit intents a bracket arms, in the order they are tried on each bar.
LEG_ORDER: tuple[str, ...] = ("exit_stop", "exit_target", "exit_time")
#: Entry intents whose fill arms a bracket.
ENTRY_INTENTS = frozenset({"entry", "entry_limit"})


@dataclass
class Bracket:
    """The armed exit legs of one filled entry.

    ``legs`` maps intent to order (already sized to the entry fill).
    ``bars_held`` counts the holding window in bars, the entry bar being 1.
    ``last_bar_ts`` is the start time of the newest bar already evaluated.
    """

    symbol: str
    legs: dict[str, Any]
    time_stop_bars: int | None
    last_bar_ts: datetime | None
    bars_held: int = 1

    def due_legs(self) -> list[Any]:
        """Return the legs to try on the current bar, in :data:`LEG_ORDER`."""
        due = []
        for intent in LEG_ORDER:
            leg = self.legs.get(intent)
            if leg is None:
                continue
            if intent == "exit_time" and (
                self.time_stop_bars is None or self.bars_held < self.time_stop_bars
            ):
                continue
            due.append(leg)
        return due

    def is_new(self, start: datetime | None) -> bool:
        """Return True when a bar starting at ``start`` was not evaluated yet."""
        if start is None:
            return False
        return self.last_bar_ts is None or start > self.last_bar_ts


def bar_start(candle: Any) -> datetime | None:
    """Return a bar's start time (``IntradayBar.ts`` or a dict's ``ts`` / ``timestamp``)."""
    raw = (
        candle.get("ts", candle.get("timestamp"))
        if isinstance(candle, dict)
        else getattr(candle, "ts", None)
    )
    return raw if isinstance(raw, datetime) else None
