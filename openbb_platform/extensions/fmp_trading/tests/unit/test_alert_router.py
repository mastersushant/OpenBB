"""Unit tests for the alert sub-router and CLI (#143)."""

from __future__ import annotations

import pytest
from openbb_core.app.router import Router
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
    rc = main(
        [
            "alert",
            "create",
            "--kind",
            "price_threshold",
            "--symbol",
            "AAPL",
            "--crosses",
            "up",
            "--price",
            "180",
        ]
    )
    assert rc == 0
    aid = get_manager().list()[0].id
    assert aid in capsys.readouterr().out
    assert main(["alert", "list"]) == 0
    assert aid in capsys.readouterr().out
    assert main(["alert", "delete", "--id", aid]) == 0
    assert main(["alert", "delete", "--id", aid]) == 1


# ---- #143 review fixes ----------------------------------------------------

import json  # noqa: E402

from openbb_fmp_trading.core.alert_manager import bind_session  # noqa: E402
from openbb_fmp_trading.models.session_state import JournalEvent  # noqa: E402


class _FakeJournal:
    def __init__(self):
        self.events = []

    def write(self, event):
        self.events.append(event)


def _fire(manager_mod=ar):
    _create_price("180")
    tick = {
        "ts": "2026-07-06T14:30:00+00:00",
        "quotes": {"AAPL": {"symbol": "AAPL", "price": "170"}},
    }
    manager_mod.evaluate(tick=tick)
    tick["quotes"]["AAPL"]["price"] = "190"
    return manager_mod.evaluate(tick=tick)


def test_bind_session_routes_router_alerts_to_journal():
    journal = _FakeJournal()
    seen = []
    bind_session(journal, agent_notify=seen.append)
    assert len(_fire().results) == 1
    assert len(journal.events) == 1
    assert isinstance(journal.events[0], JournalEvent)
    assert journal.events[0].event_type == "alert"
    assert len(seen) == 1


def test_unbound_router_flags_journal_skipped():
    out = _fire()
    assert out.results[0]["context"]["delivery"] == "journal_skipped"


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENBB_FMP_TRADING_STATE_DIR", str(tmp_path))
    return tmp_path


def _cli_create(price="180"):
    return main(
        [
            "alert",
            "create",
            "--kind",
            "price_threshold",
            "--symbol",
            "AAPL",
            "--crosses",
            "up",
            "--price",
            price,
        ]
    )


def test_cli_alerts_persist_across_invocations(state_dir, capsys):
    assert _cli_create() == 0
    aid = capsys.readouterr().out.strip()
    assert (state_dir / "alerts.json").exists()
    assert aid in (state_dir / "alerts.json").read_text()
    reset_manager_for_tests()  # new invocation
    assert main(["alert", "list"]) == 0
    assert aid in capsys.readouterr().out
    reset_manager_for_tests()  # another invocation
    assert main(["alert", "delete", "--id", aid]) == 0
    capsys.readouterr()
    reset_manager_for_tests()
    assert main(["alert", "list"]) == 0
    assert aid not in capsys.readouterr().out
    assert json.loads((state_dir / "alerts.json").read_text()) == []
    assert main(["alert", "delete", "--id", aid]) == 1


def test_cli_state_file_atomic_no_temp_left(state_dir):
    _cli_create()
    assert [p.name for p in state_dir.iterdir()] == ["alerts.json"]


def test_cli_corrupt_state_file_is_error_not_crash(state_dir, capsys):
    (state_dir / "alerts.json").write_text("{not json")
    assert main(["alert", "list"]) == 2
    assert "alerts.json" in capsys.readouterr().err


@pytest.mark.parametrize(
    "kwargs",
    [
        {"symbol": ""},
        {"symbol": "   "},
        {"price": "0"},
        {"price": "-5"},
        {"price": "abc"},
        {"price": "NaN"},
    ],
)
def test_price_validation_rejected(kwargs):
    args = {
        "kind": "price_threshold",
        "symbol": "AAPL",
        "crosses": "up",
        "price": "180",
    }
    args.update(kwargs)
    with pytest.raises(ValueError):
        ar.create(**args)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "percent_change", "window": "session", "threshold_pct": 0},
        {"kind": "percent_change", "window": "session", "threshold_pct": -1},
        {"kind": "volume_spike", "ratio_vs_avg": 0},
        {"kind": "volume_spike", "ratio_vs_avg": 2, "avg_window": 0},
        {"kind": "volume_spike", "ratio_vs_avg": 2, "avg_window": -3},
        {"kind": "volume_spike", "ratio_vs_avg": float("nan")},
    ],
)
def test_other_validation_rejected(kwargs):
    with pytest.raises(ValueError):
        ar.create(symbol="AAPL", **kwargs)


def test_cli_validation_nonzero_exit(state_dir, capsys):
    assert (
        main(
            [
                "alert",
                "create",
                "--kind",
                "price_threshold",
                "--symbol",
                " ",
                "--crosses",
                "up",
                "--price",
                "1",
            ]
        )
        == 2
    )
    assert "symbol" in capsys.readouterr().err
    assert _cli_create("-1") == 2
    assert (
        main(
            [
                "alert",
                "create",
                "--kind",
                "volume_spike",
                "--symbol",
                "A",
                "--ratio-vs-avg",
                "2",
                "--avg-window",
                "0",
            ]
        )
        == 2
    )
    assert not (state_dir / "alerts.json").exists()


@pytest.mark.parametrize("payload", ["5", "[1,2]", '{"a": 1}', "[{}]"])
def test_cli_structurally_invalid_state_is_exit_2_file_untouched(
    state_dir, capsys, payload
):
    f = state_dir / "alerts.json"
    f.write_text(payload)
    assert main(["alert", "list"]) == 2
    assert "alerts.json" in capsys.readouterr().err
    assert f.read_text() == payload


def test_cli_lock_held_fails_cleanly_and_file_untouched(state_dir, capsys, monkeypatch):
    from openbb_fmp_trading.cli import alert_cmd

    monkeypatch.setattr(alert_cmd, "LOCK_TIMEOUT_S", 0.2)
    (state_dir / "alerts.lock").write_text("")
    assert _cli_create() == 1
    assert "locked" in capsys.readouterr().err
    assert not (state_dir / "alerts.json").exists()
    assert (state_dir / "alerts.lock").exists()  # not ours: never removed


def test_cli_stale_lock_is_broken(state_dir):
    import os
    import time

    lock = state_dir / "alerts.lock"
    lock.write_text("")
    old = time.time() - 120
    os.utime(lock, (old, old))
    assert _cli_create() == 0
    assert not lock.exists()


def test_cli_waits_for_lock_release(state_dir):
    import threading

    lock = state_dir / "alerts.lock"
    lock.write_text("")
    threading.Timer(0.3, lock.unlink).start()
    assert _cli_create() == 0
    assert not lock.exists()


def test_cli_save_oserror_is_exit_1_and_lock_released(state_dir, capsys, monkeypatch):
    from openbb_fmp_trading.cli import alert_cmd

    def boom(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(alert_cmd.os, "replace", boom)
    assert _cli_create() == 1
    assert "denied" in capsys.readouterr().err
    assert [p.name for p in state_dir.iterdir()] == []  # no lock, no temp file


def test_cli_sequential_invocations_accumulate(state_dir):
    for _ in range(3):
        reset_manager_for_tests()  # each CLI run is a fresh process
        assert _cli_create() == 0
    assert len(json.loads((state_dir / "alerts.json").read_text())) == 3
