"""Unit tests for the alert sub-router and CLI (#143)."""

from __future__ import annotations

from openbb_core.app.router import Router
import pytest
from openbb_fmp_trading.cli.main import main
from openbb_fmp_trading.core.alert_manager import (
    get_manager,
    reset_manager_for_tests,
)
from openbb_fmp_trading.routers import alert_router as ar


@pytest.fixture(autouse=True)
def _clean():
    reset_manager_for_tests()
    yield
    reset_manager_for_tests()


def _create_price(price="180"):
    return ar.create(kind="price_threshold", symbol="AAPL", crosses="up", price=price)


def test_router_is_alert_prefixed_router():
    assert isinstance(ar.router, Router)
    assert ar.router.prefix == "/alert"


def test_create_returns_bare_obbject_and_registers():
    out = _create_price()
    assert out.results["spec"]["symbol"] == "AAPL"
    assert [a.id for a in get_manager().list()] == [out.results["id"]]


def test_create_rejects_missing_params():
    with pytest.raises(ValueError):
        ar.create(kind="price_threshold", symbol="AAPL")


def test_list_delete_history():
    aid = _create_price().results["id"]
    assert [a["id"] for a in ar.list_alerts().results] == [aid]
    assert ar.delete(alert_id=aid).results == {"deleted": True}
    assert ar.delete(alert_id=aid).results == {"deleted": False}
    assert ar.list_alerts().results == []
    assert ar.history().results == []


def test_evaluate_fires_and_records_history():
    _create_price("180")
    tick = {
        "ts": "2026-07-06T14:30:00+00:00",
        "quotes": {"AAPL": {"symbol": "AAPL", "price": "170"}},
    }
    assert ar.evaluate(tick=tick).results == []
    tick["quotes"]["AAPL"]["price"] = "190"
    fired = ar.evaluate(tick=tick).results
    assert len(fired) == 1
    assert len(ar.history().results) == 1


def test_cli_create_list_delete(capsys):
    rc = main(["alert", "create", "--kind", "price_threshold", "--symbol", "AAPL",
               "--crosses", "up", "--price", "180"])
    assert rc == 0
    aid = get_manager().list()[0].id
    assert aid in capsys.readouterr().out
    assert main(["alert", "list"]) == 0
    assert aid in capsys.readouterr().out
    assert main(["alert", "delete", "--id", aid]) == 0
    assert main(["alert", "delete", "--id", aid]) == 1
