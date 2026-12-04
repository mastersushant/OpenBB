"""HTTP tests for the import wizard service (#1488): token gate, widgets, flow."""

# ruff: noqa: D103

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore

FIX = Path(__file__).parent / "fixtures"
TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    wizard = Wizard(
        store, sandbox_target(str(tmp_path / "ev" / "staging" / "s.sqlite"))
    )
    return TestClient(create_app(wizard))


def upload_body(name: str, document: str, **extra) -> dict:
    data = (FIX / name).read_bytes()
    file_value = json.dumps(
        {"name": name, "size": len(data), "data": base64.b64encode(data).decode()}
    )
    return {"document": document, "file": file_value, "submit": True, **extra}


def test_open_paths_and_token_gate(client: TestClient, monkeypatch) -> None:
    assert client.get("/health").json()["status"] == "ok"
    assert "import_wizard" in client.get("/widgets.json").json()
    # The wizard lives in the advisor app's Documents & Review tab (#1487).
    assert client.get("/apps.json").json() == []
    assert client.get("/w/history").status_code == 403
    bad = {"Authorization": "Bearer wrong"}
    assert client.post("/upload", json={}, headers=bad).status_code == 403
    assert client.get("/w/history", headers=AUTH).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get("/w/history", headers=AUTH).status_code == 503


def test_token_file_wins(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    secret = tmp_path / "token"
    secret.write_text("file-token", encoding="utf-8")
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN_FILE", str(secret))
    assert client.get("/w/history", headers=AUTH).status_code == 403
    ok = {"Authorization": "Bearer file-token"}
    assert client.get("/w/history", headers=ok).status_code == 200


def test_manifest_privacy() -> None:
    from portfolio_utils.import_wizard.widgets import widgets_manifest  # noqa: PLC0415

    manifest = widgets_manifest()
    assert manifest["import_preview"]["disableRetrievalForCopilot"] is True
    assert not manifest["import_wizard"].get("disableRetrievalForCopilot")
    form = next(p for p in manifest["import_wizard"]["params"] if p["type"] == "form")
    assert any("importFile" in p.get("roles", []) for p in form["inputParams"])


def test_end_to_end_upload_preview_accept(client: TestClient) -> None:
    res = client.post(
        "/upload",
        json=upload_body(
            "bofa_checking_synthetic.csv",
            "bofa:checking",
            account_label="Checking 1234",
            owner="Synth Owner",
        ),
        headers=AUTH,
    )
    assert res.status_code == 200, res.text
    upload_id = res.json()["upload_id"]
    html = client.get("/w/wizard", params={"upload_id": upload_id}, headers=AUTH).text
    assert "Waiting for your review" in html and "SYNTHETIC" not in html
    preview = client.get(
        "/w/preview", params={"upload_id": upload_id}, headers=AUTH
    ).json()
    assert len(preview) == 5 and "SYNTHETIC PAYROLL" in preview[0]["source"]
    opts = client.get("/options/uploads", headers=AUTH).json()
    assert any(o["value"] == upload_id for o in opts)
    res = client.post(
        "/decide",
        json={"accept": True, "widget_params": {"upload_id": upload_id}},
        headers=AUTH,
    )
    assert res.status_code == 200 and "5 rows published" in res.json()["message"]
    history = client.get("/w/history", headers=AUTH).json()
    assert history[0]["published"] == 5 and history[0]["target"] == "sandbox"
    # Same file again: duplicate shown, accept publishes nothing.
    res = client.post(
        "/upload",
        json=upload_body(
            "bofa_checking_synthetic.csv",
            "bofa:checking",
            account_label="Checking 1234",
        ),
        headers=AUTH,
    )
    dup_id = res.json()["upload_id"]
    dups = client.get("/w/duplicates", headers=AUTH).json()
    assert {d["kind"] for d in dups if d["upload_id"] == dup_id} == {
        "exact file",
        "records",
    }
    res = client.post(
        "/decide", json={"accept": True, "upload_id": dup_id}, headers=AUTH
    )
    assert res.status_code == 200 and "accepted" in res.json()["message"]
    assert len(client.get("/w/history", headers=AUTH).json()) == 1


def test_bad_file_goes_to_quarantine_widget(client: TestClient) -> None:
    res = client.post(
        "/upload",
        json=upload_body(
            "injection_synthetic.csv", "bofa:credit_card", account_label="Card 1"
        ),
        headers=AUTH,
    )
    assert res.status_code == 200
    rows = client.get("/w/quarantine", headers=AUTH).json()
    assert len(rows) == 1 and "formula-like" in rows[0]["reason"]
    assert "HYPERLINK" not in json.dumps(rows)


def test_form_errors_have_message(client: TestClient) -> None:
    res = client.post("/upload", json={"document": "bofa:checking"}, headers=AUTH)
    assert res.status_code == 422 and res.json()["message"] == "choose a file to upload"
    res = client.post("/decide", json={"accept": True}, headers=AUTH)
    assert res.status_code == 409 and "nothing is waiting" in res.json()["message"]
