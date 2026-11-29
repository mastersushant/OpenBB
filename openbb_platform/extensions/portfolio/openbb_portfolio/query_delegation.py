"""Workspace ``/query`` delegation gate for the HFP profile (#1343).

The Workspace agent routes in :mod:`openbb_portfolio.copilot` stream answers
from an external Copilot model. In the Hermes Financial Planning (HFP)
production profile that independent external-provider loop is forbidden, and
the future proxy-to-Hermes adapter is not qualified yet, so query delegation
is explicitly disabled there.

* ``OPENBB_WORKSPACE_QUERY_PROFILE`` only *selects* a profile: unset or
  ``legacy`` keeps the existing behaviour, ``hfp`` is the HFP profile, and any
  other value fails closed. It can make things stricter, never enable
  delegation.
* :data:`HERMES_DELEGATION_QUALIFIED` is a reviewed code constant. Only a
  reviewed PR that also lands the Hermes adapter and its qualification
  evidence may change it; no env var, settings file, request field or agent
  tool reads or writes it.

There is no fallback model: when the gate is closed the route answers with a
closed-vocabulary code and nothing else runs.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

PROFILE_ENV: Final = "OPENBB_WORKSPACE_QUERY_PROFILE"
PROFILE_LEGACY: Final = "legacy"
PROFILE_HFP: Final = "hfp"
PROFILE_UNKNOWN: Final = "unknown"

# Reviewed qualification flag. Changing it requires a reviewed PR that also
# lands the Hermes query adapter and its live qualification evidence.
HERMES_DELEGATION_QUALIFIED: Final = False

CODE_DISABLED: Final = "query_delegation_disabled"
REASON_UNQUALIFIED: Final = "hermes_adapter_unqualified"
REASON_PROFILE_UNKNOWN: Final = "profile_unknown"


@dataclass(frozen=True)
class QueryDecision:
    """Outcome of the gate: which profile, and whether ``/query`` may run."""

    profile: str
    enabled: bool
    code: str | None = None
    reason: str | None = None

    def denial(self) -> dict[str, str]:
        """Return the closed-vocabulary error body (no request content)."""
        return {
            "error": self.code or CODE_DISABLED,
            "reason": self.reason or REASON_UNQUALIFIED,
            "profile": self.profile,
        }


def decide(env: Mapping[str, str] | None = None) -> QueryDecision:
    """Decide whether Workspace ``/query`` delegation may run in this process."""
    source = os.environ if env is None else env
    raw = source.get(PROFILE_ENV, "").strip().casefold()
    if raw in ("", PROFILE_LEGACY):
        return QueryDecision(profile=PROFILE_LEGACY, enabled=True)
    if raw == PROFILE_HFP:
        # Even with HERMES_DELEGATION_QUALIFIED flipped, this tree has no
        # Hermes adapter to delegate to, so the HFP profile stays closed; the
        # reviewed PR that lands the adapter replaces this branch.
        return QueryDecision(
            profile=PROFILE_HFP,
            enabled=False,
            code=CODE_DISABLED,
            reason=REASON_UNQUALIFIED,
        )
    return QueryDecision(
        profile=PROFILE_UNKNOWN,
        enabled=False,
        code=CODE_DISABLED,
        reason=REASON_PROFILE_UNKNOWN,
    )


__all__ = [
    "CODE_DISABLED",
    "HERMES_DELEGATION_QUALIFIED",
    "PROFILE_ENV",
    "PROFILE_HFP",
    "PROFILE_LEGACY",
    "QueryDecision",
    "REASON_PROFILE_UNKNOWN",
    "REASON_UNQUALIFIED",
    "decide",
]
