"""Advisor reports: input manifests and the report list (#1516, AC-25 part a)."""

# ruff: noqa: D103

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import intake, reports
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import SqlTarget, sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest

FIX = Path(__file__).parent / "fixtures"
TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROOT = Path(__file__).resolve().parents[5]
TEMPLATE = ROOT / "deploy/docker/advisor-templates/expected_documents.csv"
BASE = (FIX / "bofa_checking_synthetic.csv").read_bytes()
CORRECTED = BASE.replace(b"SYNTHETIC UTILITY", b"SYNTHETIC UTILITY CORRECTED")
ROUTES = ("/advisor/reports/list", "/advisor/reports/manifest")
RAW_ACCOUNT = "1234567890"


@pytest.fixture
def wiz(tmp_path: Path, monkeypatch) -> Wizard:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.delenv(intake.EXPECTED_DOCS_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("DB_HOST", "127.0.0.1:1")
    monkeypatch.setenv("MYSQL_HOST", "127.0.0.1:1")
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    return Wizard(store, sandbox_target(str(tmp_path / "ev" / "staging" / "s.sqlite")))


@pytest.fixture
def client(wiz: Wizard) -> TestClient:
    return TestClient(create_app(wiz))


def post(client: TestClient, data: bytes, doc: str = "bofa:checking", **kw) -> str:
    meta = json.dumps({"name": "f.csv", "data": base64.b64encode(data).decode()})
    body = {"document": doc, "file": meta, "account_label": f"Checking {RAW_ACCOUNT}"}
    res = client.post("/upload", json={**body, **kw}, headers=AUTH)
    assert res.status_code == 200, res.text
    upload_id = res.json()["upload_id"]
    res = client.post(
        "/decide", json={"accept": True, "upload_id": upload_id}, headers=AUTH
    )
    assert res.status_code == 200, res.text
    return upload_id


def get(client: TestClient, route: str, **params):
    res = client.get(route, params=params, headers=AUTH)
    assert res.status_code == 200, res.text
    return res.json()


def receipt_ids(wiz: Wizard) -> list[str]:
    return [r["receipt_id"] for r in wiz.store.list_receipts()]


def test_routes_are_token_gated(client: TestClient, monkeypatch) -> None:
    bad = {"Authorization": "Bearer wrong"}
    for route in ROUTES + ("/options/reports", "/options/report_views"):
        assert client.get(route).status_code == 403, route
        assert client.get(route, headers=bad).status_code == 403, route
        assert client.get(route, headers=AUTH).status_code == 200, route
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    for route in ROUTES:
        assert client.get(route, headers=AUTH).status_code == 503


def test_routes_are_read_only(client: TestClient) -> None:
    for route in ROUTES:
        assert client.post(route, headers=AUTH).status_code == 405


def test_widgets_are_served_real(client: TestClient) -> None:
    served = widgets_manifest()
    for wid in ("adv_rep_list", "adv_rep_manifest"):
        assert wid in served
        assert not served[wid]["name"].startswith("MOCK")
        assert served[wid]["source"] == "import-wizard"
    # Part (b) stays mock in the advisor demo; this backend does not serve it.
    assert "adv_rep_preview" not in served and "adv_rep_approvals" not in served


def test_live_manifest_lists_each_input_with_hash_and_date(
    client: TestClient, wiz: Wizard
) -> None:
    post(client, BASE, owner="Synth Owner")
    rows = get(client, "/advisor/reports/manifest", view="networth")
    by_kind = {r["input_kind"]: r for r in rows}
    doc = by_kind["document"]
    assert doc["status"] == "included"
    assert doc["input_id"] == receipt_ids(wiz)[0]
    assert doc["sha256"] == hashlib.sha256(BASE).hexdigest()
    assert doc["as_of"]
    assert "****7890" in doc["label"]
    # No configuration and an empty register: missing, never an invented 0.
    assert by_kind["owner_config"]["status"] == "missing"
    assert by_kind["account_register"]["status"] == "missing"
    assert RAW_ACCOUNT not in json.dumps(rows)
    assert "SYNTHETIC" not in json.dumps(rows)


def test_view_selects_its_own_document_types(client: TestClient) -> None:
    post(client, BASE)
    rows = get(client, "/advisor/reports/manifest", view="income")
    docs = [r for r in rows if r["input_kind"] == "document"]
    # Checking transactions do not feed income; that is a missing input.
    assert [d["status"] for d in docs] == ["missing"]


def test_superseded_receipt_is_not_an_input(client: TestClient, wiz: Wizard) -> None:
    post(client, BASE)
    post(client, CORRECTED)
    rows = get(client, "/advisor/reports/manifest", view="networth")
    docs = [r for r in rows if r["input_kind"] == "document"]
    assert len(docs) == 1
    assert docs[0]["sha256"] == hashlib.sha256(CORRECTED).hexdigest()


def test_as_of_excludes_later_documents(client: TestClient) -> None:
    post(client, BASE)
    rows = get(
        client, "/advisor/reports/manifest", view="networth", snapshot_date="2000-01-01"
    )
    docs = [r for r in rows if r["input_kind"] == "document"]
    assert [d["status"] for d in docs] == ["missing"]


def test_owner_filter_keeps_ownerless_and_drops_others(client: TestClient) -> None:
    post(client, BASE, owner="Other Owner")
    rows = get(client, "/advisor/reports/manifest", view="networth", owner="Synth")
    assert [r["status"] for r in rows if r["input_kind"] == "document"] == ["missing"]


def test_intake_view_hashes_the_expected_document_register(
    client: TestClient, wiz: Wizard
) -> None:
    (Path(wiz.store.root) / intake.EXPECTED_DOCS_NAME).write_bytes(
        TEMPLATE.read_bytes()
    )
    rows = get(client, "/advisor/reports/manifest", view="intake")
    reg = next(r for r in rows if r["input_kind"] == "expected_documents")
    assert reg["status"] == "included"
    assert reg["sha256"] == hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()


def test_bad_expected_register_is_unavailable(client: TestClient, wiz: Wizard) -> None:
    (Path(wiz.store.root) / intake.EXPECTED_DOCS_NAME).write_bytes(b"\xff\xfe junk")
    rows = get(client, "/advisor/reports/manifest", view="intake")
    reg = next(r for r in rows if r["input_kind"] == "expected_documents")
    assert reg["status"] == "unavailable"


def test_unknown_view_is_422(client: TestClient) -> None:
    res = client.get("/advisor/reports/manifest", params={"view": "x"}, headers=AUTH)
    assert res.status_code == 422


def test_unreadable_target_is_unavailable_not_missing(wiz: Wizard) -> None:
    def broken() -> sqlite3.Connection:
        raise sqlite3.OperationalError("down")

    dead = SqlTarget("sandbox", broken, "sqlite")
    rows = reports.live_manifest(wiz.store, dead, "networth", as_of="2026-12-01")
    by_kind = {r["input_kind"]: r["status"] for r in rows}
    assert by_kind["owner_config"] == "unavailable"
    assert by_kind["account_register"] == "unavailable"
    listed = reports.report_rows(dead)
    assert [r["state"] for r in listed] == ["unavailable"]


LEGACY_ROW = ("Legacy Checking 1111", "bank", "checking", "none", "", False, True, 30)
HH1_ITEM = {"payload": {"label": "HH1 Brokerage 2222", "type": "brokerage"}}


def _households(monkeypatch, known: list[str]) -> None:
    """Configure ``known`` households; hh1 holds one account, the table one more."""
    from portfolio_utils.import_wizard import advisor_accounts, config_store

    monkeypatch.setattr(config_store, "households", lambda target: list(known))
    monkeypatch.setattr(
        config_store,
        "items_in_force",
        lambda target, hh, as_of, kind="": [HH1_ITEM] if hh == "hh1" else [],
    )
    monkeypatch.setattr(config_store, "version_in_force", lambda *a: None)
    monkeypatch.setattr(advisor_accounts, "_query", lambda *a, **k: [LEGACY_ROW])


def test_register_unknown_when_household_not_chosen(wiz: Wizard, monkeypatch) -> None:
    _households(monkeypatch, ["hh1", "hh2"])
    rows = reports.live_manifest(wiz.store, wiz.target, "networth", as_of="2026-12-01")
    by_kind = {r["input_kind"]: r for r in rows}
    assert by_kind["owner_config"]["status"] == "unknown"
    reg = by_kind["account_register"]
    assert reg["status"] == "unknown", reg
    assert reg["label"] == "Account register (household not chosen)"
    assert reg["sha256"] == "" and reg["input_id"] == ""


def test_register_missing_for_unknown_named_household(wiz: Wizard, monkeypatch) -> None:
    _households(monkeypatch, ["hh1"])
    rows = reports.live_manifest(
        wiz.store, wiz.target, "networth", household="typo", as_of="2026-12-01"
    )
    by_kind = {r["input_kind"]: r for r in rows}
    assert by_kind["owner_config"]["status"] == "missing"
    reg = by_kind["account_register"]
    assert reg["status"] == "missing", reg
    assert reg["sha256"] == "" and reg["input_id"] == ""


def test_register_uses_legacy_table_only_without_households(
    wiz: Wizard, monkeypatch
) -> None:
    _households(monkeypatch, [])
    rows = reports.live_manifest(wiz.store, wiz.target, "networth", as_of="2026-12-01")
    by_kind = {r["input_kind"]: r for r in rows}
    assert by_kind["owner_config"]["status"] == "missing"
    assert by_kind["account_register"]["status"] == "included"
    assert by_kind["account_register"]["label"] == "Account register (1 accounts)"


def test_register_follows_the_single_household(wiz: Wizard, monkeypatch) -> None:
    _households(monkeypatch, ["hh1"])
    rows = reports.live_manifest(wiz.store, wiz.target, "networth", as_of="2026-12-01")
    by_kind = {r["input_kind"]: r for r in rows}
    reg = by_kind["account_register"]
    assert reg["status"] == "included"
    assert "Legacy" not in json.dumps(rows) and "1111" not in json.dumps(rows)


def test_recorded_run_lists_exactly_its_inputs(client: TestClient, wiz: Wizard) -> None:
    post(client, BASE, owner="Synth Owner")
    live = get(client, "/advisor/reports/manifest", view="networth")
    report_id = reports.record_run(
        wiz.store,
        wiz.target,
        view="networth",
        report_type="monthly_review",
        as_of="2026-12-31",
    )
    # Recording the same manifest again is idempotent (one logical run).
    again = reports.record_run(
        wiz.store,
        wiz.target,
        view="networth",
        report_type="monthly_review",
        as_of="2026-12-31",
    )
    assert again == report_id
    listed = get(client, "/advisor/reports/list")
    assert [r["report_id"] for r in listed] == [report_id]
    row = listed[0]
    assert row["state"] == "generated"
    assert row["report_type"] == "monthly_review"
    assert row["inputs"] == len(live)
    assert row["unresolved"] == sum(r["status"] != "included" for r in live)
    frozen = get(client, "/advisor/reports/manifest", report_id=report_id)
    key = ("input_kind", "input_id", "sha256", "status")
    assert [tuple(r[k] for k in key) for r in frozen] == [
        tuple(r[k] for k in key) for r in live
    ]
    # Later documents do not change a recorded run's manifest.
    post(client, CORRECTED)
    assert get(client, "/advisor/reports/manifest", report_id=report_id) == frozen
    opts = get(client, "/options/reports")
    assert report_id in {o["value"] for o in opts}


def test_unknown_report_is_404(client: TestClient) -> None:
    res = client.get(
        "/advisor/reports/manifest", params={"report_id": "RPT-nope"}, headers=AUTH
    )
    assert res.status_code == 404


def test_record_rejects_unknown_type_and_view(wiz: Wizard) -> None:
    with pytest.raises(ValueError):
        reports.record_run(wiz.store, wiz.target, view="networth", report_type="x")
    with pytest.raises(ValueError):
        reports.record_run(wiz.store, wiz.target, view="x", report_type="cpa_package")


def test_logs_carry_counts_only(client: TestClient, wiz: Wizard, caplog) -> None:
    post(client, BASE, owner="Synth Owner")
    with caplog.at_level("INFO", logger="portfolio_utils.import_wizard"):
        reports.record_run(
            wiz.store, wiz.target, view="networth", report_type="monthly_review"
        )
    text = caplog.text
    assert "Synth" not in text and RAW_ACCOUNT not in text and "7890" not in text
