"""Per-session GICS sector lookup for the G5 sector-cap gate (#1464).

TechTrade's segment map (``GICS_SECTOR_ETFS``) holds no symbol-to-sector
membership, so the sector comes from the fmp_cached equity profile instead.
One lookup per symbol per session: the result, including "unresolved", is
cached, so a later tick never re-fetches. An unresolved sector stays ``None``
(G5 then skips) and is logged once per symbol.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

PROVIDER = "fmp_cached"


def _default_profile_fetcher(symbol: str) -> Any:
    from openbb import obb  # pylint: disable=import-outside-toplevel

    # obb is a dynamic router tree; mypy sees a BaseApp | Extensions union.
    return obb.equity.profile(symbol=symbol, provider=PROVIDER)  # type: ignore[union-attr]


class SectorResolver:
    """Resolve and cache the GICS sector per symbol for one session."""

    def __init__(self, profile_fetcher: Callable[[str], Any] | None = None) -> None:
        self._fetch = profile_fetcher or _default_profile_fetcher
        self._cache: dict[str, str | None] = {}

    def __call__(self, symbol: str) -> str | None:
        """Return the sector for ``symbol``, or ``None`` if unresolved."""
        if symbol in self._cache:
            return self._cache[symbol]
        sector: str | None = None
        try:
            sector = self._fetch(symbol).results[0].sector or None
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("sector unresolved for %s, G5 will skip it: %s", symbol, exc)
        else:
            if sector is None:
                logger.warning("sector unresolved for %s, G5 will skip it", symbol)
        self._cache[symbol] = sector
        return sector


def session_sector_resolver(session: Any) -> SectorResolver:
    """Return the session's :class:`SectorResolver`, creating it on first use."""
    state = vars(session)
    resolver = state.get("_sector_resolver")
    if not isinstance(resolver, SectorResolver):
        resolver = SectorResolver()
        state["_sector_resolver"] = resolver
    return resolver
