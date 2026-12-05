"""Token-gated JSON routes for the openbb-import CLI (#1519)."""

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
TOKEN = "synthetic-cli-token"  # noqa: S105  # nosec B105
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


def _upload(client: TestClient, name: str, document: str, **extra) -> str:
    data = (FIX / name).read_bytes()
    file_value = {"name": name, "data": base64.b64encode(data).decode()}
    res = client.post(
        "/upload",
        json={"document": document, "file": file_value, **extra},
        headers=AUTH,
    )
    assert res.status_code == 200, res.text
    return res.json()["upload_id"]


def test_routes_are_token_gated(client: TestClient) -> None:
    for path in ("/api/templates", "/api/templates/holding_map_csv"):
        assert client.get(path).status_code == 403
    assert client.get("/api/uploads/x/summary").status_code == 403


def test_summary_has_counts_hash_and_masked_labels_only(client: TestClient) -> None:
    raw = (FIX / "fidelity_positions_synthetic.csv").read_text(encoding="utf-8")
    upload_id = _upload(
        client,
        "fidelity_positions_synthetic.csv",
        "fidelity:positions",
        account_label="Brokerage 1234-5678-9012",
    )
    res = client.get(f"/api/uploads/{upload_id}/summary", headers=AUTH)
    assert res.status_code == 200
    body = res.json()
    assert body["upload_id"] == upload_id
    assert body["state"] == "blocked"
    assert body["ready_to_accept"] is True
    assert len(body["sha256"]) == 64
    assert body["rows"] > 0
    assert sum(body["flag_counts"].values()) >= 0
    assert body["account"] == "Account (****9012)"
    text = json.dumps(body)
    # No row content: no symbol or source cell from the file appears.
    cells = {
        c.strip()
        for line in raw.splitlines()[1:]
        for c in line.split(",")
        if len(c.strip()) >= 3
    }
    leaked = [c for c in cells if c in text and c not in {"Account"}]
    assert not leaked, leaked[:3]
    assert "source" not in body and "records" not in body


def test_summary_unknown_and_invalid_ids(client: TestClient) -> None:
    assert client.get("/api/uploads/nope/summary", headers=AUTH).status_code == 404
    assert (
        client.get(
            "/api/uploads/20260101T000000Z-deadbeef/summary", headers=AUTH
        ).status_code
        == 404
    )


def test_summary_quarantined_is_not_ready(client: TestClient) -> None:
    upload_id = _upload(client, "malformed_synthetic.csv", "fidelity:positions")
    body = client.get(f"/api/uploads/{upload_id}/summary", headers=AUTH).json()
    assert body["state"] in {"failed", "blocked"}
    if body["state"] == "failed":
        assert body["ready_to_accept"] is False
        assert body["reason"]


def test_templates_list_and_blank_copies(client: TestClient) -> None:
    listing = client.get("/api/templates", headers=AUTH).json()
    kinds = {t["kind"] for t in listing}
    assert {"config_yaml", "holding_map_csv", "account_register_csv"} <= kinds
    assert all(t["source"] == f'template:{t["kind"]}' for t in listing)
    res = client.get("/api/templates/holding_map_csv", headers=AUTH)
    assert res.status_code == 200
    lines = res.text.strip().splitlines()
    assert lines == ["symbol,account,goal,sleeve,tag,asset_class"]
    assert res.headers["content-disposition"].endswith('holding_map.csv"')
    yml = client.get("/api/templates/config_yaml", headers=AUTH)
    assert yml.status_code == 200 and "schema_version: 1" in yml.text
    assert client.get("/api/templates/nope", headers=AUTH).status_code == 404


def test_upload_summary_collapses_numbers_and_masks_reasons() -> None:
    from portfolio_utils.import_wizard.cli_api import upload_summary  # noqa: PLC0415

    state = {
        "upload_id": "u",
        "state": "failed",
        "account_label": "4111-1111-1111-1111",
        "reason": "account 1234 5678 9012 not in register",
        "messages": ["12 items removed"],
        "counts": {"staged": 2, "flag": True, "label": "x"},
        "records": [
            {"flags": [["duplicate", "same position as source line 12345678"]]},
            {"flags": [["duplicate", "same position as source line 7"]]},
            {"flags": [["note", "holding term unknown"]], "source": ["SECRET"]},
        ],
    }
    body = upload_summary(state)
    assert body["account"] == "Account (****1111)"
    assert body["reasons"] == {
        "same position as source line N": 2,
        "holding term unknown": 1,
    }
    assert body["flag_counts"] == {"duplicate": 2, "note": 1}
    assert body["clean_rows"] == 1 and body["rows"] == 3
    assert body["counts"] == {"staged": 2}
    assert not any(ch.isdigit() for ch in body["reason"] + "".join(body["messages"]))
    assert body["ready_to_accept"] is False
    assert "SECRET" not in str(body)
