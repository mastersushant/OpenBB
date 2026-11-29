# ruff: noqa: D103
"""Parameters reach FMP through the real ``Query`` / ``ProviderInterface`` path (#1306).

The router tests stub ``_dispatch``; this file does not. It builds the same
``ExtraParams`` dataclass the API builds from the merged provider fields, runs
``Query.execute`` (which filters extras by provider title and default) and
captures the REST request.

Two traps it guards:

- A ``from``/``to`` window declared by both ``fmp`` and ``fmp_cached`` must keep
  its wire alias and its ``fmp_cached`` title, or the window is dropped.
- A value equal to the merged default is filtered out, so the ``fmp_cached``
  default must equal ``fmp``'s (``limit=10``) for an explicit ``limit=10`` to
  reach FMP.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import fields, make_dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openbb_core.app.provider_interface import ProviderInterface
from openbb_core.app.query import Query
from pydantic import SecretStr
from pydantic_core import PydanticUndefined

_FIXTURES = Path(__file__).parent / "fixtures" / "fmp_rest"


def _resolved(cls: type) -> dict[str, Any]:
    """Defaults FastAPI would resolve for ``Query(...)`` fields on a request."""
    out = {}
    for field in fields(cls):
        value = getattr(field.default, "default", field.default)
        out[field.name] = None if value is PydanticUndefined else value
    return out


def _body(name: str) -> list:
    return json.loads((_FIXTURES / f"{name}.json").read_text("utf-8"))["body"]


class _Seen(list):
    """Captured requests plus the body the fake FMP answers with."""

    state: dict[str, Any]


@pytest.fixture
def seen(monkeypatch) -> _Seen:
    requests = _Seen()
    state: dict[str, Any] = {"body": b"[]"}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=state["body"])

    real = httpx.AsyncClient

    class _Client(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    requests.state = state
    return requests


async def _execute(seen_requests, model: str, body: list, **extra: Any) -> dict:
    seen_requests.state["body"] = json.dumps(body).encode()
    interface = ProviderInterface()
    standard_cls = interface.params[model]["standard"]
    standard = standard_cls(**_resolved(standard_cls))
    # FastAPI resolves the ``Query(...)`` defaults of the dataclass on a real
    # request; do the same here so only the caller's values differ.
    extra_cls = interface.params[model]["extra"]
    given = extra_cls(**{**_resolved(extra_cls), **extra})
    # Self-contained: no HOME, user_settings.json or environment involved.
    context = SimpleNamespace(
        user_settings=SimpleNamespace(
            credentials=SimpleNamespace(
                model_dump=lambda: {"fmp_cached_api_key": SecretStr("MOCK_API_KEY")}
            ),
            preferences=SimpleNamespace(model_dump=dict),
        )
    )
    choices = make_dataclass("ProviderChoices", [("provider", str)])(
        provider="fmp_cached"
    )
    await Query(
        cc=context,
        provider_choices=choices,
        standard_params=standard,
        extra_params=given,
    ).execute()
    wire = dict(seen_requests[-1].url.params)
    assert wire.pop("apikey") == "MOCK_API_KEY"
    return wire


_ROW = {"date": "2026-11-20", "sector": "Technology", "industry": "Software"}
WINDOW = {"from_date": "2026-11-10", "to_date": "2026-11-20"}
SENT = {"from": "2026-11-10", "to": "2026-11-20"}

WINDOW_CASES = [
    (
        "HistoricalSectorPerformance",
        _body("historical-sector-performance"),
        {"sector": "Technology", "exchange": "NASDAQ"},
        {"sector": "Technology", "exchange": "NASDAQ"},
    ),
    (
        "HistoricalSectorPe",
        [_ROW],
        {"sector": "Technology"},
        {"sector": "Technology"},
    ),
    (
        "HistoricalIndustryPerformance",
        [_ROW],
        {"industry": "Software"},
        {"industry": "Software"},
    ),
    (
        "HistoricalIndustryPe",
        [_ROW],
        {"industry": "Software"},
        {"industry": "Software"},
    ),
    (
        "NewsCrypto",
        _body("news-crypto"),
        {"symbols": "BTCUSD", "limit": 3},
        {"symbols": "BTCUSD", "limit": "3"},
    ),
    (
        "NewsForex",
        _body("news-crypto"),
        {"symbols": "EURUSD"},
        {"symbols": "EURUSD"},
    ),
    (
        "SecFilings8K",
        _body("sec-filings-8k"),
        {"page": 0, "limit": 3},
        {"page": "0", "limit": "3"},
    ),
    (
        "EconomicIndicators",
        _body("economic-indicators"),
        {"name": "GDP"},
        {"name": "GDP"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "body", "extra", "sent"), WINDOW_CASES, ids=[c[0] for c in WINDOW_CASES]
)
async def test_window_on_a_model_shared_with_fmp_reaches_fmp(
    model, body, extra, sent, seen
):
    wire = await _execute(seen, model, body, **extra, **WINDOW)
    assert wire == {**sent, **SENT}


@pytest.mark.parametrize("model", [c[0] for c in WINDOW_CASES])
def test_merged_window_field_keeps_its_wire_name_and_both_providers(model):
    """The merged field is titled for both providers and keeps ``from``/``to``."""
    extra = {f.name: f for f in fields(ProviderInterface().params[model]["extra"])}
    for name, alias in (("from_date", "from"), ("to_date", "to")):
        default = extra[name].default
        assert default.alias == alias, (model, name)
        assert set(default.title.split(",")) == {"fmp", "fmp_cached"}, (model, name)


FEEDS = [
    ("HouseLatest", "house-latest"),
    ("SenateLatest", "senate-latest"),
    ("NewsCryptoLatest", "news-crypto-latest"),
    ("DelistedCompanies", "delisted-companies"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "fixture"), FEEDS, ids=[f[0] for f in FEEDS])
async def test_unset_limit_and_page_are_not_sent(model, fixture, seen):
    """No limit from the caller: FMP's own page size applies, as before this PR."""
    assert await _execute(seen, model, _body(fixture)) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "fixture"), FEEDS, ids=[f[0] for f in FEEDS])
async def test_explicit_limit_equal_to_fmps_default_still_reaches_fmp(
    model, fixture, seen
):
    """``limit=10`` is fmp's default; an explicit 10 must still be forwarded."""
    assert await _execute(seen, model, _body(fixture), limit=10) == {"limit": "10"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "fixture"), FEEDS, ids=[f[0] for f in FEEDS])
async def test_explicit_page_zero_and_other_values_reach_fmp(model, fixture, seen):
    assert await _execute(seen, model, _body(fixture), page=0) == {"page": "0"}
    wire = await _execute(seen, model, _body(fixture), limit=3, page=2)
    assert wire == {"page": "2", "limit": "3"}


@pytest.mark.asyncio
async def test_8k_keeps_its_page_zero_and_forwards_an_explicit_limit(seen):
    wire = await _execute(
        seen, "SecFilings8K", _body("sec-filings-8k"), limit=10, **WINDOW
    )
    assert wire == {**SENT, "page": "0", "limit": "10"}
    unset = await _execute(seen, "SecFilings8K", _body("sec-filings-8k"), **WINDOW)
    assert unset == {**SENT, "page": "0"}


def _filtered(model: str, provider: str, **extra: Any) -> dict:
    interface = ProviderInterface()
    extra_cls = interface.params[model]["extra"]
    given = extra_cls(**{**_resolved(extra_cls), **extra})
    query = Query.__new__(Query)
    query.provider_interface = interface
    return query.filter_extra_params(given, provider)


@pytest.mark.parametrize(("model", "fixture"), FEEDS, ids=[f[0] for f in FEEDS])
@pytest.mark.parametrize("provider", ["fmp", "fmp_cached"])
def test_filter_forwards_what_the_caller_set_and_drops_what_it_did_not(
    model, fixture, provider
):
    """Both providers: unset -> nothing; explicit (even 10) -> forwarded.

    ``provider=fmp`` therefore still receives nothing for an unset limit, and its
    fetcher applies its own default of 10, exactly as before.
    """
    assert _filtered(model, provider) == {}
    assert _filtered(model, provider, limit=10) == {"limit": 10}
    assert _filtered(model, provider, limit=3, page=1) == {"limit": 3, "page": 1}


def test_fmp_still_applies_its_own_default_of_ten():
    extra = ProviderInterface().map["HouseLatest"]["fmp"]["QueryParams"]["fields"]
    assert extra["limit"].default == 10
    cached = ProviderInterface().map["HouseLatest"]["fmp_cached"]["QueryParams"]
    assert cached["fields"]["limit"].default is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "fixture", "extra"),
    [
        (
            "HistoricalSectorPerformance",
            "historical-sector-performance",
            {"sector": "T"},
        ),
        ("NewsCrypto", "news-crypto", {"symbols": "BTCUSD"}),
        ("SecFilings8K", "sec-filings-8k", {}),
        ("EconomicIndicators", "economic-indicators", {"name": "GDP"}),
    ],
    ids=["sector-history", "news-crypto", "sec-8k", "economic"],
)
async def test_python_dates_serialize_to_iso_in_the_window(model, fixture, extra, seen):
    """``datetime.date`` windows (as the fmp peers accept) reach FMP as ISO text."""
    wire = await _execute(
        seen,
        model,
        _body(fixture),
        **extra,
        from_date=dt.date(2026, 11, 10),
        to_date=dt.date(2026, 11, 20),
    )
    assert wire["from"] == "2026-11-10" and wire["to"] == "2026-11-20"
