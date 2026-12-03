"""Token-gated access to owners, accounts and raw holdings (#1486).

Synthetic data only; the DB is replaced by a fake ``query`` so no MySQL
connection is ever attempted.
"""

# ruff: noqa: D103
# pylint: disable=redefined-outer-name,protected-access,missing-function-docstring

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_portfolio import access, data, portfolio_router

TOKEN = "synthetic-test-token-1486"  # noqa: S105
OTHER = "synthetic-wrong-token-0000"  # noqa: S105
OWNERS = ["Owner Alpha", "Owner Beta"]
ACCOUNTS = ["ACCT-SYN-1", "ACCT-SYN-2"]

POSITION_ROWS = [
    {
        "account_name": "ACCT-SYN-1",
        "owner": "Owner Alpha",
        "symbol": "AAA",
        "description": "Synthetic A",
        "quantity": 10.0,
        "avg_cost_basis": 10.0,
        "cost_basis_total": 100.0,
        "current_value": 150.0,
        "total_gain_loss": 50.0,
        "pct_gain_loss": 50.0,
        "term": "Long",
        "acquired": "2020-01-02",
        "share_source": "",
        "snapshot_date": "2026-01-01",
        "grant_date": None,
        "transfer_avail_date": None,
    },
    {
        "account_name": "ACCT-SYN-2",
        "owner": "Owner Beta",
        "symbol": "BBB",
        "description": "Synthetic B",
        "quantity": 5.0,
        "avg_cost_basis": 20.0,
        "cost_basis_total": 100.0,
        "current_value": 80.0,
        "total_gain_loss": -20.0,
        "pct_gain_loss": -20.0,
        "term": "Short",
        "acquired": "2025-06-01",
        "share_source": "",
        "snapshot_date": "2026-01-01",
        "grant_date": None,
        "transfer_avail_date": None,
    },
]

GATED_DATA_ROUTES = (
    "/portfolio/positions",
    "/portfolio/allocation",
    "/portfolio/cost_basis",
    "/portfolio/tax_summary",
)
OPTION_ROUTES = (
    "/portfolio/get_owners",
    "/portfolio/get_accounts",
    "/portfolio/get_snapshot_dates",
)
SNAPSHOT_DATES = ["2026-01-01", "2025-12-31"]


def _fake_query(sql: str, params: tuple = ()) -> list[dict]:
    if "FROM Account_Owner" in sql and "DISTINCT owner" in sql:
        return [{"owner": o} for o in OWNERS]
    if "DISTINCT account_name" in sql:
        return [{"account_name": a} for a in ACCOUNTS]
    if "DISTINCT DATE(snapshot_date)" in sql:
        assert "DESC" in sql  # newest first
        return [{"snapshot_date": d} for d in SNAPSHOT_DATES]
    if "FROM Portfolio_Positions" in sql:
        return [dict(r) for r in POSITION_ROWS]
    raise AssertionError("unexpected query in token-gate test")


@pytest.fixture
def client(monkeypatch):
    """Router-only app with a fake DB and no token configured."""
    monkeypatch.delenv(access.TOKEN_ENV, raising=False)
    monkeypatch.delenv(access.TOKEN_FILE_ENV, raising=False)
    calls: list[str] = []

    def recording_query(sql, params=()):
        calls.append(sql)
        return _fake_query(sql, params)

    monkeypatch.setattr(data, "query", recording_query)
    app = FastAPI()
    app.include_router(portfolio_router.router)
    test_client = TestClient(app, raise_server_exceptions=True)
    test_client.db_calls = calls  # type: ignore[attr-defined]
    return test_client


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- no token configured: today's behaviour ---------------------------------
@pytest.mark.parametrize("route", OPTION_ROUTES)
def test_no_token_configured_options_stay_empty(client, route):
    for headers in ({}, _bearer(TOKEN)):
        resp = client.get(route, headers=headers)
        assert resp.status_code == 200
        assert resp.json() == []
    assert not client.db_calls


@pytest.mark.parametrize("route", GATED_DATA_ROUTES)
def test_no_token_configured_raw_routes_stay_blocked(client, route):
    for headers in ({}, _bearer(TOKEN)):
        resp = client.get(route, headers=headers)
        assert resp.status_code == 403
        assert "Raw lot-level portfolio access is disabled" in resp.json()["detail"]
    assert not client.db_calls


# --- token configured --------------------------------------------------------
@pytest.mark.parametrize("route", OPTION_ROUTES + GATED_DATA_ROUTES)
def test_token_configured_without_header_is_403(client, monkeypatch, route):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    resp = client.get(route)
    assert resp.status_code == 403
    assert not client.db_calls


@pytest.mark.parametrize("route", OPTION_ROUTES + GATED_DATA_ROUTES)
@pytest.mark.parametrize(
    "header",
    [
        f"Bearer {OTHER}",
        f"Bearer {TOKEN}x",
        f"Bearer {TOKEN[:-1]}",
        f"Basic {TOKEN}",
        TOKEN,
        "Bearer ",
    ],
)
def test_wrong_token_is_403(client, monkeypatch, route, header):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    resp = client.get(route, headers={"Authorization": header})
    assert resp.status_code == 403
    assert TOKEN not in resp.text
    assert not client.db_calls


def test_correct_token_serves_owner_and_account_options(client, monkeypatch):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    owners = client.get("/portfolio/get_owners", headers=_bearer(TOKEN))
    accounts = client.get("/portfolio/get_accounts", headers=_bearer(TOKEN))
    assert owners.status_code == 200
    assert [o["value"] for o in owners.json()] == OWNERS
    assert accounts.status_code == 200
    assert [a["value"] for a in accounts.json()] == ACCOUNTS


def test_correct_token_serves_snapshot_dates_newest_first(client, monkeypatch):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    resp = client.get("/portfolio/get_snapshot_dates", headers=_bearer(TOKEN))
    assert resp.status_code == 200
    assert resp.json() == [{"value": d, "label": d} for d in SNAPSHOT_DATES]
    # dates only: no position value or identifier leaves through this route
    assert "ACCT-SYN" not in resp.text and "Owner" not in resp.text


def test_correct_token_serves_positions_with_filters(client, monkeypatch):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    resp = client.get("/portfolio/positions", headers=_bearer(TOKEN))
    assert resp.status_code == 200
    rows = resp.json()
    assert [r["symbol"] for r in rows] == ["AAA", "BBB"]  # by current_value desc
    assert rows[0]["owner"] == "Owner Alpha"
    filtered = client.get(
        "/portfolio/positions",
        params={"owner": "Owner Beta"},
        headers=_bearer(TOKEN),
    ).json()
    assert [r["account_name"] for r in filtered] == ["ACCT-SYN-2"]


def test_correct_token_serves_allocation_cost_basis_tax(client, monkeypatch):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    alloc = client.get("/portfolio/allocation", headers=_bearer(TOKEN))
    assert alloc.status_code == 200
    assert [(r["account_name"], r["pct_return"]) for r in alloc.json()] == [
        ("ACCT-SYN-1", 50.0),
        ("ACCT-SYN-2", -20.0),
    ]
    lots = client.get(
        "/portfolio/cost_basis", params={"symbol": "BBB"}, headers=_bearer(TOKEN)
    )
    assert lots.status_code == 200
    assert [r["account_name"] for r in lots.json()] == ["ACCT-SYN-2"]
    tax = client.get("/portfolio/tax_summary", headers=_bearer(TOKEN))
    assert tax.status_code == 200
    assert {(r["account_name"], r["term"], r["num_lots"]) for r in tax.json()} == {
        ("ACCT-SYN-1", "Long", 1),
        ("ACCT-SYN-2", "Short", 1),
    }


def test_token_file_is_used_and_wins(client, monkeypatch, tmp_path):
    secret = tmp_path / "portfolio_api_token"
    secret.write_text(TOKEN + "\n", encoding="utf-8")
    monkeypatch.setenv(access.TOKEN_FILE_ENV, str(secret))
    monkeypatch.setenv(access.TOKEN_ENV, OTHER)
    assert (
        client.get("/portfolio/get_owners", headers=_bearer(TOKEN)).status_code == 200
    )
    assert (
        client.get("/portfolio/get_owners", headers=_bearer(OTHER)).status_code == 403
    )


def test_unreadable_token_file_fails_closed(client, monkeypatch, tmp_path):
    monkeypatch.setenv(access.TOKEN_FILE_ENV, str(tmp_path / "missing"))
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    resp = client.get("/portfolio/positions", headers=_bearer(TOKEN))
    assert resp.status_code == 403
    assert client.get("/portfolio/get_owners", headers=_bearer(TOKEN)).json() == []


def test_constant_time_compare_is_used(client, monkeypatch):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    seen: list[tuple[bytes, bytes]] = []
    real = access.hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(access.hmac, "compare_digest", spy)
    client.get("/portfolio/get_owners", headers=_bearer(TOKEN))
    assert seen == [(TOKEN.encode(), TOKEN.encode())]


def test_token_and_identifiers_never_logged_or_echoed(client, monkeypatch, caplog):
    monkeypatch.setenv(access.TOKEN_ENV, TOKEN)
    caplog.set_level(logging.DEBUG)
    bodies = []
    for route in OPTION_ROUTES + GATED_DATA_ROUTES:
        for header in (None, f"Bearer {OTHER}", f"Bearer {TOKEN}"):
            headers = {"Authorization": header} if header else {}
            resp = client.get(route, headers=headers)
            if resp.status_code != 200:
                bodies.append(resp.text)
    monkeypatch.setenv(access.TOKEN_FILE_ENV, "/nonexistent/portfolio_api_token")
    client.get("/portfolio/positions", headers=_bearer(TOKEN))
    logged = caplog.text
    for secret in (TOKEN, OTHER, *OWNERS, *ACCOUNTS, "150.0"):
        assert secret not in logged
        assert all(secret not in body for body in bodies)
    assert bodies  # the 403 bodies were actually checked
