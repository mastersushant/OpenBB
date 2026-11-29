"""Regression test for gh-200: sentiment router imports and its return type resolves."""

from __future__ import annotations

import inspect
import typing


def test_sentiment_router_imports_and_return_annotation_resolves() -> None:
    """OBBject[SentimentRollupResult] must resolve (no NameError)."""
    from openbb_portfolio_intel.routers import (  # pylint: disable=import-outside-toplevel
        news_sentiment_router as nsr,
    )

    funcs = [
        f
        for f in vars(nsr).values()
        if inspect.isfunction(f)
        and "SentimentRollupResult" in str(getattr(f, "__annotations__", {}))
    ]
    assert funcs, "no command returning SentimentRollupResult found"
    for f in funcs:
        assert "SentimentRollupResult" in str(typing.get_type_hints(f)["return"])
