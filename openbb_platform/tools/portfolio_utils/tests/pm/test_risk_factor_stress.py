"""Tests for PM factor exposures and stress scenarios (#1503, AC-12 part b).

Synthetic fixtures only: prices come from an in-memory stub, positions and
the owner configuration from an isolated SQLite sandbox, fund data from a
stub. Nothing touches MySQL or FMP.
"""

# ruff: noqa: D102, D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import numpy as np
import pytest
import yaml
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import config_store, owner_config
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.validate import validate
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import factor, stress
from portfolio_utils.pm.asset_class import Classifier
from portfolio_utils.pm.rollup import Inputs, Position, build, mask_label
from portfolio_utils.pm.widgets import RISK_WIDGETS

from .test_drift import (
    AS_OF,
    AUTH,
    SNAPSHOT,
    TEMPLATES,
    TOKEN,
    StubFunds,
    _item,
    add_positions,
    config_items,
    publish,
)
from .test_risk import StubPrices, _days, _prices

ACCT = "Brokerage (****0001)"
GOAL_LABEL = "Goal 4111-1111-1111-1111"  # a label that must be masked
N = 250


def _result(positions=None, hmap=None, group_by="goal"):
    positions = positions or [
        Position(ACCT, "AAA", 600.0, 1, SNAPSHOT),
        Position(ACCT, "BBB", 400.0, 1, SNAPSHOT),
    ]
    inputs = Inputs(as_of=AS_OF, positions=positions, positions_as_of=SNAPSHOT)
    inputs.config = {
        "account": [{"label": "Brokerage ****0001", "tax_type": "taxable"}],
        "holding_map": hmap
        or [
            {"symbol": "AAA", "goal": "Growth"},
            {"symbol": "BBB", "goal": GOAL_LABEL},
        ],
    }
    return build(inputs, group_by)


def _factors(n: int = N, seed: int = 11):
    rng = np.random.default_rng(seed)
    spy = rng.normal(0.0004, 0.01, n)
    iwm = spy + rng.normal(0, 0.006, n)
    iwf = spy + rng.normal(0, 0.004, n)
    iwd = iwf + rng.normal(0, 0.005, n)
    return spy, iwm, iwd, iwf


def _stub(
    betas=(1.2, 0.4, -0.3), noise=0.001, n=N, proxies=("SPY", "IWM", "IWD", "IWF")
):
    spy, iwm, iwd, iwf = _factors(n)
    rng = np.random.default_rng(3)
    aaa = (
        0.0002
        + betas[0] * spy
        + betas[1] * (iwm - spy)
        + betas[2] * (iwd - iwf)
        + rng.normal(0, noise, n)
    )
    dates = _days(n + 1)
    series = {
        "SPY": _prices(spy, dates),
        "IWM": _prices(iwm, dates),
        "IWD": _prices(iwd, dates),
        "IWF": _prices(iwf, dates),
        "AAA": _prices(aaa, dates),
        "BBB": _prices(aaa, dates),
    }
    return StubPrices(
        {s: v for s, v in series.items() if s in proxies or s in ("AAA", "BBB")}
    )


# -- factor exposures ---------------------------------------------------------------
def test_ols_hand_checked() -> None:
    # dx = -1.5,-.5,.5,1.5; dy = -1.75,-.75,.25,2.25: Sxy 6.5 / Sxx 5 = 1.3;
    # alpha 2.75 - 1.3 * 2.5 = -0.5; SSE .30, SST 8.75: R2 = 1 - .3/8.75.
    fit = factor.ols([1.0, 2.0, 3.0, 5.0], [[1.0, 2.0, 3.0, 4.0]])
    assert fit is not None
    alpha, betas, r2 = fit
    assert alpha == pytest.approx(-0.5)
    assert betas == pytest.approx([1.3])
    assert r2 == pytest.approx(1 - 0.30 / 8.75)
    assert factor.ols([1.0, 2.0, 3.0], [[1.0, 1.0, 1.0]]) is None  # flat factor


def test_factor_regression_recovers_known_betas() -> None:
    doc = factor.analyse(_result(), _stub((1.2, 0.4, -0.3)), AS_OF)
    total = doc["rows"][0]
    assert total["series"] == "Total" and total["status"] == "ok"
    assert total["beta_market"] == pytest.approx(1.2, abs=0.05)
    assert total["beta_size"] == pytest.approx(0.4, abs=0.05)
    assert total["beta_value"] == pytest.approx(-0.3, abs=0.05)
    assert total["r2"] > 0.9 and total["observations"] == N
    assert "split-adjusted" in doc["basis"] and "split-adjusted" in total["basis"]


def test_market_beta_hand_checked_against_cov_over_var() -> None:
    stub = _stub((1.5, 0.0, 0.0), noise=0.004, proxies=("SPY",))
    doc = factor.analyse(_result(), stub, AS_OF)
    total = doc["rows"][0]
    closes = stub.series
    spy = np.diff([c for _, c in closes["SPY"]]) / [c for _, c in closes["SPY"]][:-1]
    aaa = np.diff([c for _, c in closes["AAA"]]) / [c for _, c in closes["AAA"]][:-1]
    expected = np.cov(aaa, spy, ddof=1)[0, 1] / np.var(spy, ddof=1)
    r2 = np.corrcoef(aaa, spy)[0, 1] ** 2
    assert total["beta_market"] == pytest.approx(expected, abs=1e-6)
    assert total["r2"] == pytest.approx(r2, abs=1e-6)
    # Size and value proxies have no prices: not fitted, never 0.
    assert total["beta_size"] is None and total["beta_value"] is None
    assert doc["factors"] == ["market"]
    assert "IWM" in doc["reason"] and "IWD" in doc["reason"]


def test_fewer_than_60_aligned_returns_is_unknown_with_a_reason() -> None:
    doc = factor.analyse(_result(), _stub(n=40), AS_OF)
    for row in doc["rows"]:
        assert row["status"] == "unknown"
        assert row["beta_market"] is None and row["r2"] is None
        assert "60" in row["reason"]


def test_59_aligned_returns_with_the_factors_is_unknown() -> None:
    from portfolio_utils.pm import risk  # pylint: disable=import-outside-toplevel

    days = _days(59)
    rng = np.random.default_rng(5)
    m = {d: float(v) for d, v in zip(days, rng.normal(0, 0.01, 59))}
    series = risk.Series("x", "ok", returns={d: 2 * v for d, v in m.items()})
    # pylint: disable-next=protected-access
    row = factor._row("x", series, {"market": m})
    assert row["status"] == "unknown" and row["beta_market"] is None
    assert row["reason"].startswith("59 aligned daily returns < 60")


def test_no_market_proxy_is_unknown_never_zero() -> None:
    doc = factor.analyse(_result(), _stub(proxies=()), AS_OF)
    assert doc["status"] == "unknown" and "SPY" in doc["reason"]
    assert all(r["beta_market"] is None for r in doc["rows"])


def test_no_price_reader_is_unavailable() -> None:
    doc = factor.analyse(_result(), None, AS_OF)
    assert doc["status"] == "unavailable"
    assert all(r["status"] == "unavailable" for r in doc["rows"])


def test_factor_rows_mask_labels_and_logs_carry_counts_only(caplog) -> None:
    with caplog.at_level(logging.INFO, logger="portfolio_utils.pm"):
        rows = factor.render_result(_result(), "risk_factors", {}, _stub())
    names = {r["series"] for r in rows}
    assert "Growth" in names and GOAL_LABEL not in names
    assert any("****1111" in n for n in names)
    text = caplog.text
    assert "4111" not in text and "600" not in text and "Growth" not in text


# -- stress scenarios ---------------------------------------------------------------
STRESS_POS = [
    Position(ACCT, "VTI", 600.0, 1, SNAPSHOT),
    Position(ACCT, "BND", 340.0, 1, SNAPSHOT),
    Position(ACCT, "FUNDX", 60.0, 1, SNAPSHOT),  # nobody classified it
]
STRESS_MAP = [
    {"symbol": "VTI", "goal": "Growth", "asset_class": "equity"},
    {"symbol": "BND", "goal": GOAL_LABEL, "asset_class": "bonds"},
    {"symbol": "FUNDX", "goal": "Growth"},
]


def _stress_result():
    return _result(list(STRESS_POS), STRESS_MAP)


def _owner(name: str, **shocks) -> list[dict]:
    out = []
    for key, pct in shocks.items():
        target = {"symbol": key} if key.isupper() else {"asset_class": key}
        out.append({"scenario": name, "shock_pct": pct, **target})
    return out


def test_stress_hand_checked_and_unshocked_holding_is_not_zero() -> None:
    config = {"stress_scenario": _owner("Owner crash", equity=-20, bonds=5)}
    doc = stress.analyse(_stress_result(), config, Classifier({}, None))
    (row,) = [r for r in doc["rows"] if r["scenario"] == "Owner crash"]
    # VTI 600 * -20% = -120; BND 340 * +5% = +17; FUNDX 60 not shocked.
    assert row["impact"] == pytest.approx(-103.0)
    assert row["impact_pct"] == pytest.approx(-10.96)  # -103 / 940 shocked only
    assert row["shocked_value"] == pytest.approx(940.0)
    assert row["not_shocked_value"] == pytest.approx(60.0)
    assert row["status"] == "partial" and "1 holding not shocked" in row["reason"]
    assert row["source"] == "owner"
    detail = [d for d in doc["detail"] if d["scenario"] == "Owner crash"]
    fundx = next(d for d in detail if d["symbol"] == "FUNDX")
    assert fundx["shock"] == "not shocked"
    assert fundx["shock_pct"] is None and fundx["pnl"] is None
    vti = next(d for d in detail if d["symbol"] == "VTI")
    assert vti["pnl"] == pytest.approx(-120.0) and vti["shock_pct"] == -20


def test_impact_pct_is_relative_to_shocked_value_only() -> None:
    result = _result(
        [
            Position(ACCT, "VTI", 100.0, 1, SNAPSHOT),
            Position(ACCT, "FUNDX", 100.0, 1, SNAPSHOT),
        ],
        [{"symbol": "VTI", "goal": "Growth", "asset_class": "equity"}],
    )
    config = {"stress_scenario": _owner("Half", equity=-50)}
    doc = stress.analyse(result, config, Classifier({}, None))
    (row,) = [r for r in doc["rows"] if r["scenario"] == "Half"]
    assert row["impact"] == pytest.approx(-50.0)
    assert row["impact_pct"] == pytest.approx(-50.0)
    assert row["not_shocked_value"] == pytest.approx(100.0)


def test_default_scenario_names_survive_label_masking() -> None:
    for sc in stress.DEFAULTS:
        assert mask_label(sc.name) == sc.name


def test_symbol_shock_wins_over_asset_class() -> None:
    config = {"stress_scenario": _owner("Single name", equity=-20, VTI=-50)}
    doc = stress.analyse(_stress_result(), config, Classifier({}, None))
    (row,) = [r for r in doc["rows"] if r["scenario"] == "Single name"]
    assert row["impact"] == pytest.approx(-300.0)  # VTI only; BND not shocked
    assert row["worst"] == "Growth"


def test_defaults_are_labelled_and_owner_overrides_by_name() -> None:
    doc = stress.analyse(_stress_result(), {}, Classifier({}, None))
    defaults = [r for r in doc["rows"] if r["source"] == "default"]
    assert 2 <= len(defaults) <= 3
    assert all("(default)" in r["scenario"] for r in defaults)
    name = defaults[0]["scenario"]
    config = {"stress_scenario": _owner(name, equity=-1)}
    again = stress.analyse(_stress_result(), config, Classifier({}, None))
    (row,) = [r for r in again["rows"] if r["scenario"] == name]
    assert row["source"] == "owner" and row["impact"] == pytest.approx(-6.0)


def test_scenario_matching_nothing_is_unknown_never_zero() -> None:
    config = {"stress_scenario": _owner("Gold only", GLD=-30)}
    doc = stress.analyse(_stress_result(), config, Classifier({}, None))
    (row,) = [r for r in doc["rows"] if r["scenario"] == "Gold only"]
    assert row["status"] == "unknown"
    assert row["impact"] is None and row["impact_pct"] is None


def test_unknown_value_and_bank_cash() -> None:
    pos = [
        Position(ACCT, "VTI", 600.0, 1, SNAPSHOT),
        Position(ACCT, "BND", None, 1, SNAPSHOT),
    ]
    config = {"stress_scenario": _owner("Crash", equity=-10, bonds=-10)}
    doc = stress.analyse(_result(pos, STRESS_MAP), config, Classifier({}, None))
    (row,) = [r for r in doc["rows"] if r["scenario"] == "Crash"]
    assert row["impact"] == pytest.approx(-60.0) and row["unknown_values"] == 1
    assert row["status"] == "partial" and "unknown value" in row["reason"]


def test_stress_labels_masked_and_logs_counts_only(caplog) -> None:
    config = {"stress_scenario": _owner("Plan 12345678", bonds=-10)}
    with caplog.at_level(logging.INFO, logger="portfolio_utils.pm"):
        doc = stress.analyse(_stress_result(), config, Classifier({}, None))
    text = repr(doc)
    assert "12345678" not in text and "4111-1111" not in text
    assert "****5678" in text
    assert "600" not in caplog.text and "Plan" not in caplog.text


# -- owner config: kind, template, wizard ---------------------------------------------
def _wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    tgt = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, tgt)


def _upload(wizard: Wizard, data: bytes) -> dict:
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner",
            doc_type="stress_scenarios_csv",
            filename="stress_scenarios.csv",
            data=data,
            as_of=date(2026, 3, 1),
        )
    )
    return wizard.process(upload_id)


def test_template_imports_through_the_wizard(tmp_path: Path) -> None:
    wizard = _wizard(tmp_path)
    state = _upload(wizard, (TEMPLATES / "stress_scenarios.csv").read_bytes())
    assert state["state"] == "blocked", state.get("reason")
    assert {r["values"]["kind"] for r in state["records"]} == {"stress_scenario"}
    wizard.accept(state["upload_id"])
    (version,) = config_store.versions(wizard.target, "household")
    assert "stress_scenario" in version["kinds"]


@pytest.mark.parametrize(
    "bad",
    [
        b"scenario,asset_class,symbol,shock_pct\nX,equity,VTI,-10\n",  # both
        b"scenario,asset_class,symbol,shock_pct\nX,,,-10\n",  # neither
        b"scenario,asset_class,shock_pct\nX,equity,-150\n",  # below -100%
        b"scenario,asset_class,shock_pct\nX,stocks,-10\n",  # unknown class
        b"scenario,asset_class,shock_pct\nX,equity,=1+1\n",  # formula
    ],
)
def test_bad_stress_rows_are_quarantined(tmp_path: Path, bad: bytes) -> None:
    state = _upload(_wizard(tmp_path), bad)
    assert state["state"] == "failed" and state["quarantined"], state


def test_yaml_section_validates() -> None:
    tree = {
        "schema_version": 1,
        "stress_scenarios": _owner("Rates", bonds=-12, equity=-8),
    }
    checked = validate(yaml.safe_dump(tree).encode(), "c.yaml")
    result = owner_config.extract_config("config_yaml", checked, None)
    assert not result.problem, result.problem
    assert not owner_config.check_merged([r.values for r in result.records])


# -- HTTP and manifest ----------------------------------------------------------------
@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    target = sandbox_target(str(tmp_path / "sandbox.sqlite"))
    shocks = _owner("Owner crash", equity=-20, bonds=5)
    publish(target, config_items(extra=[_item("stress_scenario", s) for s in shocks]))
    add_positions(target)
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    stub = _stub()
    stub.series["VTI"] = stub.series["AAA"]
    stub.series["BND"] = stub.series["BBB"]
    monkeypatch.setattr(factor, "price_data_from_env", lambda: stub)
    monkeypatch.setattr(stress, "fund_data_from_env", StubFunds)
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    return TestClient(create_app(Wizard(store, target)))


@pytest.mark.parametrize("view_name", factor.VIEWS + stress.VIEWS)
def test_routes_are_token_gated(client: TestClient, monkeypatch, view_name) -> None:
    url = f"/pm/{view_name}"
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(url, headers=AUTH, params={"as_of": AS_OF}).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


def test_http_stress_on_real_holdings(client: TestClient) -> None:
    rows = client.get(
        "/pm/risk_stress", headers=AUTH, params={"as_of": AS_OF, "group_by": "goal"}
    ).json()
    (row,) = [r for r in rows if r["scenario"] == "Owner crash"]
    # VTI 600 (equity) -120, BND 340 (bonds) +17, FUNDX 60 unclassified.
    assert row["impact"] == pytest.approx(-103.0)
    assert row["not_shocked_value"] == pytest.approx(60.0)


def test_http_factors_on_real_holdings(client: TestClient) -> None:
    rows = client.get(
        "/pm/risk_factors", headers=AUTH, params={"as_of": AS_OF, "group_by": "goal"}
    ).json()
    assert rows[0]["series"] == "Total" and rows[0]["observations"] == N


def test_manifest_serves_the_factor_and_stress_widgets() -> None:
    served = widgets_manifest()
    assert {"pm_rk_factor", "pm_rk_stress"} <= set(RISK_WIDGETS)
    for wid in ("pm_rk_factor", "pm_rk_stress"):
        assert served[wid]["endpoint"] == RISK_WIDGETS[wid]["endpoint"]
        assert "MOCK" not in served[wid]["name"]
        names = {p["paramName"] for p in served[wid]["params"]}
        assert {"household_id", "account_scope", "as_of", "group_by"} <= names
