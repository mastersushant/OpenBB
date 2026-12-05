"""Real-account scope for the PI account widgets (#1494).

Synthetic data only. The positions store and the provider seams are replaced
by fakes, so no database or provider is ever contacted.
"""

# ruff: noqa: D103
# pylint: disable=redefined-outer-name,protected-access,missing-function-docstring

from __future__ import annotations

import datetime
import json
import logging
import math
import os
import statistics
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

os.environ.setdefault("PI_WIDGET_BACKEND_AUTH_MODE", "loopback-dev")

from fastapi.testclient import TestClient
from openbb_portfolio_intel import basket_resolver
from openbb_portfolio_intel.providers.retrofit import _TIER_CALLS
from openbb_portfolio_intel.widget_backend import (
    _shared,
    account_scope,
    scope_analytics,
)
from openbb_portfolio_intel.widget_backend.main import app

TOKEN = "synthetic-pi-token-1494"  # noqa: S105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OWNER_A, OWNER_B = "Owner Alpha", "Owner Beta"
ACCT_A1, ACCT_A2, ACCT_B1 = "ACCT-SYN-A1", "ACCT-SYN-A2", "ACCT-SYN-B1"
RESTRICTED = frozenset({ACCT_A1, ACCT_B1})
REAL_LOAD_POSITIONS = account_scope.load_positions  # before any monkeypatch
API_TOKEN = "synthetic-portfolio-api-token"  # noqa: S105


def _row(acct, owner, symbol, value, day="2026-12-01"):
    return {
        "account_name": acct,
        "owner": owner,
        "symbol": symbol,
        "description": f"Synthetic {symbol}",
        "current_value": value,
        "snapshot_date": day,
    }


ROWS = [
    _row(ACCT_A1, OWNER_A, "AAA", 600.0),
    _row(ACCT_A1, OWNER_A, "BBB", 400.0),
    _row(ACCT_A2, OWNER_A, "AAA", 100.0),
    _row(ACCT_A2, OWNER_A, "SPAXX", 500.0),  # cash: never part of the weights
    _row(ACCT_A2, OWNER_A, "ZZZ", None),  # unknown value: not a zero
    _row(ACCT_B1, OWNER_B, "CCC", 100.0),
]
PROFILES = {
    "AAA": {"sector": "Technology", "country": "US"},
    "BBB": {"sector": "Healthcare", "country": "US"},
    "CCC": {"sector": None, "country": "JP"},
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(_shared, "_AUTH_MODE", "required")
    monkeypatch.setattr(_shared, "_AUTH_TOKEN", TOKEN)
    monkeypatch.delenv(account_scope.PRINCIPAL_ENV, raising=False)
    monkeypatch.delenv(account_scope.PRINCIPAL_FILE_ENV, raising=False)
    monkeypatch.setenv(account_scope.DEMO_ENV, "1")
    monkeypatch.setattr(account_scope, "load_positions", lambda: list(ROWS))
    monkeypatch.setattr(
        scope_analytics, "default_profile", lambda s: dict(PROFILES.get(s, {}))
    )
    saved = dict(_TIER_CALLS)
    _TIER_CALLS.clear()
    yield
    _TIER_CALLS.clear()
    _TIER_CALLS.update(saved)


@pytest.fixture()
def client():
    return TestClient(app, raise_server_exceptions=False)


def _sector(client, **params):
    return client.get("/pi/xray/sector", params={"raw": "true", **params}, headers=AUTH)


def _weights(resp, key):
    return {r[key]: r["weight"] for r in resp.json()}


# -- weights -----------------------------------------------------------------


def test_household_sector_weights_match_hand_computation(client):
    resp = _sector(client, owner=OWNER_A)
    assert resp.status_code == 200
    got = _weights(resp, "sector")
    # AAA 600 + 100, BBB 400; cash and the unpriced row are out of the book.
    assert got["Technology"] == pytest.approx(700 / 1100, abs=1e-6)
    assert got["Healthcare"] == pytest.approx(400 / 1100, abs=1e-6)
    assert sum(got.values()) == pytest.approx(1.0, abs=1e-6)
    assert resp.headers["x-pi-data-state"] == "live"


def test_household_id_form_equals_owner_param(client):
    by_param = _weights(_sector(client, owner=OWNER_A), "sector")
    by_id = _weights(_sector(client, account_id=f"household:{OWNER_A}"), "sector")
    assert by_id == by_param


def test_account_narrows_the_scope(client):
    got = _weights(_sector(client, owner=OWNER_A, account=ACCT_A1), "sector")
    assert got["Technology"] == pytest.approx(0.6, abs=1e-6)
    assert got["Healthcare"] == pytest.approx(0.4, abs=1e-6)


def test_unclassified_weight_is_kept_and_state_is_partial(client):
    resp = _sector(client, owner=OWNER_B)
    assert _weights(resp, "sector") == {"Unclassified": pytest.approx(1.0)}
    assert resp.headers["x-pi-data-state"] == "partial"


def test_country_top25_and_concentration(client):
    country = client.get(
        "/pi/xray/country",
        params={"owner": OWNER_A, "raw": "true"},
        headers=AUTH,
    ).json()
    assert {r["country"]: r["weight"] for r in country}["US"] == pytest.approx(1.0)
    top = client.get(
        "/pi/lookthrough/top25", params={"owner": OWNER_A}, headers=AUTH
    ).json()
    assert [r["symbol"] for r in top][:2] == ["AAA", "BBB"]
    assert top[0]["effective_weight"] == pytest.approx(700 / 1100, abs=1e-6)
    hhi = client.get(
        "/pi/concentration", params={"owner": OWNER_A}, headers=AUTH
    ).json()
    value = next(c["value"] for c in hhi if c["label"] == "Concentration (HHI)")
    assert value == pytest.approx((700 / 1100) ** 2 + (400 / 1100) ** 2, abs=1e-4)


def test_stale_snapshot_is_reported_stale(client, monkeypatch):
    old = [_row(ACCT_A1, OWNER_A, "AAA", 10.0, day="2020-01-02")]
    monkeypatch.setattr(account_scope, "load_positions", lambda: old)
    resp = _sector(client, owner=OWNER_A)
    assert resp.headers["x-pi-data-state"] == "stale"
    assert resp.headers["x-pi-data-as-of"].startswith("2020-01-02")


def test_unpriced_scope_is_unavailable_not_zero(client, monkeypatch):
    rows = [_row(ACCT_A1, OWNER_A, "AAA", None)]
    monkeypatch.setattr(account_scope, "load_positions", lambda: rows)
    resp = _sector(client, owner=OWNER_A)
    assert resp.status_code == 200
    assert resp.headers["x-pi-data-state"] == "unavailable"


# -- authorization -----------------------------------------------------------


@pytest.mark.parametrize(
    "params",
    [
        {"owner": "Nobody"},
        {"owner": OWNER_A, "account": ACCT_B1},  # another owner's account
        {"account_id": "household:Nobody"},
        {"account_id": "ACCT-SYN-UNKNOWN"},
    ],
)
def test_unknown_or_foreign_scope_is_403(client, params):
    assert _sector(client, **params).status_code == 403


def test_principal_list_limits_the_visible_accounts(client, monkeypatch):
    monkeypatch.setenv(account_scope.PRINCIPAL_ENV, ",".join(sorted(RESTRICTED)))
    assert _sector(client, owner=OWNER_A, account=ACCT_A2).status_code == 403
    narrowed = _weights(_sector(client, owner=OWNER_A), "sector")
    assert narrowed["Technology"] == pytest.approx(0.6, abs=1e-6)


def test_unreadable_principal_file_fails_closed(client, monkeypatch, tmp_path):
    monkeypatch.setenv(account_scope.PRINCIPAL_FILE_ENV, str(tmp_path / "missing"))
    assert _sector(client, owner=OWNER_A).status_code == 403


def test_real_scope_needs_a_token(client):
    resp = client.get("/pi/xray/sector", params={"owner": OWNER_A})
    assert resp.status_code in (401, 403)
    assert OWNER_A not in resp.text


def test_real_scope_is_refused_without_the_token_gate(client, monkeypatch):
    monkeypatch.setattr(_shared, "_AUTH_MODE", "loopback-dev")
    assert _sector(client, owner=OWNER_A).status_code == 403


def test_responses_never_echo_owner_or_account(client, caplog):
    caplog.set_level(logging.DEBUG)
    seen = []
    for path, params in (
        ("/pi/xray/sector", {"owner": OWNER_A, "account": ACCT_A1}),
        ("/pi/xray/country", {"account_id": f"household:{OWNER_A}"}),
        ("/pi/lookthrough/top25", {"owner": OWNER_A}),
        ("/pi/concentration", {"owner": OWNER_A}),
        ("/pi/xray/sector", {"owner": "Nobody"}),
        ("/pi/xray/sector", {"owner": OWNER_A, "account": ACCT_B1}),
    ):
        resp = client.get(path, params=params, headers=AUTH)
        seen.append(resp.text + str(dict(resp.headers)))
    # The test client's own request log is not the backend's; check ours.
    seen.append(
        "\n".join(
            r.getMessage()
            for r in caplog.records
            if r.name.startswith("openbb_portfolio_intel")
        )
    )
    blob = "\n".join(seen)
    for secret in (OWNER_A, OWNER_B, ACCT_A1, ACCT_A2, ACCT_B1, "Nobody"):
        assert secret not in blob


# -- demo only in tests ------------------------------------------------------


def test_demo_account_still_works_when_allowed(client):
    resp = client.get("/pi/xray/sector", params={"raw": "true"}, headers=AUTH)
    assert resp.headers["x-pi-data-state"] == "demo"
    assert "Information Technology" in resp.text  # the synthetic demo book


def test_demo_is_not_served_unless_allowed(client, monkeypatch):
    monkeypatch.delenv(account_scope.DEMO_ENV)
    resp = client.get(
        "/pi/xray/sector", params={"raw": "true", "account_id": "demo"}, headers=AUTH
    )
    assert resp.headers["x-pi-data-state"] == "unavailable"
    assert "Information Technology" not in resp.text


def test_events_news_alerts_resolve_scope_but_report_unavailable(client):
    for path in ("/pi/events/calendar", "/pi/news", "/pi/alerts"):
        ok = client.get(path, params={"owner": OWNER_A}, headers=AUTH)
        assert ok.status_code == 200
        assert ok.headers["x-pi-data-state"] == "unavailable"
        bad = client.get(path, params={"owner": "Nobody"}, headers=AUTH)
        assert bad.status_code == 403


# -- options -----------------------------------------------------------------


def test_options_are_token_gated_and_masked(client):
    assert client.get("/pi/options/get_accounts").status_code in (401, 403)
    accounts = client.get("/pi/options/get_accounts", headers=AUTH).json()
    values = {a["value"] for a in accounts}
    assert {f"household:{OWNER_A}", ACCT_A1} <= values
    for option in accounts:
        assert ACCT_A1 not in option["label"]
        assert OWNER_A not in option["label"]
    assert any(a["label"].endswith("····YNA1") for a in accounts)
    owners = client.get("/pi/options/get_owners", headers=AUTH).json()
    assert {o["value"] for o in owners} == {OWNER_A, OWNER_B}
    assert all(OWNER_A not in o["label"] for o in owners)


def test_options_honour_the_principal_list(client, monkeypatch):
    monkeypatch.setenv(account_scope.PRINCIPAL_ENV, ACCT_B1)
    owners = client.get("/pi/options/get_owners", headers=AUTH).json()
    assert {o["value"] for o in owners} == {OWNER_B}


# -- risk --------------------------------------------------------------------


def _history(returns, start=100.0):
    day = datetime.date(2025, 1, 1)
    price, rows = start, [{"date": day.isoformat(), "close": start}]
    for r in returns:
        day += datetime.timedelta(days=1)
        price *= 1 + r
        rows.append({"date": day.isoformat(), "close": price})
    return rows


def _scope(symbols):
    return basket_resolver.scope_weights(
        [_row(ACCT_A1, OWNER_A, s, v) for s, v in symbols]
    )


def test_risk_matches_independent_computation():
    rets = [0.01 if i % 2 else -0.01 for i in range(100)]
    scope = _scope([("AAA", 100.0)])
    result = scope_analytics.risk(scope, lambda s: _history(rets))
    assert result is not None
    expected = statistics.stdev(rets[-252:]) * math.sqrt(252) * 100
    # the compounded price path reproduces the same returns
    assert result.vol_annualized_pct == pytest.approx(expected, rel=1e-6)
    assert result.beta_spy == pytest.approx(1.0, abs=1e-6)  # SPY is the same path
    assert len(result.vol_series) == len(rets) - 59


def test_risk_with_too_little_history_is_none_not_zero():
    scope = _scope([("AAA", 100.0)])
    assert scope_analytics.risk(scope, lambda s: _history([0.01] * 5)) is None
    assert scope_analytics.risk(scope, lambda s: []) is None


def test_risk_dashboard_endpoint_serves_computed_figures(client, monkeypatch):
    rets = [0.01 if i % 3 else -0.012 for i in range(120)]
    monkeypatch.setattr(scope_analytics, "default_history", lambda s: _history(rets))
    cards = client.get(
        "/pi/risk/dashboard", params={"owner": OWNER_B}, headers=AUTH
    ).json()
    vol = next(c["value"] for c in cards if c["label"] == "Annualized Volatility (%)")
    assert vol == pytest.approx(
        statistics.stdev(rets[-252:]) * math.sqrt(252) * 100, abs=0.01
    )
    monkeypatch.setattr(scope_analytics, "default_history", lambda s: [])
    thin = client.get("/pi/risk/dashboard", params={"owner": OWNER_B}, headers=AUTH)
    assert thin.headers["x-pi-data-state"] == "unavailable"


# -- household option bound to the ``account`` param (review finding 1) -------


def test_household_option_value_in_account_param_resolves(client):
    """``/pi/options/get_accounts`` values are bound to ``account``."""
    options = [
        o["value"]
        for o in client.get("/pi/options/get_accounts", headers=AUTH).json()
        if o["value"].startswith(account_scope.HOUSEHOLD_PREFIX)
    ]
    assert len(options) == 2
    for value in options:
        assert _sector(client, account=value).status_code == 200


def test_household_in_account_param_matches_account_id_form(client):
    value = f"household:{OWNER_A}"
    assert _weights(_sector(client, account=value), "sector") == _weights(
        _sector(client, account_id=value), "sector"
    )


def test_household_in_account_param_unknown_or_unauthorized_is_403(client, monkeypatch):
    assert _sector(client, account="household:Nobody").status_code == 403
    monkeypatch.setenv(account_scope.PRINCIPAL_ENV, ACCT_B1)
    assert _sector(client, account=f"household:{OWNER_A}").status_code == 403
    monkeypatch.setattr(_shared, "_AUTH_MODE", "loopback-dev")
    assert _sector(client, account=f"household:{OWNER_B}").status_code == 403


# -- positions fetched from portfolio-api (review finding 2) ------------------


class _FakePortfolioApi:
    """A fake portfolio-api: token-gated ``/portfolio/positions``."""

    def __init__(self, rows, token=API_TOKEN, delay=0.0, status=200):
        outer = self
        self.requests: list[tuple[str, str]] = []
        self.rows, self.token, self.delay, self.status = rows, token, delay, status

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.requests.append(
                    (self.path, self.headers.get("Authorization", ""))
                )
                if outer.delay:
                    time.sleep(outer.delay)
                ok = self.headers.get("Authorization") == f"Bearer {outer.token}"
                code = outer.status if ok else 403
                body = json.dumps(outer.rows if code == 200 else {"detail": "no"})
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *_a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def api(monkeypatch, tmp_path):
    """Wire the real HTTP loader to a fake portfolio-api (no in-process DB)."""
    servers = []

    def start(**kw):
        srv = _FakePortfolioApi(kw.pop("rows", ROWS), **kw)
        servers.append(srv)
        monkeypatch.setenv(account_scope.API_URL_ENV, srv.url)
        return srv

    token_file = tmp_path / "portfolio_api_token"
    token_file.write_text(API_TOKEN + "\n")
    monkeypatch.setenv(account_scope.API_TOKEN_FILE_ENV, str(token_file))
    monkeypatch.delenv(account_scope.API_TOKEN_ENV, raising=False)
    monkeypatch.setenv(account_scope.API_TIMEOUT_ENV, "0.5")
    monkeypatch.setattr(account_scope, "load_positions", REAL_LOAD_POSITIONS)
    yield start
    for srv in servers:
        srv.close()


def test_positions_come_from_portfolio_api_with_the_bearer_token(client, api):
    srv = api()
    resp = _sector(client, owner=OWNER_A)
    assert resp.status_code == 200
    assert _weights(resp, "sector")["Technology"] == pytest.approx(700 / 1100)
    assert srv.requests
    path, auth = srv.requests[0]
    assert path.startswith("/portfolio/positions")
    assert auth == f"Bearer {API_TOKEN}"


def test_portfolio_api_does_not_touch_the_in_process_store(client, api, monkeypatch):
    api()

    def boom():
        raise AssertionError("in-process store used")

    monkeypatch.setattr(account_scope, "_load_in_process", boom)
    assert _sector(client, owner=OWNER_A).status_code == 200


@pytest.mark.parametrize("failure", ["wrong-token", "slow", "server-error", "down"])
def test_portfolio_api_failures_fail_closed_to_unavailable(client, api, failure):
    if failure == "wrong-token":
        api(token="other")  # noqa: S106
    elif failure == "slow":
        api(delay=2.0)
    elif failure == "server-error":
        api(status=500)
    else:
        os.environ[account_scope.API_URL_ENV] = "http://127.0.0.1:9"
    resp = _sector(client, owner=OWNER_A)
    assert resp.status_code == 200
    assert resp.headers["x-pi-data-state"] == "unavailable"
    assert "Technology" not in resp.text
    # never the demo book, even with the demo flag set
    assert (
        _sector(client, account_id="demo", owner=OWNER_A).headers["x-pi-data-state"]
        == "unavailable"
    )


def test_missing_token_or_url_fails_closed(client, api, monkeypatch):
    api()
    monkeypatch.delenv(account_scope.API_TOKEN_FILE_ENV)
    assert _sector(client, owner=OWNER_A).headers["x-pi-data-state"] == "unavailable"
    api()
    monkeypatch.delenv(account_scope.API_URL_ENV)
    monkeypatch.setenv(account_scope.API_TOKEN_ENV, API_TOKEN)
    assert _sector(client, owner=OWNER_A).headers["x-pi-data-state"] == "unavailable"


def test_non_list_payload_fails_closed(client, api):
    api(rows={"detail": "unexpected"})
    assert _sector(client, owner=OWNER_A).headers["x-pi-data-state"] == "unavailable"


def test_options_come_from_portfolio_api_too(client, api):
    api()
    values = [
        o["value"] for o in client.get("/pi/options/get_accounts", headers=AUTH).json()
    ]
    assert ACCT_A1 in values and f"household:{OWNER_A}" in values


def test_principal_accounts_file_still_limits_api_rows(
    client, api, monkeypatch, tmp_path
):
    api()
    f = tmp_path / "principal"
    f.write_text(f"{ACCT_A1}\n")
    monkeypatch.setenv(account_scope.PRINCIPAL_FILE_ENV, str(f))
    assert _sector(client, owner=OWNER_A, account=ACCT_A2).status_code == 403
