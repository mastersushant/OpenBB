"""Tests for PM allocation, drift and asset location (#1501, AC-10).

Synthetic fixtures only. The publish target is an isolated SQLite sandbox
under ``tmp_path`` and fund reference data comes from an in-memory stub;
nothing here touches MySQL or FMP (the package conftest also installs the DB
guard).
"""

# ruff: noqa: D102, D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import config_store, owner_config
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import SqlTarget, sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.validate import validate
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import drift
from portfolio_utils.pm.asset_class import (
    CLASSES,
    UNCLASSIFIED,
    Classifier,
    SqlFundData,
    normalize,
)
from portfolio_utils.pm.widgets import DRIFT_WIDGETS

TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
HOUSEHOLD = "synthetic-household"
SNAPSHOT = "2026-06-30"
AS_OF = "2026-07-01"
BROKERAGE, ROTH = "Brokerage ****0001", "Roth IRA ****0003"
TEMPLATES = (
    Path(__file__).resolve().parents[5] / "deploy" / "docker" / "advisor-templates"
)

# Growth 660 (66%) vs a 60% target, Income 340 (34%) vs 40%: 6 pp drift each.
POSITIONS = [
    ("Brokerage (****0001)", "VTI", 10, 600.0),
    ("Roth IRA (****0003)", "FUNDX", 5, 60.0),  # a fund nobody classified
    ("Brokerage (****0001)", "BND", 10, 340.0),
]
TOTAL = 1000.0


class StubFunds:
    """In-memory fund reference data (the fmp_cached shape, synthetic)."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.info = {
            "VTI": {"asset_class": "Equity"},
            "BND": {"assetClass": "Fixed Income"},
            "AOR": {"asset_class": "Asset Allocation"},
        }
        self.prof = {
            "VTI": {"isEtf": True, "isFund": False},
            "BND": {"isEtf": True, "isFund": False},
            "AOR": {"isEtf": True, "isFund": False},
            "FUNDX": {"isEtf": False, "isFund": True},
            "AAPL": {"isEtf": False, "isFund": False},
            "MSFT": {"isEtf": False, "isFund": False},
        }
        self.holdings = {
            "AOR": [
                {"symbol": "AAPL", "weight": 30.0},
                {"symbol": "MSFT", "weight": 30.0},
                {"symbol": "912828XX0", "weight": 40.0},  # a bond: no profile
            ]
        }

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("synthetic outage")

    def etf_info(self, symbol: str) -> dict[str, Any] | None:
        self._check()
        return self.info.get(symbol)

    def profiles(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        self._check()
        return {s: self.prof[s] for s in symbols if s in self.prof}

    def etf_holdings(self, symbol: str) -> list[dict[str, Any]]:
        self._check()
        return self.holdings.get(symbol, [])


def _item(kind: str, payload: dict) -> dict:
    return {
        "kind": kind,
        "key": owner_config.item_key(kind, payload),
        "schema_version": owner_config.SCHEMA_VERSION,
        "payload": payload,
    }


def config_items(bands: list[dict] | None = None, extra=()) -> list[dict]:
    accounts = [
        {
            "label": BROKERAGE,
            "institution": "fidelity",
            "type": "brokerage",
            "tax_type": "taxable",
            "cadence_days": 30,
        },
        {
            "label": ROTH,
            "institution": "fidelity",
            "type": "retirement",
            "tax_type": "tax_free",
            "cadence_days": 30,
        },
    ]
    hmap = [
        {"symbol": "VTI", "goal": "Growth"},
        {"symbol": "FUNDX", "goal": "Growth"},
        {"symbol": "BND", "goal": "Income"},
    ]
    if bands is None:
        bands = [
            {"dimension": "goal", "bucket": "Growth", "target_pct": 60},
            # The owner's own band: Income's 6 pp drift is inside it.
            {"dimension": "goal", "bucket": "Income", "target_pct": 40, "band_pp": 7},
        ]
    return (
        [_item("account", a) for a in accounts]
        + [_item("goal", {"name": g}) for g in ("Growth", "Income")]
        + [_item("holding_map", m) for m in hmap]
        + [_item("target_band", b) for b in bands]
        + list(extra)
    )


def publish(target, items=None, as_of="2026-01-01") -> None:
    items = items or config_items()
    config_store.publish_config(
        target,
        household=HOUSEHOLD,
        as_of=as_of,
        review_every_days=365,
        covered=sorted({i["kind"] for i in items}),
        new_items=items,
        receipt_id=f"r-{as_of}",
        source_sha256="0" * 64,
    )


def add_positions(target, rows=POSITIONS, snapshot=SNAPSHOT) -> None:
    conn = target.connect()
    conn.executemany(
        "INSERT INTO Portfolio_Positions (snapshot_date, account_name, symbol, "
        "quantity, current_value) VALUES (?, ?, ?, ?, ?)",
        [(snapshot, a, s, q, v) for a, s, q, v in rows],
    )
    conn.commit()
    conn.close()


@pytest.fixture
def target(tmp_path: Path):
    return sandbox_target(str(tmp_path / "sandbox.sqlite"))


@pytest.fixture
def loaded(target):
    publish(target)
    add_positions(target)
    return target


def view(target, name: str, data=None, **params) -> Any:
    params.setdefault("as_of", AS_OF)
    return drift.render(
        target, name, {k: str(v) for k, v in params.items()}, data=data or StubFunds()
    )


# -- classifier -----------------------------------------------------------------
def test_classifier_order_and_unclassified_fund() -> None:
    funds = StubFunds()
    clf = Classifier({"FUNDY": "other"}, funds)
    assert clf.classify("VTI").shares == (("equity", 1.0),)
    assert clf.classify("VTI").basis == "etf_info"
    assert clf.classify("BND").shares == (("bonds", 1.0),)
    assert clf.classify("AAPL").basis == "profile"
    assert clf.classify("AAPL").shares == (("equity", 1.0),)
    assert clf.classify("CASH").shares == (("cash", 1.0),)
    # A fund with no asset class anywhere is unclassified, never equity.
    fund = clf.classify("FUNDX")
    assert fund.shares == ((UNCLASSIFIED, 1.0),) and fund.status == "unknown"
    # The owner override wins over everything, even the fund data.
    assert clf.classify("FUNDY").shares == (("other", 1.0),)
    assert Classifier({"VTI": "bonds"}, funds).classify("VTI").basis == "owner"
    # A holding-map asset class is mapped on whole words only.
    assert clf.classify("FUNDX", "US equity").shares == (("equity", 1.0),)
    assert clf.classify("FUNDX", "Equitable fund").shares == ((UNCLASSIFIED, 1.0),)


def test_look_through_splits_a_mixed_fund() -> None:
    got = Classifier({}, StubFunds()).classify("AOR")
    assert got.basis == "look_through"
    assert dict(got.shares) == {"equity": 0.6, UNCLASSIFIED: 0.4}


def test_look_through_reads_fractional_weights_as_fractions() -> None:
    funds = StubFunds()
    funds.info["SPYX"] = {}
    funds.prof["SPYX"] = {"isEtf": True, "isFund": False}
    funds.holdings["SPYX"] = [  # weights as fractions of 1, not percent
        {"symbol": "AAPL", "weight": 0.07},
        {"symbol": "MSFT", "weight": 0.93},
    ]
    got = Classifier({}, funds).classify("SPYX")
    assert got.basis == "look_through"
    assert dict(got.shares)["equity"] == pytest.approx(1.0)


class CountingFunds(StubFunds):
    """Fund data that is down and counts every attempt to reach it."""

    def __init__(self) -> None:
        super().__init__(fail=True)
        self.calls = 0

    def _check(self) -> None:
        self.calls += 1
        super()._check()


def test_fund_data_outage_stops_further_lookups_in_a_request() -> None:
    funds = CountingFunds()
    clf = Classifier({}, funds)
    got = [clf.classify(s) for s in ("VTI", "BND", "AOR", "FUNDX")]
    assert funds.calls == 1
    assert {g.status for g in got} == {"unavailable"}
    assert {g.shares for g in got} == {((UNCLASSIFIED, 1.0),)}


def test_fund_data_unavailable_is_not_unknown() -> None:
    got = Classifier({}, StubFunds(fail=True)).classify("VTI")
    assert got.shares == ((UNCLASSIFIED, 1.0),) and got.status == "unavailable"
    nodata = Classifier({}, None).classify("VTI")
    assert nodata.shares == ((UNCLASSIFIED, 1.0),) and nodata.status == "unavailable"
    # The owner's override needs no fund data.
    assert Classifier({"VTI": "equity"}, None).classify("VTI").status == "ok"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("US equity", "equity"),
        ("Intl Equities", "equity"),
        ("Bonds", "bonds"),
        ("Fixed income", "bonds"),
        ("Money market", "cash"),
        ("Real estate", "other"),
        ("equitable", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_whole_words(label, expected) -> None:
    assert normalize(label) == expected


def test_sql_fund_data_reads_data_json(tmp_path: Path) -> None:
    import sqlite3  # pylint: disable=import-outside-toplevel

    path = str(tmp_path / "fmp.sqlite")
    conn = sqlite3.connect(path)
    for table in ("etf_info", "equity_profile", "etf_holdings"):
        conn.execute(
            f"CREATE TABLE {table} (symbol TEXT, data_json TEXT, is_valid INTEGER, "
            "cached_at TEXT)"
        )
    conn.execute(
        "INSERT INTO etf_info VALUES ('VTI', '{\"asset_class\": \"Equity\"}', 1, '1')"
    )
    conn.execute(
        "INSERT INTO equity_profile VALUES ('AAPL', '{\"isEtf\": false}', 1, '1')"
    )
    conn.execute(
        "INSERT INTO etf_holdings VALUES "
        "('VTI', '{\"symbol\": \"AAPL\", \"weight\": 5}', 1, '1')"
    )
    conn.commit()
    conn.close()
    data = SqlFundData(SqlTarget("fmp", lambda: sqlite3.connect(path), "sqlite"))
    assert data.etf_info("VTI") == {"asset_class": "Equity"}
    assert data.etf_info("NOPE") is None
    assert data.profiles(["AAPL", "NOPE"]) == {"AAPL": {"isEtf": False}}
    assert data.etf_holdings("VTI") == [{"symbol": "AAPL", "weight": 5}]


# -- allocation matrix ------------------------------------------------------------
def _cells(row: dict) -> float:
    return sum(row[c] or 0.0 for c in (*CLASSES, UNCLASSIFIED))


def test_matrix_sums_to_total_and_shows_unclassified(loaded) -> None:
    rows = view(loaded, "allocation_matrix", group_by="goal")
    by = {r["group"]: r for r in rows}
    assert by["Growth"]["equity"] == 600.0 and by["Growth"][UNCLASSIFIED] == 60.0
    assert by["Income"]["bonds"] == 340.0
    for row in rows:
        assert _cells(row) == pytest.approx(row["total"], abs=0.01), row
    assert by["Total"]["total"] == TOTAL
    assert sum(r["total"] for r in rows if r["group"] != "Total") == TOTAL
    # The unclassified fund never counts as equity.
    assert by["Total"]["equity"] == 600.0


def test_asset_location_by_tax_bucket_sums_to_total(loaded) -> None:
    rows = view(loaded, "asset_location")
    by = {r["tax_bucket"]: r for r in rows}
    assert by["Taxable"]["equity"] == 600.0 and by["Taxable"]["bonds"] == 340.0
    assert by["Tax-free"][UNCLASSIFIED] == 60.0
    assert by["Total"]["total"] == TOTAL
    assert sum(r["total"] for r in rows if r["tax_bucket"] != "Total") == TOTAL
    for row in rows:
        assert _cells(row) == pytest.approx(row["total"], abs=0.01)


def test_unknown_stale_and_unavailable_stay_distinct(target, tmp_path) -> None:
    publish(target)
    add_positions(target, POSITIONS + [("Brokerage (****0001)", "VXUS", 3, 0.0)])
    rows = view(target, "allocation_matrix", group_by="goal")
    unassigned = next(r for r in rows if r["group"] == "Unassigned")
    assert unassigned["total"] is None and unassigned["unknown_values"] == 1
    assert unassigned["status"] == "unknown"
    # Old positions: stale, values kept.
    stale = sandbox_target(str(tmp_path / "stale.sqlite"))
    publish(stale)
    add_positions(stale, snapshot="2026-01-02")
    rows = view(stale, "allocation_matrix", group_by="goal")
    assert {r["status"] for r in rows} == {"stale"}
    assert rows[-1]["total"] == TOTAL
    # Store down: unavailable, no invented numbers.
    broken = SqlTarget("x", _raise, "sqlite")
    rows = view(broken, "allocation_matrix")
    assert rows[0]["status"] == "unavailable" and rows[0]["total"] is None
    # Fund data down: classification unavailable, values still counted.
    rows = view(target, "allocation_matrix", data=StubFunds(fail=True))
    total = next(r for r in rows if r["group"] == "Total")
    assert total["classification"] == "unavailable" and total[UNCLASSIFIED] == TOTAL


def _raise():
    raise ConnectionError("synthetic outage")


def test_labels_are_masked(target) -> None:
    secret = "Goal 1234 5678"  # noqa: S105  # nosec B105
    items = config_items(
        bands=[
            {"dimension": "goal", "bucket": secret, "target_pct": 60},
            {"dimension": "goal", "bucket": "Income", "target_pct": 40},
        ],
        extra=[_item("goal", {"name": secret})],
    )
    for item in items:
        if item["kind"] == "holding_map" and item["payload"]["goal"] == "Growth":
            item["payload"]["goal"] = secret
    publish(target, items)
    add_positions(target)
    text = repr(view(target, "allocation_matrix")) + repr(view(target, "drift"))
    assert "1234" not in text and "****5678" in text


# -- drift -------------------------------------------------------------------------
def test_sixty_forty_drift_is_six_pp_out_of_band_and_first(loaded) -> None:
    rows = view(loaded, "drift", group_by="goal")
    first = rows[0]
    assert first["group"] == "Growth"
    assert first["actual"] == pytest.approx(0.66) and first["target"] == 0.6
    assert first["drift_pp"] == 6.0 and first["band_pp"] == 5.0
    assert first["band_source"] == "default"
    assert first["band_status"] == "out of band"
    income = rows[1]
    assert income["drift_pp"] == -6.0 and income["band_source"] == "owner"
    assert income["band_status"] == "in band"


def test_drift_sorts_out_of_band_first_by_largest_absolute_drift(target) -> None:
    bands = [
        {"dimension": "goal", "bucket": "Growth", "target_pct": 63},  # +3 in
        {"dimension": "goal", "bucket": "Income", "target_pct": 27},  # +7 out
        {"dimension": "goal", "bucket": "Cash", "target_pct": 10},  # -10 out
    ]
    publish(target, config_items(bands))
    add_positions(target)
    rows = view(target, "drift", group_by="goal")
    assert [r["group"] for r in rows] == ["Cash", "Income", "Growth"]
    assert rows[0]["actual"] == 0.0 and rows[0]["drift_pp"] == -10.0
    assert [r["band_status"] for r in rows] == ["out of band", "out of band", "in band"]


def test_groups_without_a_target_are_listed_last(target) -> None:
    publish(target, config_items(bands=[]))
    add_positions(target, POSITIONS + [("Brokerage (****0001)", "XOM", 1, 10.0)])
    rows = view(target, "drift", group_by="goal")
    assert {r["band_status"] for r in rows} == {"no target"}
    assert all(r["drift_pp"] is None and r["target"] is None for r in rows)
    assert "Unassigned" in {r["group"] for r in rows}


def test_drift_bands_chart_and_target_drift(loaded) -> None:
    fig = view(loaded, "drift_bands", group_by="goal")
    (bar,) = [t for t in fig["data"] if t["type"] == "bar"]
    assert bar["y"][0] == "Growth" and bar["x"][0] == 6.0
    extra = [
        _item("asset_class_target", {"asset_class": "equity", "target_pct": 60}),
        _item(
            "asset_class_target",
            {"asset_class": "bonds", "target_pct": 40, "band_pp": 10},
        ),
        _item("asset_class_override", {"symbol": "FUNDX", "asset_class": "equity"}),
    ]
    publish(loaded, config_items(extra=extra), as_of="2026-02-01")
    doc = drift.target_drift(
        loaded, {"as_of": AS_OF}, data=StubFunds()
    )  # 66 equity / 34 bonds
    rows = {r["asset_class"]: r for r in doc["rows"]}
    assert rows["equity"]["drift_pp"] == 6.0
    assert rows["equity"]["band_status"] == "out of band"
    assert rows["bonds"]["band_status"] == "in band"
    assert doc["rows"][0]["asset_class"] == "equity"
    fig = view(loaded, "target_drift")
    assert [t["name"] for t in fig["data"]] == ["Current %", "Target %"]


ASSET_TARGETS = [
    _item("asset_class_target", {"asset_class": "equity", "target_pct": 60}),
    _item("asset_class_target", {"asset_class": "bonds", "target_pct": 40}),
]


def test_target_drift_is_unknown_when_fund_data_is_unavailable(target) -> None:
    publish(target, config_items(extra=ASSET_TARGETS))
    add_positions(target, [("Brokerage (****0001)", "VTI", 10, 1000.0)])
    doc = drift.target_drift(target, {"as_of": AS_OF}, data=StubFunds(fail=True))
    rows = {r["asset_class"]: r for r in doc["rows"]}
    assert doc["classification"] == "unavailable"
    for cls in ("equity", "bonds"):
        assert rows[cls]["band_status"] == "unknown" and rows[cls]["drift_pp"] is None
    fig = view(target, "target_drift", data=StubFunds(fail=True))
    assert "out of band" not in fig["layout"]["title"]["text"]


def test_target_drift_is_unknown_when_unclassified_exceeds_the_band(target) -> None:
    # AOR's look-through leaves 40 % unclassified (status ok): wider than 5 pp.
    publish(target, config_items(extra=ASSET_TARGETS))
    add_positions(target, [("Brokerage (****0001)", "AOR", 10, 1000.0)])
    doc = drift.target_drift(target, {"as_of": AS_OF}, data=StubFunds())
    rows = {r["asset_class"]: r for r in doc["rows"]}
    assert doc["classification"] == "ok"
    assert rows["equity"]["band_status"] == "unknown"
    assert rows["equity"]["drift_pp"] is None


def test_target_drift_computed_when_small_unclassified_is_within_band(
    target,
) -> None:
    # FUNDX has no fund data (classification unknown) but is only 2 % of the
    # mix, inside the 5 pp band: drift is still computed, with a note.
    publish(target, config_items(extra=ASSET_TARGETS))
    add_positions(
        target,
        [
            ("Brokerage (****0001)", "VTI", 10, 640.0),
            ("Brokerage (****0001)", "BND", 10, 340.0),
            ("Roth IRA (****0003)", "FUNDX", 1, 20.0),
        ],
    )
    doc = drift.target_drift(target, {"as_of": AS_OF}, data=StubFunds())
    rows = {r["asset_class"]: r for r in doc["rows"]}
    assert doc["classification"] == "unknown"
    assert rows["equity"]["drift_pp"] == 4.0
    assert rows["equity"]["band_status"] == "in band"
    assert rows["bonds"]["drift_pp"] == -6.0
    assert rows["bonds"]["band_status"] == "out of band"
    assert any("2.0 pp unclassified" in n for n in doc["notes"])


def test_target_drift_is_unknown_when_fund_data_is_down_even_if_small(
    target,
) -> None:
    # Owner overrides classify 98 %; FUNDX (2 %) hits a fund-data outage.
    extra = [
        *ASSET_TARGETS,
        _item("asset_class_override", {"symbol": "VTI", "asset_class": "equity"}),
        _item("asset_class_override", {"symbol": "BND", "asset_class": "bonds"}),
    ]
    publish(target, config_items(extra=extra))
    add_positions(
        target,
        [
            ("Brokerage (****0001)", "VTI", 10, 640.0),
            ("Brokerage (****0001)", "BND", 10, 340.0),
            ("Roth IRA (****0003)", "FUNDX", 1, 20.0),
        ],
    )
    doc = drift.target_drift(target, {"as_of": AS_OF}, data=StubFunds(fail=True))
    rows = {r["asset_class"]: r for r in doc["rows"]}
    assert doc["classification"] == "unavailable"
    assert rows["bonds"]["band_status"] == "unknown"
    assert rows["bonds"]["drift_pp"] is None
    assert not any("pp unclassified" in n for n in doc["notes"])


def test_target_drift_without_targets_says_so(loaded) -> None:
    doc = drift.target_drift(loaded, {"as_of": AS_OF}, data=StubFunds())
    assert all(r["band_status"] == "no target" for r in doc["rows"])
    assert any("asset_class_targets" in n for n in doc["notes"])


def test_bad_params_raise_value_error(loaded) -> None:
    with pytest.raises(ValueError):
        view(loaded, "drift", group_by="country")
    with pytest.raises(KeyError):
        view(loaded, "nope")


def test_logs_carry_counts_only(loaded, caplog) -> None:
    with caplog.at_level(logging.DEBUG, logger="portfolio_utils.pm"):
        view(loaded, "allocation_matrix")
        view(loaded, "drift")
    text = caplog.text
    assert "600" not in text and "Growth" not in text and "0001" not in text


# -- owner inputs ----------------------------------------------------------------
@pytest.fixture
def wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    tgt = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, tgt)


def _upload(wizard: Wizard, data: bytes, doc_type: str, name: str) -> dict:
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner",
            doc_type=doc_type,
            filename=name,
            data=data,
            as_of=date(2026, 3, 1),
        )
    )
    return wizard.process(upload_id)


@pytest.mark.parametrize(
    ("doc_type", "name", "kind"),
    [
        (
            "asset_class_overrides_csv",
            "asset_class_overrides.csv",
            "asset_class_override",
        ),
        ("asset_class_targets_csv", "asset_class_targets.csv", "asset_class_target"),
    ],
)
def test_templates_import_through_the_wizard(wizard, doc_type, name, kind) -> None:
    state = _upload(wizard, (TEMPLATES / name).read_bytes(), doc_type, name)
    assert state["state"] == "blocked", state.get("reason")
    assert {r["values"]["kind"] for r in state["records"]} == {kind}
    wizard.accept(state["upload_id"])
    (version,) = config_store.versions(wizard.target, "household")
    assert kind in version["kinds"]


def test_bad_asset_class_inputs_are_quarantined(wizard) -> None:
    bad = b"symbol,asset_class\nFUNDX,stocks\n"
    state = _upload(wizard, bad, "asset_class_overrides_csv", "o.csv")
    assert state["state"] == "failed" and state["quarantined"]
    uneven = b"asset_class,target_pct,band_pp\nequity,60,\nbonds,30,\n"
    state = _upload(wizard, uneven, "asset_class_targets_csv", "t.csv")
    assert state["quarantined"] and "100" in state["reason"]


def test_yaml_sections_validate() -> None:
    tree = {
        "schema_version": 1,
        "asset_class_overrides": [{"symbol": "FUNDX", "asset_class": "bonds"}],
        "asset_class_targets": [
            {"asset_class": "equity", "target_pct": 60, "band_pp": 5},
            {"asset_class": "bonds", "target_pct": 40},
        ],
    }
    data = yaml.safe_dump(tree).encode()
    checked = validate(data, "c.yaml")
    result = owner_config.extract_config("config_yaml", checked, None)
    assert not result.problem, result.problem
    assert not owner_config.check_merged([r.values for r in result.records])


# -- HTTP and manifest --------------------------------------------------------------
@pytest.fixture
def client(tmp_path: Path, monkeypatch, loaded) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.setattr(drift, "fund_data_from_env", StubFunds)
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    return TestClient(create_app(Wizard(store, loaded)))


ROUTES = [f"/pm/{v}" for v in drift.VIEWS if v != "target_drift"] + [
    "/advisor/target_drift"
]


@pytest.mark.parametrize("url", ROUTES)
def test_routes_are_token_gated(client: TestClient, monkeypatch, url) -> None:
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(url, headers=AUTH, params={"as_of": AS_OF}).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


def test_http_drift_and_bad_params(client: TestClient) -> None:
    rows = client.get(
        "/pm/drift", headers=AUTH, params={"as_of": AS_OF, "group_by": "goal"}
    ).json()
    assert rows[0]["group"] == "Growth" and rows[0]["band_status"] == "out of band"
    bad = client.get("/advisor/target_drift", headers=AUTH, params={"as_of": "x"})
    assert bad.status_code == 422
    assert (
        client.get("/pm/drift", headers=AUTH, params={"group_by": "z"}).status_code
        == 422
    )


def test_manifest_serves_the_five_drift_widgets() -> None:
    served = widgets_manifest()
    for wid, spec in DRIFT_WIDGETS.items():
        assert served[wid]["endpoint"] == spec["endpoint"]
        assert "MOCK" not in served[wid]["name"]
        names = {p["paramName"] for p in served[wid]["params"]}
        assert {"household_id", "account_scope", "as_of"} <= names
    assert set(DRIFT_WIDGETS) == {
        "pm_ov_drift",
        "pm_al_matrix",
        "pm_al_bands",
        "pm_bk_location",
        "adv_plan_drift",
    }
    assert served["adv_plan_drift"]["endpoint"] == "advisor/target_drift"
