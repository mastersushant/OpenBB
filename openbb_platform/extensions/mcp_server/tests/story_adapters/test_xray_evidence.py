"""Look-through x-ray: risk attribution, catalysts and evidence (#1348, HFP-P10).

Every tool runs through FastAPI over the real engines; only the provider seams
(``analytics._nport_rows`` and ``xray_evidence._calendar_rows``) are replaced
with the synthetic fixture. Expected values come from the hand derivations in
``fixtures/lookthrough_xray_expected.json`` (plan.md section 2), never from
running the code under test.
"""

# pylint: disable=redefined-outer-name,unused-argument

import json
import logging
import math
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_fmp.models.calendar_dividend import FMPCalendarDividendData
from openbb_fmp.models.calendar_earnings import FMPCalendarEarningsData
from openbb_fmp.models.calendar_splits import FMPCalendarSplitsData
from openbb_mcp_server.story_adapters import analytics, xray_evidence
from openbb_mcp_server.story_adapters.analytics import compose_story_analytics_app
from openbb_portfolio_intel.routers import events_router

PREFIX = "/api/v1/story/analytics"
FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "lookthrough_xray_expected.json").read_text(
        encoding="utf-8"
    )
)
INPUTS, EXPECTED, AS_OF = FIXTURE["inputs"], FIXTURE["expected"], FIXTURE["as_of"]
LOGGER = "openbb_mcp_server.story_adapters.xray_evidence"


def _series():
    rows = INPUTS["hadamard"]
    return [
        {
            "symbol": r["symbol"],
            "as_of": r["as_of"],
            "values": [r["scale"] * v for v in rows[r["row"]]],
        }
        for r in INPUTS["returns"]
    ]


class Seams:
    """Fixture-backed provider seams that count their calls."""

    def __init__(self):
        self.calls: list[str] = []

    def nport_rows(self, symbol):
        """Return the fixture's N-PORT rows; non-filers raise the sentinel."""
        self.calls.append(f"nport:{symbol}")
        if symbol in INPUTS["nport_unavailable"]:
            raise analytics.NportUnavailable(f"{symbol}: not an N-PORT filer")
        return [dict(r) for r in INPUTS["nport"][symbol]]

    def calendar_rows(self, kind, start, end):
        """Return the fixture's calendar rows; a feed marked ``raises`` raises."""
        self.calls.append(f"calendar:{kind}")
        rows = INPUTS["calendar"][kind]
        if rows == "raises":
            raise RuntimeError(f"{kind} calendar outage")
        return [dict(r) for r in rows]


@pytest.fixture
def seams(monkeypatch):
    """Install the counted fixture seams."""
    fake = Seams()
    monkeypatch.setattr(analytics, "_nport_rows", fake.nport_rows)
    monkeypatch.setattr(xray_evidence, "_calendar_rows", fake.calendar_rows)
    return fake


@pytest.fixture
def client(seams):
    """Return a test client over the composed story analytics routes."""
    return TestClient(compose_story_analytics_app(FastAPI()))


def _post(client, path, body):
    response = client.post(f"{PREFIX}/{path}", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _effective(client):
    return _post(
        client,
        "basket/effective_positions",
        {
            "basket": INPUTS["basket"],
            "equity_etfs": INPUTS["equity_etfs"],
            "commodity_trusts": INPUTS["commodity_trusts"],
        },
    )


def _risk(client, returns=None):
    return _post(
        client,
        "risk_contribution",
        {
            "as_of": AS_OF,
            "weights": INPUTS["basket"],
            "returns": _series() if returns is None else returns,
        },
    )


def _catalysts(client):
    symbols = [p["symbol"] for p in INPUTS["basket"]]
    return _post(client, "catalysts", {"as_of": AS_OF, "symbols": symbols})


def _all(client):
    effective = _effective(client)
    weights = {p["key"]: p["weight"] for p in effective["positions"]}
    concentration = _post(client, "concentration", {"weights": weights})
    return effective, concentration, _risk(client), _catalysts(client)


# --- T01: values equal the hand-derived fixture ---------------------------


def test_effective_positions_and_nport_period_match_fixture(client, seams):
    """Look-through ranks as derived; the fund's N-PORT period is reported."""
    body = _effective(client)
    ranked = [[p["key"], pytest.approx(p["weight"])] for p in body["positions"]]
    assert ranked == EXPECTED["effective"]["positions"]
    assert body["non_nport"] == EXPECTED["effective"]["non_nport"]
    assert (
        sorted(o["symbol"] for o in body["opaque"]) == EXPECTED["effective"]["opaque"]
    )
    assert [[f["symbol"], f["period_ending"]] for f in body["nport_as_of"]] == (
        EXPECTED["effective"]["nport_as_of"]
    )
    assert sorted(seams.calls) == ["nport:SYN-ETF", "nport:SYN-NOFILE"]


def test_concentration_matches_fixture(client):
    """HHI, top-K and kill-shot equal the hand sums."""
    effective = _effective(client)
    weights = {p["key"]: p["weight"] for p in effective["positions"]}
    body = _post(client, "concentration", {"weights": weights})
    want = EXPECTED["concentration"]
    for key in ("hhi", "top1", "top5", "top10", "kill_shot"):
        assert body[key] == pytest.approx(want[key]), key
    assert body["effective_n"] == pytest.approx(1 / want["hhi"])
    assert body["largest"] == want["largest"]


def test_risk_shares_match_fixture_and_mismatched_series_is_excluded(client):
    """Euler shares 0.32/0.32/0.18/0.18; SYN-NOFILE listed with null, not filled."""
    body = _risk(client)
    want = EXPECTED["risk"]
    rows = {r["symbol"]: r for r in body["contributions"]}
    assert list(rows) == [p["symbol"] for p in INPUTS["basket"]]
    for symbol, share in want["shares"].items():
        if share is None:
            assert rows[symbol]["share"] is None
            assert rows[symbol]["component_var"] is None
        else:
            assert rows[symbol]["share"] == pytest.approx(share), symbol
    assert {s: r["excluded"] for s, r in rows.items() if r["excluded"]} == want[
        "excluded"
    ]
    assert body["covered_weight"] == pytest.approx(want["covered_weight"])
    assert body["total_weight"] == pytest.approx(want["total_weight"])
    sigma = want["sigma_p_numerator"] / math.sqrt(want["sigma_p_sqrt_of"])
    var95 = want["z95"] * sigma
    assert body["portfolio_volatility"] == pytest.approx(sigma)
    assert body["value_at_risk"] == pytest.approx(var95)
    for symbol, share in want["shares"].items():
        if share is not None:
            assert rows[symbol]["component_var"] == pytest.approx(share * var95)


def test_missing_series_is_excluded_never_filled(client):
    """A holding with no series reads ``missing_returns`` and a null share."""
    returns = [s for s in _series() if s["symbol"] != "SYN-B"]
    rows = {r["symbol"]: r for r in _risk(client, returns)["contributions"]}
    assert rows["SYN-B"]["excluded"] == "missing_returns"
    assert rows["SYN-B"]["share"] is None
    assert rows["SYN-B"]["series_as_of"] is None


def test_unequal_covered_series_are_refused(client):
    """Covered series of different lengths are a 422, never truncated."""
    returns = _series()
    returns[1]["values"] = returns[1]["values"][:-1]
    response = client.post(
        f"{PREFIX}/risk_contribution",
        json={"as_of": AS_OF, "weights": INPUTS["basket"], "returns": returns},
    )
    assert response.status_code == 422


def test_risk_with_nothing_covered_warns(client, caplog):
    """Every series dated otherwise: null contributions and a loud warning."""
    returns = [dict(s, as_of="2026-11-20") for s in _series()]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        body = _risk(client, returns)
    assert body["value_at_risk"] is None
    assert all(r["share"] is None for r in body["contributions"])
    assert [r for r in caplog.records if "no attributable risk" in r.getMessage()]


def test_flat_covered_series_read_missing_returns_not_complete(client, caplog):
    """Constant covered series: no VaR, a section limitation, never complete."""
    effective = {
        "positions": [{"key": "SYN-A", "weight": 0.6}, {"key": "SYN-B", "weight": 0.4}],
        "non_nport": [],
        "opaque": [],
    }
    flat = [
        {"symbol": s, "as_of": AS_OF, "values": [0.01] * 5} for s in ("SYN-A", "SYN-B")
    ]
    weights = [{"symbol": "SYN-A", "weight": 0.6}, {"symbol": "SYN-B", "weight": 0.4}]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        risk = _post(
            client,
            "risk_contribution",
            {"as_of": AS_OF, "weights": weights, "returns": flat},
        )
    assert risk["value_at_risk"] is None
    assert all(r["share"] is None for r in risk["contributions"])
    assert [r for r in caplog.records if "no attributable risk" in r.getMessage()]
    catalysts = {
        "as_of": AS_OF,
        "coverage": 1.0,
        "feeds": [{"kind": "earnings", "status": "read"}],
    }
    body = _evidence(client, effective, {"hhi": 0.52}, risk, catalysts).json()
    assert body["status"] == "partial"
    got = {(x["code"], x["section"]) for x in body["limitations"]}
    assert got == {("missing_returns", "risk_attribution")}


def test_catalysts_match_fixture_and_absent_feed_is_not_an_empty_feed(client, seams):
    """Held earnings only; the raising dividend feed is ``absent``, splits read."""
    body = _catalysts(client)
    want = EXPECTED["catalysts"]
    assert [[e["symbol"], e["date"], e["event_type"]] for e in body["events"]] == (
        want["events"]
    )
    assert {f["kind"]: f["status"] for f in body["feeds"]} == want["feeds"]
    assert body["coverage"] == pytest.approx(
        want["coverage_numerator"] / want["coverage_denominator"]
    )
    assert body["window_start"] == AS_OF
    assert body["window_end"] == want["window_end"]
    assert sorted(seams.calls) == [
        "calendar:dividend",
        "calendar:earnings",
        "calendar:splits",
    ]


# --- T01: the seam contract (Testing Rule 4) -------------------------------


def test_calendar_seam_rows_carry_symbol_and_date(monkeypatch):
    """The real ``_calendar_rows`` maps each provider model's date field."""
    # Wire-shaped provider rows, validated by the real provider models.
    models = {
        "earnings": FMPCalendarEarningsData.model_validate(
            {"symbol": "SYN-B", "date": "2026-12-03"}
        ),
        "dividend": FMPCalendarDividendData.model_validate(
            {"symbol": "SYN-A", "date": "2026-12-04", "dividend": 0.1}
        ),
        "splits": FMPCalendarSplitsData.model_validate(
            {"symbol": "SYN-A", "date": "2026-12-05", "numerator": 2, "denominator": 1}
        ),
    }
    seen: list[tuple[str, str | None]] = []

    def fetch(kind, *, start_date, end_date, provider=None):
        seen.append((kind, provider))
        return [models[kind]]

    monkeypatch.setattr(events_router, "_fetch_calendar", fetch)
    for kind in models:
        rows = xray_evidence._calendar_rows(  # pylint: disable=protected-access
            kind, date(2026, 11, 27), date(2026, 12, 27)
        )
        assert rows, kind
        for row in rows:
            assert row["symbol"], kind
            assert type(row["date"]) is date, kind  # a date, never a datetime
    assert {p for _, p in seen} == {"fmp_cached"}


# --- T02: evidence schema and vocabulary ------------------------------------


def _evidence(client, effective, concentration, risk, catalysts, as_of=AS_OF):
    return client.post(
        f"{PREFIX}/xray_evidence",
        json={
            "as_of": as_of,
            "lookthrough": effective,
            "concentration": concentration,
            "risk": risk,
            "catalysts": catalysts,
        },
    )


def test_xray_evidence_limitations_match_fixture(client):
    """Five limitations, status partial, coverage per section as derived."""
    response = _evidence(client, *_all(client))
    assert response.status_code == 200, response.text
    body = response.json()
    got = [[x["code"], x["section"], x["subject"]] for x in body["limitations"]]
    assert sorted(got) == sorted(EXPECTED["limitations"])
    assert body["status"] == EXPECTED["status"]
    sections = {s["section"]: s for s in body["sections"]}
    assert list(sections) == [
        "lookthrough",
        "concentration",
        "risk_attribution",
        "catalysts",
    ]
    assert sections["lookthrough"]["coverage"] == pytest.approx(
        EXPECTED["lookthrough_coverage"]
    )
    assert sections["risk_attribution"]["coverage"] == pytest.approx(
        EXPECTED["risk"]["covered_weight"]
    )
    assert body["coverage_min"] == pytest.approx(2 / 3)
    nport = sections["lookthrough"]["sources"]
    assert nport == [{"source": "nport:SYN-ETF", "as_of": "2026-09-30"}]


def test_unknown_nport_period_is_as_of_unknown(client):
    """A fund whose filing period is unknown reads ``as_of_unknown``."""
    effective, concentration, risk, catalysts = _all(client)
    effective["nport_as_of"] = [{"symbol": "SYN-ETF", "period_ending": None}]
    body = _evidence(client, effective, concentration, risk, catalysts).json()
    codes = {(x["code"], x["subject"]) for x in body["limitations"]}
    assert ("as_of_unknown", "SYN-ETF") in codes
    assert ("mismatched_as_of", "SYN-ETF") not in codes


def test_unknown_limitation_code_is_rejected(client):
    """The vocabulary is closed: an unknown code is a 422."""
    effective, concentration, risk, catalysts = _all(client)
    risk["contributions"][0]["excluded"] = "stale_maybe"
    response = _evidence(client, effective, concentration, risk, catalysts)
    assert response.status_code == 422


def test_complete_only_with_zero_limitations(client):
    """Clean single names, same-day series, every feed read: complete."""
    effective = {
        "positions": [{"key": "SYN-A", "weight": 0.6}, {"key": "SYN-B", "weight": 0.4}],
        "non_nport": [],
        "opaque": [],
    }
    risk = {
        "as_of": AS_OF,
        "total_weight": 1.0,
        "covered_weight": 1.0,
        "contributions": [
            {"symbol": "SYN-A", "series_as_of": AS_OF, "excluded": None},
            {"symbol": "SYN-B", "series_as_of": AS_OF, "excluded": None},
        ],
    }
    catalysts = {
        "as_of": AS_OF,
        "coverage": 1.0,
        "feeds": [{"kind": "earnings", "status": "read"}],
    }
    body = _evidence(client, effective, {"hhi": 0.52}, risk, catalysts).json()
    assert body["status"] == "complete"
    assert body["limitations"] == []
    assert body["coverage_min"] == pytest.approx(1.0)


def test_zero_coverage_section_warns(client, caplog):
    """Non-empty risk input with nothing covered logs a loud warning."""
    effective, concentration, _, catalysts = _all(client)
    risk = _risk(client, [dict(s, as_of="2026-11-20") for s in _series()])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        body = _evidence(client, effective, concentration, risk, catalysts).json()
    assert body["coverage_min"] == 0
    hits = [
        r
        for r in caplog.records
        if "section risk_attribution has zero coverage" in r.getMessage()
    ]
    assert len(hits) == 1
