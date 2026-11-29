"""market_snapshot builder: unified gainers/losers/actives (P4.1, PRD §4.2).

Pure fan-out over ``obb.equity.discovery.{gainers,losers,active}``. The provider
is always ``fmp_cached``. The discovery and profile clients are injectable so
unit tests never touch the network.

The fmp provider reports ``percent_change`` as a FRACTION (0.052 == 5.2%);
``MoverRow.change_pct`` and ``volatility_threshold_pct`` are in percent units.
Unusable rows are never dropped silently: they warn, and a category whose rows
are all unusable raises.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from openbb_fmp_trading.models.snapshot import MarketSnapshot, MoverRow

PROVIDER = "fmp_cached"
_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("gainers", "gainers", "gainer"),
    ("losers", "losers", "loser"),
    ("actives", "active", "active"),
)


def _to_mover_row(row: Any, mover_type: str) -> MoverRow:
    """Coerce one discovery row; raises ValueError/TypeError when unusable."""
    price, pct = row.price, row.percent_change
    if price is None or pct is None:
        raise ValueError("missing price or percent_change")
    symbol = row.symbol
    return MoverRow(
        symbol=symbol,
        type=mover_type,  # type: ignore[arg-type]
        name=getattr(row, "name", None) or symbol,
        price=Decimal(str(price)),
        change=Decimal(str(getattr(row, "change", None) or 0)),
        change_pct=float(pct) * 100.0,
        volume=int(getattr(row, "volume", None) or 0),
    )


def _fetch_category(
    client: Any, method: str, mover_type: str, top_n: int
) -> list[MoverRow]:
    raw = list(getattr(client, method)(provider=PROVIDER).results)[:top_n]
    rows: list[MoverRow] = []
    for row in raw:
        try:
            rows.append(_to_mover_row(row, mover_type))
        except (ValueError, TypeError, AttributeError) as exc:
            warnings.warn(
                f"market_snapshot: skipped unusable {mover_type} row "
                f"{getattr(row, 'symbol', '?')!r}: {exc}",
                UserWarning,
                stacklevel=3,
            )
    if raw and not rows:
        raise ValueError(
            f"market_snapshot: all {len(raw)} {mover_type} rows were unusable"
        )
    return rows


def _default_profile_client() -> Callable[..., Any]:
    from openbb import obb  # pylint: disable=import-outside-toplevel

    # obb is a dynamic router tree; mypy sees a BaseApp | Extensions union.
    return lambda symbol, provider=PROVIDER: obb.equity.profile(  # type: ignore[union-attr]
        symbol=symbol, provider=provider
    )


def build_snapshot(  # pylint: disable=R0913,R0917,R0914
    top_n: int = 10,
    include: list[Literal["gainers", "losers", "actives"]] | None = None,
    volatility_threshold_pct: float | None = None,
    sector_rollup: bool = False,
    exchange: str = "NASDAQ",  # pylint: disable=unused-argument
    discovery_client: Any = None,
    profile_client: Callable[..., Any] | None = None,
) -> MarketSnapshot:
    """Build a ``MarketSnapshot``; ``discovery_client``/``profile_client`` inject."""
    include = include or ["gainers", "losers", "actives"]
    if discovery_client is None:
        from openbb import obb  # pylint: disable=import-outside-toplevel

        discovery_client = obb.equity.discovery  # type: ignore[union-attr]

    movers: list[MoverRow] = []
    for key, method, mover_type in _CATEGORIES:
        if key in include:
            movers.extend(_fetch_category(discovery_client, method, mover_type, top_n))

    if sector_rollup and movers:
        profile_client = profile_client or _default_profile_client()
        for m in movers:
            try:
                m.sector = (
                    profile_client(symbol=m.symbol, provider=PROVIDER).results[0].sector
                )
            except Exception as exc:  # pylint: disable=broad-except
                warnings.warn(
                    f"market_snapshot: sector lookup failed for {m.symbol}: {exc}",
                    UserWarning,
                    stacklevel=2,
                )

    gainers = [m for m in movers if m.type == "gainer"]
    losers = [m for m in movers if m.type == "loser"]
    breakdown: dict[str, int] | None = None
    if sector_rollup:
        breakdown = {}
        for m in movers:
            if m.sector:
                breakdown[m.sector] = breakdown.get(m.sector, 0) + 1

    return MarketSnapshot(
        as_of=datetime.now(timezone.utc),
        movers=movers,
        sentiment_ratio=(
            len(gainers) / max(len(losers), 1) if gainers or losers else 0.0
        ),
        top_gainer=max(gainers, key=lambda m: m.change_pct) if gainers else None,
        top_loser=min(losers, key=lambda m: m.change_pct) if losers else None,
        sector_breakdown=breakdown,
        volatile_movers=(
            None
            if volatility_threshold_pct is None
            else [m for m in movers if abs(m.change_pct) > volatility_threshold_pct]
        ),
    )
