"""Router for ``obb.fmp_trading.market_snapshot`` (P4.1).

Returns a bare ``OBBject`` (never ``OBBject[MarketSnapshot]``).
"""

# from __future__ import annotations  # removed: breaks FastAPI OBBject resolution (#824)

from typing import Literal

from openbb_core.app.model.example import APIEx
from openbb_core.app.model.obbject import OBBject
from openbb_core.app.router import Router

from openbb_fmp_trading.core.market_snapshot import build_snapshot

router = Router(prefix="")


@router.command(
    methods=["GET"],
    examples=[APIEx(parameters={"top_n": 10, "include": ["gainers", "losers"]})],
)
def market_snapshot(  # pylint: disable=R0913,R0917
    top_n: int = 10,
    include: list[Literal["gainers", "losers", "actives"]] | None = None,
    volatility_threshold_pct: float | None = None,
    sector_rollup: bool = False,
    exchange: str = "NASDAQ",
) -> OBBject:
    """Unified gainers/losers/actives snapshot with sentiment and top movers."""
    snap = build_snapshot(
        top_n=top_n,
        include=include,
        volatility_threshold_pct=volatility_threshold_pct,
        sector_rollup=sector_rollup,
        exchange=exchange,
    )
    return OBBject(results=snap.model_dump(mode="json"))
