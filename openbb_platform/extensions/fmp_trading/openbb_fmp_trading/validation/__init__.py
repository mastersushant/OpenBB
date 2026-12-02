"""Optional validation subpackage (``[validation]`` extra -> ``openbb-backtest``).

Importing this package is always safe: ``openbb_backtest`` is imported lazily,
inside :meth:`BacktestBridge.validate`, never at module import time.
"""

from openbb_fmp_trading.validation.backtest_bridge import (
    BacktestBridge,
    FmpTradingDependencyError,
    FmpTradingValidationError,
    ValidationReport,
)

__all__ = [
    "BacktestBridge",
    "FmpTradingDependencyError",
    "FmpTradingValidationError",
    "ValidationReport",
]
