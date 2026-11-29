"""Unit tests for the market_snapshot builder and router (#141).

Fixtures mirror ``EquityPerformanceData`` as the fmp provider emits it:
``percent_change`` is a FRACTION (0.052 == 5.2%), ``name`` may be None and
``volume`` may be a float. No live calls: discovery/profile are injected.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from openbb_fmp_trading.core.market_snapshot import build_snapshot
from openbb_fmp_trading.routers import snapshot_router as sr


def _row(symbol, price, pct_fraction, volume=1_000_000.0, name="Co", change=0.5):
    return SimpleNamespace(
        symbol=symbol, name=name, price=price, change=change,
        percent_change=pct_fraction, volume=volume, exchange="NASDAQ",
    )


class _Discovery:
    def __init__(self, gainers=(), losers=(), active=()):
        self._d = {"gainers": gainers, "losers": losers, "active": active}
        self.providers = []

    def _call(self, key, provider=None):
        self.providers.append(provider)
        return SimpleNamespace(results=list(self._d[key]))

    def gainers(self, provider=None):
        return self._call("gainers", provider)

    def losers(self, provider=None):
        return self._call("losers", provider)

    def active(self, provider=None):
        return self._call("active", provider)


def _disc():
    return _Discovery(
        gainers=[_row("TSLA", 250.1, 0.081), _row("AAPL", 180.25, 0.052),
                 _row("MSFT", 400.0, 0.03, name=None)],
        losers=[_row("ABC", 10.0, -0.12), _row("XYZ", 50.0, -0.061)],
        active=[_row("NVDA", 900.5, 0.01, volume=5e7)],
    )


def test_unifies_and_converts_fraction_to_percent():
    d = _disc()
    snap = build_snapshot(top_n=10, discovery_client=d)
    assert [m.type for m in snap.movers].count("gainer") == 3
    assert len(snap.movers) == 6
    tsla = next(m for m in snap.movers if m.symbol == "TSLA")
    assert tsla.change_pct == pytest.approx(8.1)
    assert tsla.price == Decimal("250.1")
    assert next(m for m in snap.movers if m.symbol == "MSFT").name == "MSFT"
    assert next(m for m in snap.movers if m.symbol == "NVDA").volume == 50_000_000
    assert set(d.providers) == {"fmp_cached"}


def test_top_n_limits_each_category():
    snap = build_snapshot(top_n=1, include=["gainers", "losers"],
                          discovery_client=_disc())
    assert len(snap.movers) == 2


def test_sentiment_and_top_movers():
    snap = build_snapshot(include=["gainers", "losers"], discovery_client=_disc())
    assert snap.sentiment_ratio == 1.5
    assert snap.top_gainer.symbol == "TSLA"
    assert snap.top_loser.symbol == "ABC"


def test_volatility_filter_uses_percent_units():
    snap = build_snapshot(include=["gainers", "losers"],
                          volatility_threshold_pct=5.0, discovery_client=_disc())
    assert {m.symbol for m in snap.volatile_movers} == {"TSLA", "AAPL", "ABC", "XYZ"}


def test_sector_rollup_and_loud_profile_failure():
    def profile(symbol, provider=None):
        if symbol == "AAPL":
            raise RuntimeError("boom")
        return SimpleNamespace(results=[SimpleNamespace(sector="Technology")])

    with pytest.warns(UserWarning, match="AAPL"):
        snap = build_snapshot(include=["gainers"], sector_rollup=True,
                              discovery_client=_disc(), profile_client=profile)
    assert snap.sector_breakdown == {"Technology": 2}


def test_truly_empty_feed_gives_empty_snapshot():
    snap = build_snapshot(discovery_client=_Discovery())
    assert snap.movers == [] and snap.sentiment_ratio == 0.0
    assert snap.top_gainer is None and snap.top_loser is None


def test_unusable_rows_warn_and_all_unusable_raises():
    bad = _row("BAD", None, None)
    with pytest.warns(UserWarning, match="BAD"):
        snap = build_snapshot(include=["gainers"],
                              discovery_client=_Discovery(gainers=[bad, _row("OK", 1.0, 0.01)]))
    assert [m.symbol for m in snap.movers] == ["OK"]
    with pytest.raises(ValueError, match="unusable"):
        build_snapshot(include=["gainers"], discovery_client=_Discovery(gainers=[bad]))


def test_router_returns_bare_obbject_json(monkeypatch):
    monkeypatch.setattr(sr, "build_snapshot",
                        lambda **kw: build_snapshot(discovery_client=_disc(), **kw))
    out = sr.market_snapshot(top_n=5, include=["gainers"])
    assert out.results["top_gainer"]["symbol"] == "TSLA"
    assert out.results["as_of"]
    assert sr.router.prefix == ""
