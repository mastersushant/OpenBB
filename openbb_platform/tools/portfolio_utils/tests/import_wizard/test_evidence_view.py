"""Field review and evidence viewer tests (#1499). Synthetic fixtures only."""

# ruff: noqa: D103

from __future__ import annotations

import base64
import json
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.evidence_view import (
    _shown,
    doc_of,
    mask_text,
    review_rows,
)
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore

FIX = Path(__file__).parent / "fixtures"
TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PDF = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%SYNTHETIC-ORIGINAL\n%%EOF\n"


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    wiz = Wizard(store, sandbox_target(str(tmp_path / "ev" / "staging" / "s.sqlite")))
    return TestClient(create_app(wiz)), store


def _upload(client, data: bytes, name: str, document: str, **extra) -> str:
    meta = json.dumps(
        {"name": name, "size": len(data), "data": base64.b64encode(data).decode()}
    )
    res = client.post(
        "/upload",
        json={"document": document, "file": meta, "submit": True, **extra},
        headers=AUTH,
    )
    assert res.status_code == 200, res.text
    return res.json()["upload_id"]


def _csv(client) -> str:
    return _upload(
        client,
        (FIX / "bofa_checking_synthetic.csv").read_bytes(),
        "c.csv",
        "bofa:checking",
        account_label="Checking 1234",
        owner="Synth Owner",
    )


def _accept(client, upload_id: str) -> None:
    res = client.post(
        "/decide",
        json={"accept": True, "widget_params": {"upload_id": upload_id}},
        headers=AUTH,
    )
    assert res.status_code == 200, res.text


def test_token_gate_on_both_routes(env, monkeypatch) -> None:
    client, _ = env
    for path in ("/w/field_review", "/w/evidence"):
        assert client.get(path).status_code == 403
        assert (
            client.get(path, headers={"Authorization": "Bearer x"}).status_code == 403
        )
        assert client.get(path, headers=AUTH).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get("/w/evidence", headers=AUTH).status_code == 503
    assert client.get("/w/field_review", headers=AUTH).status_code == 503


def test_manifest_privacy_and_click_group(env) -> None:
    client, _ = env
    manifest = client.get("/widgets.json").json()
    assert manifest["adv_doc_evidence"]["disableRetrievalForCopilot"] is True
    assert not manifest["adv_doc_review"].get("disableRetrievalForCopilot")
    cols = {
        c["field"]: c
        for c in manifest["adv_doc_review"]["data"]["table"]["columnsDefs"]
    }
    assert cols["field"]["renderFnParams"]["groupBy"] == {
        "paramName": "pdf_anchor",
        "valueField": "pdf_anchor",
    }
    assert "MOCK" not in manifest["adv_doc_review"]["name"]
    assert "MOCK" not in manifest["adv_doc_evidence"]["name"]


def test_csv_review_rows_and_source_row_view(env) -> None:
    client, _ = env
    uid = _csv(client)
    _accept(client, uid)
    rows = client.get("/w/field_review", params={"upload_id": uid}, headers=AUTH).json()
    assert rows and all(r["state"].startswith("Accepted") for r in rows)
    assert all(r["confidence"] == 100.0 for r in rows)
    # AI-readable table: field, value, state and anchor only; no source row.
    assert all("source" not in r for r in rows)
    row = next(r for r in rows if r["field"] == "amount")
    pdf = client.get(
        "/w/evidence", params={"pdf_anchor": row["pdf_anchor"]}, headers=AUTH
    )
    assert pdf.status_code == 200
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["cache-control"] == "private, no-store"
    assert b"SYNTHETIC PAYROLL" in pdf.content
    # The anchor's box frames the line really drawn on that page.
    head, _, frag = row["pdf_anchor"].partition("#")
    assert doc_of(head) == head and "page=1" in frag and "box=" in frag


def test_default_upload_and_pending_state(env) -> None:
    client, _ = env
    assert client.get("/w/field_review", headers=AUTH).json() == []
    uid = _csv(client)
    rows = client.get("/w/field_review", headers=AUTH).json()
    assert rows[0]["doc"] == uid
    assert rows[0]["state"].startswith("Staged")


def test_pdf_original_is_streamed_by_hash_after_accept(env) -> None:
    client, store = env
    uid = _upload(client, PDF, "s.pdf", "fidelity:statement_pdf")
    rows = client.get("/w/field_review", params={"upload_id": uid}, headers=AUTH).json()
    assert len(rows) == 1 and rows[0]["confidence"] is None
    sha = doc_of(rows[0]["pdf_anchor"])
    assert sha
    # Not accepted yet: no original is served.
    pending = client.get("/w/evidence", params={"doc": sha}, headers=AUTH)
    assert b"SYNTHETIC-ORIGINAL" not in pending.content
    _accept(client, uid)
    got = client.get("/w/evidence", params={"doc": sha}, headers=AUTH)
    assert got.status_code == 200 and got.content == PDF
    rows = client.get("/w/field_review", params={"upload_id": uid}, headers=AUTH).json()
    assert rows[0]["state"] == "Original only"


@pytest.mark.parametrize(
    "bad",
    [
        "../../etc/passwd",
        "..\\..\\secret",
        "C:/Windows/win.ini",
        "/etc/passwd",
        "A" * 64 + "/../x",
        "g" * 64,
        "ab" * 31,
    ],
)
def test_no_user_supplied_paths(env, bad: str) -> None:
    client, _ = env
    for key in ("doc", "pdf_anchor"):
        res = client.get("/w/evidence", params={key: bad}, headers=AUTH)
        assert res.status_code == 200
        assert b"Select a field" in res.content
    # Not a path: unknown well-formed hash is a plain 404.
    assert (
        client.get("/w/evidence", params={"doc": "0" * 64}, headers=AUTH).status_code
        == 404
    )


def test_stale_mock_anchor_shows_notice(env) -> None:
    client, _ = env
    res = client.get(
        "/w/evidence", params={"pdf_anchor": "DOC-0104#page=1"}, headers=AUTH
    )
    assert res.status_code == 200 and b"Select a field" in res.content


@pytest.mark.parametrize(
    "label",
    ["4111-1111-1111-1111", "1234 5678", "1.234.567", "Z12345678", "123456789"],
)
def test_masking_counts_all_digits(label: str) -> None:
    out = mask_text(label)
    assert out.startswith("****") and len(out) == 8


@pytest.mark.parametrize("ok", ["Checking 1234", "-5", "Payee 12", ""])
def test_masking_keeps_short_labels(ok: str) -> None:
    assert mask_text(ok) == ok


# Formerly exempted as "dates" or "numbers"; text gets NO exemption now.
LEAKY = [
    "4111111111111111.00",
    "12345678",
    "2026-01-15 4111111111111111",
    "4,111,111,111,111,111",
]


@pytest.mark.parametrize("text", LEAKY)
def test_mask_text_has_no_date_or_number_exemption(text: str) -> None:
    out = mask_text(text)
    assert out.startswith("****") and len(out) == 8
    assert out[4:] == "".join(c for c in text if c.isdigit())[-4:]


def _first_record_state(store, uid):
    state = store.load_state(uid)
    rec = state["records"][0]
    return state, rec


@pytest.mark.parametrize("text", LEAKY)
def test_leaky_text_masked_in_review_rows_and_source_cells(env, text: str) -> None:
    client, store = env
    uid = _csv(client)
    state, rec = _first_record_state(store, uid)
    rec["values"]["description"] = text
    rec["values"]["payee"] = text
    rec["values"]["posted_date"] = text
    rec["values"]["amount"] = text
    rec["source"] = [text, text]
    store.save_state(state)
    rows = review_rows(store, uid)
    first = [r for r in rows if r["line"] == rec["line"]]
    for field in ("description", "payee", "posted_date", "amount"):
        shown = next(r["accepted"] for r in first if r["field"] == field)
        assert shown.startswith("****") and len(shown) == 8, (field, shown)
    assert "411111" not in json.dumps(rows) and "12345678" not in json.dumps(rows)
    pdf = client.get(
        "/w/evidence", params={"pdf_anchor": first[0]["pdf_anchor"]}, headers=AUTH
    )
    assert pdf.status_code == 200
    assert b"411111" not in pdf.content and b"12345678" not in pdf.content
    assert b"4,111" not in pdf.content


@pytest.mark.parametrize(
    "value, kept",
    [
        (12345678, True),
        (-12345678.5, True),
        (Decimal("99999999.99"), True),
        ("12345.67", True),  # str(Decimal) amount, as the BofA importer stores
        ("12345678", False),  # integer text: could be an account number
        ("4111111111111111.00", False),
        (123456789, False),
        (4111111111111111.0, False),
        (Decimal("4111111111111111.00"), False),
        (True, True),  # bool is not a number; "True" has no digits
    ],
)
def test_numeric_field_exemption_is_eight_integer_digits(value, kept) -> None:
    shown = _shown("amount", value)
    if kept:
        assert not shown.startswith("****"), shown
    else:
        assert shown.startswith("****") and len(shown) == 8, shown


@pytest.mark.parametrize(
    "value, kept",
    [
        ("2026-01-15", True),
        ("2026-01-15T09:30", True),
        ("2026-01-15 09:30:15", True),
        ("2026-01-15 4111111111111111", False),
        ("2026-01-15T4111:11:11", False),
        ("1/5/2026 4111111111", False),
    ],
)
def test_date_field_exemption_is_strict_iso(value, kept) -> None:
    shown = _shown("posted_date", value)
    assert (shown == value) is kept, shown
    # Dates get no exemption outside date fields.
    assert _shown("description", "2026-01-15").startswith("****")


def test_explicit_upload_id_limited_to_viewable_states(env) -> None:
    client, store = env
    uid = _csv(client)
    assert review_rows(store, uid)
    state = store.load_state(uid)
    state["state"] = "rejected"
    store.save_state(state)
    assert review_rows(store, uid) == []


def test_unmasked_account_in_state_is_masked_in_outputs(env) -> None:
    client, store = env
    uid = _csv(client)
    state = store.load_state(uid)
    state["records"][0]["values"]["account_name"] = "Acct 4111-1111-1111-1111"
    state["records"][0]["source"][1] = "4111 1111 1111 1111"
    store.save_state(state)
    rows = review_rows(store, uid)
    assert "4111-1111" not in json.dumps(rows)
    pdf = client.get(
        "/w/evidence", params={"pdf_anchor": rows[0]["pdf_anchor"]}, headers=AUTH
    )
    assert b"4111" not in pdf.content.replace(b"****1111", b"")
