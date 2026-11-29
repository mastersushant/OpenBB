"""Shared input field types for the attribution story tools (#2315, #1351).

A leaf module: ``attribution`` and ``scenario_evidence`` both import from
here, so neither imports the other's models. ``attribution`` re-exports
these names unchanged.
"""

from __future__ import annotations

import math
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

__all__ = ["Trade"]

_SYMBOL = Annotated[
    str, Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9.\-^=]+$")
]


def _json_safe(value: Any) -> Any:
    """Replace NaN or infinity with text that is not a number.

    The float check then rejects it with that text as the error's input, so
    the 422 response stays valid JSON.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return f"non-finite number ({value})"
    return value


_FINITE = Annotated[float, BeforeValidator(_json_safe), Field(allow_inf_nan=False)]
_WEIGHT = Annotated[
    float, BeforeValidator(_json_safe), Field(ge=0, le=1, allow_inf_nan=False)
]
_PRICE = Annotated[float, BeforeValidator(_json_safe), Field(gt=0, allow_inf_nan=False)]


class Trade(BaseModel):
    """A share trade; negative sells."""

    model_config = ConfigDict(extra="forbid")

    symbol: _SYMBOL
    delta_shares: Annotated[
        float, BeforeValidator(_json_safe), Field(allow_inf_nan=False, ge=-1e9, le=1e9)
    ]
