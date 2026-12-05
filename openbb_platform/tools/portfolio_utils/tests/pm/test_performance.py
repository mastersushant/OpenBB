"""Tests for PM performance: TWR/MWR and benchmark per group (#1502, AC-11).

Synthetic fixtures only. The publish target is an isolated SQLite sandbox and
benchmark prices come from an in-memory stub: no live FMP, no MySQL.
"""

# ruff: noqa: D101, D102, D103

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import config_store, owner_config
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.importers import ACTIVITY_TABLE
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import performance as perf
from portfolio_utils.pm.widgets import PERFORMANCE_WIDGETS

TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
HOUSEHOLD = "synthetic-household"
BROKERAGE = "Brokerage (****1111)"
ROTH = "Roth IRA (****2222)"
AS_OF = "2026-02-28"
D = date.fromisoformat

# Hand-computed acceptance case (brokerage only, YTD 2026):
#   2025-12-31  VTI 1000
#   2026-01-15  deposit +500, then buy VTI 500 (same day)
#   2026-01-31  VTI 1650
#   2026-02-28  VTI 1815
# Sub-period 1 (Modified Dietz, the deposit weighted 16/31 of 31 days):
#   r1 = (1650 - 1000 - 500) / (1000 + 500 * 16 / 31) = 150 / 1258.064516...
# Sub-period 2 (no flow): r2 = 1815 / 1650 - 1 = 0.1
HAND_R1 = 150 / (1000 + 500 * 16 / 31)
HAND_TWR = (1 + HAND_R1) * 1.1 - 1  # 0.2311538...
SNAPSHOTS = [
    ("2025-12-31", BROKERAGE, "VTI", 10, 1000.0),
    ("2026-01-31", BROKERAGE, "VTI", 15, 1650.0),
    ("2026-02-28", BROKERAGE, "VTI", 15, 1815.0),
]
ACTIVITY = [
    (BROKERAGE, "2026-01-15", "transfer", "", "500.00"),
    (BROKERAGE, "2026-01-15", "buy", "VTI", "-500.00"),
]


def _item(kind: str, payload: dict) -> dict:
    return {
        "kind": kind,
        "key": owner_config.item_key(kind, payload),
        "schema_version": owner_config.SCHEMA_VERSION,
        "payload": payload,
    }


def config_items(extra=()) -> list[dict]:
    accounts = [
        {"label": BROKERAGE, "institution": "fidelity", "tax_type": "taxable"},
        {"label": ROTH, "institution": "fidelity", "tax_type": "tax_free"},
    ]
    hmap = [
        {"symbol": "VTI", "goal": "Growth"},
        {"symbol": "BND", "goal": "Income"},
    ]
    return (
        [_item("account", a) for a in accounts]
        + [_item("goal", {"name": g}) for g in ("Growth", "Income")]
        + [_item("holding_map", m) for m in hmap]
        + list(extra)
    )


def publish(target, items=None, as_of="2025-01-01") -> None:
    items = items if items is not None else config_items()
    config_store.publish_config(
        target,
        household=HOUSEHOLD,
        as_of=as_of,
        review_every_days=3650,
        covered=sorted({i["kind"] for i in items}),
        new_items=items,
        receipt_id=f"r-{as_of}",
        source_sha256="0" * 64,
    )


def add_positions(target, rows) -> None:
    conn = target.connect()
    conn.executemany(
        "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol, "
        "quantity, current_value) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def add_activity(target, rows) -> None:
    """Insert synthetic history rows (every NOT NULL column filled)."""
    conn = target.connect()
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({ACTIVITY_TABLE})")]
    cols = [c for c in cols if c not in ("id", "created_at")]
    for n, (acct, day, action, sym, amount) in enumerate(rows):
        values = dict.fromkeys(cols, "")
        values.update(
            institution="fidelity",
            account_name=acct,
            account_type="taxable",
            trade_date=day,
            action=action,
            action_text=action,
            symbol=sym,
            amount=amount,
            currency="USD",
            fingerprint=f"fp-{n}",
            source_line=1,
        )
        conn.execute(
            f"INSERT INTO {ACTIVITY_TABLE} ({', '.join(cols)}) "  # noqa: S608
            f"VALUES ({', '.join('?' * len(cols))})",
            [values[c] for c in cols],
        )
    conn.commit()
    conn.close()


class StubPrices:
    """In-memory benchmark closes (the fmp_cached equity_historical shape)."""

    def __init__(self, closes: dict[str, list[tuple[str, float]]] | None = None):
        self.closes_by = closes if closes is not None else BENCH_CLOSES
        self.calls: list[str] = []

    def closes(self, symbol: str, start: str, end: str):
        self.calls.append(symbol)
        rows = [(d, c) for d, c in self.closes_by.get(symbol, []) if start <= d <= end]
        return rows, "total return"


class FailingPrices:
    def closes(self, symbol: str, start: str, end: str):
        raise ConnectionError("synthetic outage")


# SPY +10% then +10%; AGG flat then +5%.
BENCH_CLOSES = {
    "SPY": [("2025-12-31", 100.0), ("2026-01-30", 110.0), ("2026-02-27", 121.0)],
    "AGG": [("2025-12-31", 50.0), ("2026-01-30", 50.0), ("2026-02-27", 52.5)],
    "VT": [("2025-12-31", 10.0), ("2026-01-30", 10.5), ("2026-02-27", 11.0)],
}
# Daily-rebalanced 60/40: (1 + .6*.10 + .4*0) * (1 + .6*.10 + .4*.05) = 1.06 * 1.08
HAND_BLEND = 1.06 * 1.08 - 1


@pytest.fixture
def target(tmp_path: Path):
    return sandbox_target(str(tmp_path / "sandbox.sqlite"))


@pytest.fixture
def loaded(target):
    publish(target)
    add_positions(target, SNAPSHOTS)
    add_activity(target, ACTIVITY)
    return target


def view(target, name: str, prices=None, **params) -> Any:
    params.setdefault("as_of", AS_OF)
    return perf.render(
        target,
        name,
        {k: str(v) for k, v in params.items()},
        prices=prices if prices is not None else StubPrices(),
    )


def row_of(rows: list[dict], group: str) -> dict:
    return next(r for r in rows if r["group"] == group)


# -- pure math ------------------------------------------------------------------
def test_modified_dietz_mid_period_deposit_hand_value() -> None:
    # V0 100, +50 on day 15 of 30 (weight 0.5), V1 165: 15 / 125 = 12%.
    r = perf.modified_dietz(
        100.0, 165.0, [(D("2026-01-16"), 50.0)], D("2026-01-01"), D("2026-01-31")
    )
    assert r == pytest.approx(0.12, abs=1e-12)


def test_modified_dietz_flow_on_end_day_has_no_weight() -> None:
    r = perf.modified_dietz(
        100.0, 160.0, [(D("2026-01-31"), 50.0)], D("2026-01-01"), D("2026-01-31")
    )
    assert r == pytest.approx(0.10, abs=1e-12)


def test_linked_twr_matches_hand_value_within_1bp() -> None:
    points = [(D(d), v) for d, _a, _s, _q, v in SNAPSHOTS]
    index, status = perf.twr_index(points, [(D("2026-01-15"), 500.0)])
    assert status == "ok"
    assert index[0] == 1.0
    assert abs((index[-1] - 1) - HAND_TWR) < 1e-4  # 1 bp
    assert index[-1] - 1 == pytest.approx(HAND_TWR, abs=1e-12)


def test_twr_unknown_value_is_unknown_never_zero() -> None:
    points = [
        (D("2025-12-31"), 100.0),
        (D("2026-01-31"), None),
        (D("2026-02-28"), 110.0),
    ]
    index, status = perf.twr_index(points, [])
    assert status == "unknown"
    assert index[-1] is None


def test_twr_skips_a_sub_period_without_capital() -> None:
    # A bucket that is empty at the start and funded on the last day.
    points = [
        (D("2025-12-31"), 0.0),
        (D("2026-01-31"), 100.0),
        (D("2026-02-28"), 110.0),
    ]
    index, status = perf.twr_index(points, [(D("2026-01-31"), 100.0)])
    assert status == "ok"
    assert index[-1] - 1 == pytest.approx(0.10, abs=1e-12)


def test_twr_value_appearing_without_a_flow_is_unknown() -> None:
    # Value from nothing and no flow: a missing flow, not an infinite return.
    points = [(D("2025-12-31"), 0.0), (D("2026-01-31"), 100.0)]
    index, status = perf.twr_index(points, [])
    assert status == "unknown" and index[-1] is None


def _oracle_xirr(flows: list[tuple[date, float]]) -> float:
    optimize = pytest.importorskip("scipy.optimize")
    t0 = flows[0][0]

    def npv(rate: float) -> float:
        return sum(a / (1 + rate) ** ((d - t0).days / 365.0) for d, a in flows)

    return float(optimize.brentq(npv, -0.99, 100.0, xtol=1e-14))


def test_xirr_closed_form_two_flows() -> None:
    got = perf.xirr([(D("2025-01-01"), -100.0), (D("2026-01-01"), 110.0)])
    assert got == pytest.approx(0.10, abs=1e-9)


def test_xirr_matches_oracle_within_1bp() -> None:
    flows = [
        (D("2025-12-31"), -1000.0),
        (D("2026-01-15"), -500.0),
        (D("2026-02-28"), 1815.0),
    ]
    got = perf.xirr(flows)
    assert got is not None
    assert abs(got - _oracle_xirr(flows)) < 1e-4


def test_xirr_without_sign_change_is_none() -> None:
    assert perf.xirr([(D("2025-12-31"), -10.0), (D("2026-01-31"), -5.0)]) is None


def test_period_start() -> None:
    as_of = D("2026-05-15")
    assert perf.period_start("ytd", as_of) == D("2025-12-31")
    assert perf.period_start("mtd", as_of) == D("2026-04-30")
    assert perf.period_start("qtd", as_of) == D("2026-03-31")
    assert perf.period_start("1y", as_of) == D("2025-05-15")
    assert perf.period_start("3y", D("2028-02-29")) == D("2025-02-28")
    assert perf.period_start("all", as_of) is None
    with pytest.raises(ValueError):
        perf.period_start("5x", as_of)


def test_parse_blend() -> None:
    assert perf.parse_blend("SPY:60, AGG:40") == [("SPY", 60.0), ("AGG", 40.0)]
    for bad in ("SPY:60,AGG:30", "spy;60", "SPY:60,SPY:40", "=CMD():100", ":100"):
        with pytest.raises(ValueError):
            perf.parse_blend(bad)


def test_blend_index_rebased_to_100_and_hand_value() -> None:
    series = perf.blend_index(
        StubPrices(), [("SPY", 60.0), ("AGG", 40.0)], D("2025-12-31"), D("2026-02-28")
    )
    assert series.status == "ok"
    assert series.values[0] == 100.0
    assert series.values[-1] / 100 - 1 == pytest.approx(HAND_BLEND, abs=1e-12)


def test_blend_index_missing_symbol_is_unknown_and_failure_unavailable() -> None:
    gone = perf.blend_index(
        StubPrices(), [("ZZZ", 100.0)], D("2025-12-31"), D("2026-02-28")
    )
    assert gone.status == "unknown" and gone.values == []
    down = perf.blend_index(
        FailingPrices(), [("SPY", 100.0)], D("2025-12-31"), D("2026-02-28")
    )
    assert down.status == "unavailable" and down.values == []
    none = perf.blend_index(None, [("SPY", 100.0)], D("2025-12-31"), D("2026-02-28"))
    assert none.status == "unavailable"


def test_blend_index_late_start_is_partial() -> None:
    late = {"SPY": [("2026-01-30", 110.0), ("2026-02-27", 121.0)]}
    series = perf.blend_index(
        StubPrices(late), [("SPY", 100.0)], D("2025-12-31"), D("2026-02-28")
    )
    assert series.status == "partial"
    assert series.dates[0] == "2026-01-30" and series.values[0] == 100.0


# -- store: returns per group ---------------------------------------------------------
def test_returns_total_and_group_hand_case(loaded) -> None:
    rows = view(loaded, "returns", period="ytd", group_by="goal")
    total = row_of(rows, "Total")
    growth = row_of(rows, "Growth")
    for r in (total, growth):
        assert abs(r["twr"] - HAND_TWR) < 1e-4
        assert r["flow_coverage"] == "full"
        assert r["status"] == "ok"
        assert r["measured_from"] == "2025-12-31" and r["measured_to"] == AS_OF
    oracle = _oracle_xirr(
        [
            (D("2025-12-31"), -1000.0),
            (D("2026-01-15"), -500.0),
            (D("2026-02-28"), 1815.0),
        ]
    )
    assert abs(total["mwr_annualized"] - oracle) < 1e-4
    days = (D(AS_OF) - D("2025-12-31")).days
    assert total["mwr"] == pytest.approx((1 + oracle) ** (days / 365) - 1, abs=1e-4)
    assert total["net_flows"] == 500.0
    assert growth["net_flows"] == 500.0  # the buy moved the deposit into Growth
    assert total["start_value"] == 1000.0 and total["end_value"] == 1815.0


def test_returns_default_benchmark_and_excess(loaded) -> None:
    rows = view(loaded, "returns", period="ytd")
    total = row_of(rows, "Total")
    assert total["benchmark"] == "SPY 60 / AGG 40"
    assert total["benchmark_source"] == "default"
    assert total["benchmark_return"] == pytest.approx(HAND_BLEND, abs=1e-9)
    assert total["excess"] == pytest.approx(total["twr"] - HAND_BLEND, abs=1e-9)


def test_dividend_and_reinvestment_are_not_external_flows(target) -> None:
    publish(target)
    add_positions(target, SNAPSHOTS)
    add_activity(
        target,
        ACTIVITY
        + [
            (BROKERAGE, "2026-02-10", "dividend", "VTI", "12.00"),
            (BROKERAGE, "2026-02-10", "reinvestment", "VTI", "-12.00"),
        ],
    )
    rows = view(target, "returns", period="ytd")
    for name in ("Total", "Growth"):
        assert row_of(rows, name)["net_flows"] == 500.0
        assert abs(row_of(rows, name)["twr"] - HAND_TWR) < 1e-4


def test_dividend_paid_to_cash_leaves_the_security_group(target) -> None:
    # A dividend kept in cash: VTI's group pays it out, cash (Unassigned) gets it.
    publish(target)
    add_positions(
        target,
        SNAPSHOTS + [("2026-02-28", BROKERAGE, "SPAXX**", 12, 12.0)],
    )
    add_activity(
        target, ACTIVITY + [(BROKERAGE, "2026-02-10", "dividend", "VTI", "12.00")]
    )
    rows = view(target, "returns", period="ytd")
    assert row_of(rows, "Growth")["net_flows"] == pytest.approx(488.0)
    assert row_of(rows, "Unassigned")["net_flows"] == pytest.approx(12.0)
    assert row_of(rows, "Total")["net_flows"] == pytest.approx(500.0)


def test_no_activity_means_flows_not_imported_and_mwr_unknown(target) -> None:
    publish(target)
    add_positions(target, SNAPSHOTS)
    total = row_of(view(target, "returns", period="ytd"), "Total")
    assert total["flow_coverage"] == "flows not imported"
    assert total["mwr"] is None and total["mwr_annualized"] is None
    assert total["twr"] is not None  # value-only, labelled
    assert total["status"] == "partial"


def test_account_without_activity_makes_flows_partial(target) -> None:
    publish(target)
    add_positions(
        target,
        SNAPSHOTS
        + [
            ("2025-12-31", ROTH, "BND", 1, 400.0),
            ("2026-02-28", ROTH, "BND", 1, 410.0),
        ],
    )
    add_activity(target, ACTIVITY)
    rows = view(target, "returns", period="ytd")
    assert row_of(rows, "Total")["flow_coverage"] == "partial"
    assert row_of(rows, "Total")["status"] == "partial"
    income = row_of(rows, "Income")  # its only account has no history
    assert income["flow_coverage"] == "flows not imported"
    assert income["mwr"] is None and income["status"] == "partial"


def test_unknown_value_makes_the_group_unknown(target) -> None:
    publish(target)
    add_positions(
        target,
        SNAPSHOTS[:1] + [("2026-01-31", BROKERAGE, "VTI", 15, 0.0)] + SNAPSHOTS[2:],
    )
    add_activity(target, ACTIVITY)
    total = row_of(view(target, "returns", period="ytd"), "Total")
    assert total["twr"] is None and total["status"] == "unknown"


def test_late_first_snapshot_is_partial_with_measured_from(target) -> None:
    publish(target)
    add_positions(target, SNAPSHOTS[1:])
    add_activity(target, ACTIVITY)
    total = row_of(view(target, "returns", period="ytd"), "Total")
    assert total["measured_from"] == "2026-01-31"
    assert total["status"] == "partial"
    assert total["twr"] == pytest.approx(0.10, abs=1e-9)


def test_no_positions_is_unknown_not_zero(target) -> None:
    publish(target)
    rows = view(target, "returns", period="ytd")
    assert rows[0]["status"] == "unknown"
    assert rows[0]["twr"] is None and rows[0]["mwr"] is None


def test_unclassified_action_makes_flows_partial(target) -> None:
    publish(target)
    add_positions(target, SNAPSHOTS)
    add_activity(target, ACTIVITY + [(BROKERAGE, "2026-02-03", "other", "", "25.00")])
    assert (
        row_of(view(target, "returns", period="ytd"), "Total")["flow_coverage"]
        == "partial"
    )


def test_account_scope_and_pivot(target) -> None:
    publish(target)
    add_positions(
        target,
        SNAPSHOTS
        + [
            ("2025-12-31", ROTH, "BND", 1, 400.0),
            ("2026-02-28", ROTH, "BND", 1, 410.0),
        ],
    )
    add_activity(target, ACTIVITY)
    rows = view(
        target, "returns", period="ytd", account_scope="taxable", group_by="account"
    )
    assert [r["group"] for r in rows] == ["Total", "taxable"]
    assert abs(row_of(rows, "taxable")["twr"] - HAND_TWR) < 1e-4
    assert row_of(rows, "Total")["flow_coverage"] == "full"


def test_bad_params_raise_value_error(loaded) -> None:
    with pytest.raises(ValueError):
        view(loaded, "returns", period="decade")
    with pytest.raises(ValueError):
        view(loaded, "returns", group_by="nope")
    with pytest.raises(ValueError):
        view(loaded, "benchmark", blend="SPY:10")
    with pytest.raises(KeyError):
        view(loaded, "nope")


def test_price_source_unavailable_is_not_zero(loaded) -> None:
    total = row_of(
        view(loaded, "returns", prices=FailingPrices(), period="ytd"), "Total"
    )
    assert total["benchmark_return"] is None and total["excess"] is None
    assert total["benchmark_status"] == "unavailable"


# -- benchmark config and chart -------------------------------------------------------
def test_config_benchmark_per_group_and_household(target) -> None:
    extra = [
        _item("benchmark", {"symbol": "VT", "weight_pct": 100}),
        _item(
            "benchmark",
            {
                "symbol": "SPY",
                "weight_pct": 100,
                "dimension": "goal",
                "bucket": "Growth",
            },
        ),
    ]
    publish(target, config_items(extra))
    add_positions(target, SNAPSHOTS)
    add_activity(target, ACTIVITY)
    rows = view(target, "returns", period="ytd")
    assert row_of(rows, "Growth")["benchmark"] == "SPY 100"
    assert row_of(rows, "Growth")["benchmark_source"] == "config"
    assert row_of(rows, "Growth")["benchmark_return"] == pytest.approx(0.21)
    assert row_of(rows, "Total")["benchmark"] == "VT 100"
    assert row_of(rows, "Total")["benchmark_return"] == pytest.approx(0.10)
    # An explicit ?blend= wins over the configuration.
    rows = view(target, "returns", period="ytd", blend="AGG:100")
    assert row_of(rows, "Growth")["benchmark"] == "AGG 100"
    assert row_of(rows, "Growth")["benchmark_source"] == "request"


def test_benchmark_config_validation() -> None:
    ok = [
        _item("benchmark", {"symbol": "SPY", "weight_pct": 60}),
        _item("benchmark", {"symbol": "AGG", "weight_pct": 40}),
    ]
    assert owner_config.check_merged(ok) == ""
    bad = [_item("benchmark", {"symbol": "SPY", "weight_pct": 60})]
    assert "benchmark" in owner_config.check_merged(bad)
    half = [
        _item("benchmark", {"symbol": "SPY", "weight_pct": 100, "dimension": "goal"})
    ]
    assert "together" in owner_config.check_merged(half)
    schema = owner_config.KIND_SCHEMAS["benchmark"]
    assert owner_config.check(schema, {"symbol": "=CMD()", "weight_pct": 5})


def test_benchmark_chart_rebased_to_100(loaded) -> None:
    fig = view(loaded, "benchmark", period="ytd", blend="SPY:60,AGG:40")
    managed, bench = fig["data"]
    assert managed["y"][0] == 100.0 and bench["y"][0] == 100.0
    assert managed["y"][-1] == pytest.approx(100 * (1 + HAND_TWR), abs=1e-6)
    assert bench["y"][-1] == pytest.approx(100 * (1 + HAND_BLEND), abs=1e-6)
    assert bench["name"] == "SPY 60 / AGG 40 (total return, daily rebalanced)"
    assert "ok" in fig["layout"]["title"]["text"]


def test_benchmark_chart_for_a_bucket_and_masking(target) -> None:
    items = config_items()
    items[2]["payload"] = {"name": "Growth 12345678"}  # goal names may carry digits
    items[2]["key"] = "Growth 12345678"
    items[4]["payload"] = {"symbol": "VTI", "goal": "Growth 12345678"}
    publish(target, items)
    add_positions(target, SNAPSHOTS)
    add_activity(target, ACTIVITY)
    rows = view(target, "returns", period="ytd")
    names = [r["group"] for r in rows]
    assert "Account (****5678)" in names
    assert not any("12345678" in str(r) for r in rows)
    fig = view(target, "benchmark", period="ytd", bucket="Account (****5678)")
    assert fig["data"][0]["name"] == "Account (****5678)"
    assert "12345678" not in str(fig)


def test_benchmark_chart_without_values_is_empty_not_flat(target) -> None:
    publish(target)
    fig = view(target, "benchmark", period="ytd")
    assert fig["data"][0]["y"] == []
    assert "unknown" in fig["layout"]["title"]["text"]


def test_logs_carry_counts_only(loaded, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="portfolio_utils.pm"):
        view(loaded, "returns", period="ytd")
        view(loaded, "benchmark", period="ytd")
    text = caplog.text
    assert "1815" not in text and "1111" not in text and "Growth" not in text


# -- HTTP and manifest --------------------------------------------------------------
@pytest.fixture
def client(tmp_path: Path, monkeypatch, loaded) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setattr(perf, "prices_from_env", StubPrices)
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    return TestClient(create_app(Wizard(store, loaded)))


@pytest.mark.parametrize("url", ["/pm/returns", "/pm/benchmark"])
def test_routes_are_token_gated(client: TestClient, monkeypatch, url) -> None:
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(url, headers=AUTH, params={"as_of": AS_OF}).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


def test_http_returns_and_bad_params(client: TestClient) -> None:
    rows = client.get(
        "/pm/returns", headers=AUTH, params={"as_of": AS_OF, "period": "ytd"}
    ).json()
    assert abs(row_of(rows, "Total")["twr"] - HAND_TWR) < 1e-4
    for params in ({"period": "z"}, {"blend": "SPY:1"}, {"as_of": "x"}):
        assert client.get("/pm/returns", headers=AUTH, params=params).status_code == 422


def test_prices_from_env_unset_is_none(monkeypatch) -> None:
    monkeypatch.delenv("PM_FMP_CACHE_DATABASE", raising=False)
    assert perf.prices_from_env() is None


def test_sql_prices_reads_total_return_first(tmp_path: Path) -> None:
    import sqlite3  # pylint: disable=import-outside-toplevel

    from portfolio_utils.import_wizard.publish import (
        SqlTarget,
    )  # pylint: disable=import-outside-toplevel

    path = str(tmp_path / "fmp.sqlite")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE equity_historical (symbol TEXT, date TEXT, close REAL, "
        "interval_type TEXT, adjustment_type TEXT, is_valid INTEGER)"
    )
    conn.executemany(
        "INSERT INTO equity_historical VALUES (?, ?, ?, '1d', ?, 1)",
        [
            ("SPY", "2026-01-02", 100.0, "splits_only"),
            ("SPY", "2026-01-02", 98.0, "splits_and_dividends"),
            ("AGG", "2026-01-02", 50.0, "splits_only"),
        ],
    )
    conn.commit()
    conn.close()
    src = perf.SqlPrices(SqlTarget("fmp", lambda: sqlite3.connect(path), "sqlite"))
    assert src.closes("SPY", "2026-01-01", "2026-01-31") == (
        [("2026-01-02", 98.0)],
        "total return",
    )
    assert src.closes("AGG", "2026-01-01", "2026-01-31") == (
        [("2026-01-02", 50.0)],
        "price return",
    )
    assert src.closes("ZZZ", "2026-01-01", "2026-01-31") == ([], "none")


def test_manifest_serves_the_two_performance_widgets() -> None:
    served = widgets_manifest()
    assert set(PERFORMANCE_WIDGETS) == {"pm_pf_twr", "pm_pf_bench"}
    for wid, spec in PERFORMANCE_WIDGETS.items():
        assert served[wid]["endpoint"] == spec["endpoint"]
        assert "MOCK" not in served[wid]["name"]
        names = {p["paramName"] for p in served[wid]["params"]}
        assert {"household_id", "account_scope", "as_of", "group_by", "period"} <= names
    assert served["pm_pf_twr"]["endpoint"] == "pm/returns"
    assert served["pm_pf_bench"]["endpoint"] == "pm/benchmark"


class DownTarget:
    """A publish target whose store cannot be reached."""

    name = "down"

    def connect(self):
        raise ConnectionError("synthetic outage")

    def query(self, sql, params=()):
        raise ConnectionError("synthetic outage")


def test_store_outage_is_unavailable_not_zero() -> None:
    rows = view(DownTarget(), "returns", period="ytd")
    assert len(rows) == 1 and rows[0]["group"] == "Total"
    assert rows[0]["status"] == "unavailable"
    assert rows[0]["twr"] is None and rows[0]["mwr"] is None
    fig = view(DownTarget(), "benchmark", period="ytd")
    assert fig["data"][0]["y"] == [] and "unavailable" in fig["layout"]["title"]["text"]


# -- review fixes (F1: per-account snapshot cadence, F2: benchmark basis) ---------
def _daily(account: str, symbol: str, value: float, first: str, last: str) -> list:
    day, end, rows = D(first), D(last), []
    while day <= end:
        rows.append((day.isoformat(), account, symbol, 1, value))
        day = date.fromordinal(day.toordinal() + 1)
    return rows


def _no_drop(fig: dict) -> None:
    managed = fig["data"][0]["y"]
    assert all(v is not None and v > 99.0 for v in managed), managed


def test_stale_account_flow_waits_for_its_next_snapshot(target) -> None:
    # A (brokerage) is exported on Nov 1 and Dec 1 only; B (Roth) daily.
    # $100k lands in A on Nov 10 and is invested; nothing moves: TWR is 0%.
    publish(target)
    add_positions(
        target,
        [
            ("2026-11-01", BROKERAGE, "VTI", 1, 100000.0),
            ("2026-12-01", BROKERAGE, "VTI", 2, 200000.0),
        ]
        + _daily(ROTH, "BND", 100000.0, "2026-11-01", "2026-12-01"),
    )
    add_activity(
        target,
        [
            (BROKERAGE, "2026-11-10", "contribution", "", "100000.00"),
            (BROKERAGE, "2026-11-10", "buy", "VTI", "-100000.00"),
        ],
    )
    total = row_of(view(target, "returns", period="all", as_of="2026-12-01"), "Total")
    assert total["twr"] == pytest.approx(0.0, abs=1e-6)
    assert total["net_flows"] == 100000.0
    _no_drop(view(target, "benchmark", period="all", as_of="2026-12-01"))


def test_newly_exported_account_has_no_minus_100_sub_period(target) -> None:
    # A's first export is Dec 1, after its Nov 10 contribution; B is daily.
    publish(target)
    add_positions(
        target,
        [("2026-12-01", BROKERAGE, "VTI", 1, 100000.0)]
        + _daily(ROTH, "BND", 100000.0, "2026-11-01", "2026-12-01"),
    )
    add_activity(
        target,
        [
            (BROKERAGE, "2026-11-10", "contribution", "", "100000.00"),
            (BROKERAGE, "2026-11-10", "buy", "VTI", "-100000.00"),
        ],
    )
    params = {"period": "all", "as_of": "2026-12-01"}
    total = row_of(view(target, "returns", **params), "Total")
    assert total["twr"] == pytest.approx(0.0, abs=1e-6)
    _no_drop(view(target, "benchmark", **params))


def test_flow_after_the_accounts_last_snapshot_is_partial_not_valued(target) -> None:
    publish(target)
    add_positions(
        target,
        [("2026-11-01", BROKERAGE, "VTI", 1, 100000.0)]
        + _daily(ROTH, "BND", 100000.0, "2026-11-01", "2026-12-01"),
    )
    add_activity(  # both histories start in time: only the late flow is partial
        target,
        [
            (ROTH, "2026-11-02", "fee", "", "0.00"),
            (BROKERAGE, "2026-11-02", "fee", "", "0.00"),
            (BROKERAGE, "2026-11-20", "contribution", "", "100000.00"),
        ],
    )
    total = row_of(view(target, "returns", period="all", as_of="2026-12-01"), "Total")
    assert total["twr"] == pytest.approx(0.0, abs=1e-6)
    assert total["flow_coverage"] == "partial" and total["status"] == "partial"


def _splits_only_prices(tmp_path: Path) -> perf.SqlPrices:
    import sqlite3  # pylint: disable=import-outside-toplevel

    from portfolio_utils.import_wizard.publish import (  # pylint: disable=import-outside-toplevel
        SqlTarget,
    )

    path = str(tmp_path / "fmp-splits.sqlite")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE equity_historical (symbol TEXT, date TEXT, close REAL, "
        "interval_type TEXT, adjustment_type TEXT, is_valid INTEGER)"
    )
    conn.executemany(
        "INSERT INTO equity_historical VALUES ('SPY', ?, ?, '1d', 'splits_only', 1)",
        BENCH_CLOSES["SPY"],
    )
    conn.commit()
    conn.close()
    return perf.SqlPrices(SqlTarget("fmp", lambda: sqlite3.connect(path), "sqlite"))


def test_benchmark_basis_is_shown_for_price_return(loaded, tmp_path: Path) -> None:
    prices = _splits_only_prices(tmp_path)
    rows = view(loaded, "returns", prices, period="ytd", blend="SPY:100")
    assert row_of(rows, "Total")["benchmark_basis"] == "price return"
    fields = [
        c["field"]
        for c in PERFORMANCE_WIDGETS["pm_pf_twr"]["data"]["table"]["columnsDefs"]
    ]
    assert "benchmark_basis" in fields
    fig = view(loaded, "benchmark", prices, period="ytd", blend="SPY:100")
    bench = fig["data"][1]
    assert bench["name"] == "SPY 100 (price return, daily rebalanced)"
    assert "price return, daily rebalanced" in fig["layout"]["title"]["text"]
