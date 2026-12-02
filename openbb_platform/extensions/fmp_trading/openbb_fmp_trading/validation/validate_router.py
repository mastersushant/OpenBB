"""Router for ``obb.fmp_trading.validate`` (P6.1).

Returns a bare ``OBBject`` (never ``OBBject[ValidationReport]``). The provider is
always ``fmp_cached``. ``openbb_backtest`` is imported lazily by the bridge: with
the ``[validation]`` extra missing the command raises
``FmpTradingDependencyError`` with a ``pip install`` hint.
"""

# from __future__ import annotations  # removed: breaks FastAPI OBBject resolution (#824)

from datetime import date
from decimal import Decimal
from typing import Literal

from openbb_core.app.model.example import APIEx
from openbb_core.app.model.obbject import OBBject
from openbb_core.app.router import Router

from openbb_fmp_trading.validation.backtest_bridge import (
    DEFAULT_ENTRY_THRESHOLD,
    PROVIDER,
    BacktestBridge,
)

router = Router(prefix="")


@router.command(
    methods=["GET"],
    examples=[
        APIEx(
            description="Walk-forward validation of the trend_follow preset.",
            parameters={
                "preset": "trend_follow",
                "symbols": "SPY,QQQ",
                "start_date": "2026-01-02",
                "end_date": "2026-06-30",
                "method": "wfo",
            },
        )
    ],
)
def validate(  # pylint: disable=R0913,R0917
    preset: str,
    symbols: str,
    start_date: date,
    end_date: date,
    method: Literal["wfo", "cpcv"] = "wfo",
    entry_threshold: float = float(DEFAULT_ENTRY_THRESHOLD),
    provider: str = PROVIDER,
) -> OBBject:
    """Test a confluence preset for overfitting (WFO/CPCV, PBO, Deflated Sharpe).

    ``symbols`` is comma-separated. Requires the ``[validation]`` extra:
    ``pip install 'openbb-fmp-trading[validation]'``.
    """
    report = BacktestBridge(provider=provider).validate(
        preset=preset,
        symbols=[s for s in symbols.split(",") if s.strip()],
        start_date=start_date,
        end_date=end_date,
        method=method,
        entry_threshold=Decimal(str(entry_threshold)),
    )
    return OBBject(results=report.to_dict())
