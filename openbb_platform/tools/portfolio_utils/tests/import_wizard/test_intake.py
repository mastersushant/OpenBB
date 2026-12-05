"""Document intake register (#1498): queue, KPIs, lineage, missing checklist."""

# ruff: noqa: D103

from __future__ import annotations

import base64
import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import intake
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.intake_widgets import INTAKE_WIDGETS
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore

FIX = Path(__file__).parent / "fixtures"
TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROOT = Path(__file__).resolve().parents[5]
TEMPLATE = ROOT / "deploy/docker/advisor-templates/expected_documents.csv"
ROUTES = ("kpis", "queue", "lineage", "missing")
BASE = (FIX / "bofa_checking_synthetic.csv").read_bytes()
CORRECTED = BASE.replace(b"SYNTHETIC UTILITY", b"SYNTHETIC UTILITY CORRECTED")


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    monkeypatch.delenv(intake.EXPECTED_DOCS_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("DB_HOST", "127.0.0.1:1")
    monkeypatch.setenv("MYSQL_HOST", "127.0.0.1:1")
    store = EvidenceStore(tmp_path / "ev")
    store.ensure()
    wiz = Wizard(store, sandbox_target(str(tmp_path / "ev" / "staging" / "s.sqlite")))
    return TestClient(create_app(wiz))


def post(client: TestClient, data: bytes, doc: str = "bofa:checking", **kw) -> str:
    meta = json.dumps({"name": "f.csv", "data": base64.b64encode(data).decode()})
    body = {"document": doc, "file": meta, "account_label": "Checking 1234567890"}
    res = client.post("/upload", json={**body, **kw}, headers=AUTH)
    assert res.status_code == 200, res.text
    return res.json()["upload_id"]


def accept(client: TestClient, upload_id: str) -> None:
    res = client.post(
        "/decide", json={"accept": True, "upload_id": upload_id}, headers=AUTH
    )
    assert res.status_code == 200, res.text


def get(client: TestClient, route: str, **params):
    res = client.get(f"/w/{route}", params=params, headers=AUTH)
    assert res.status_code == 200, res.text
    return res.json()


@pytest.fixture
def scenario(client: TestClient) -> dict[str, str]:
    """1 accepted, 1 duplicate, 1 correction, 1 quarantined."""
    ids = {"accepted": post(client, BASE, owner="Synth Owner")}
    accept(client, ids["accepted"])
    ids["duplicate"] = post(client, BASE, owner="Synth Owner")
    ids["correction"] = post(client, CORRECTED, owner="Synth Owner")
    accept(client, ids["correction"])
    ids["quarantined"] = post(
        client, (FIX / "injection_synthetic.csv").read_bytes(), "bofa:credit_card"
    )
    return ids


def test_new_widgets_are_in_the_manifest_and_gated(client: TestClient) -> None:
    served = client.get("/widgets.json").json()
    assert set(INTAKE_WIDGETS) <= set(served)
    for wid in INTAKE_WIDGETS:
        assert not served[wid]["name"].startswith("MOCK")
    bad = {"Authorization": "Bearer wrong"}
    for route in ROUTES:
        assert client.get(f"/w/{route}").status_code == 403
        assert client.get(f"/w/{route}", headers=bad).status_code == 403
        assert client.get(f"/w/{route}", headers=AUTH).status_code == 200
    assert client.get("/options/owners").status_code == 403
    assert client.get("/options/owners", headers=AUTH).status_code == 200


def test_blocked_without_a_server_token(client: TestClient, monkeypatch) -> None:
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    for route in ROUTES:
        assert client.get(f"/w/{route}", headers=AUTH).status_code == 503


def test_each_widget_shows_exactly_the_synthetic_uploads(
    client: TestClient, scenario: dict[str, str]
) -> None:
    rows = {r["upload_id"]: r for r in get(client, "queue")}
    assert {k: rows[v]["status"] for k, v in scenario.items()} == {
        "accepted": "accepted",
        "duplicate": "duplicate",
        "correction": "correction",
        "quarantined": "quarantined",
    }
    assert len(rows) == 4
    # Account labels are masked to the last 4 digits; no file content shown.
    assert rows[scenario["accepted"]]["account"] == "Account (****7890)"
    assert "1234567890" not in json.dumps(rows)
    assert "SYNTHETIC" not in json.dumps(rows)
    assert rows[scenario["duplicate"]]["note"].startswith("same file as")
    kpis = {c["label"]: c["value"] for c in get(client, "kpis")}
    assert kpis["Inbox"] == 0 and kpis["Needs review"] == 0
    assert kpis["Possible duplicates"] == 1 and kpis["Quarantined"] == 1
    assert kpis["Corrections"] == 1
    assert kpis[f"Accepted ({date.today().year})"] == 2


def test_lineage_shows_v1_to_v2(client: TestClient, scenario: dict[str, str]) -> None:
    rows = get(client, "lineage")
    assert len(rows) == 1
    row = rows[0]
    assert row["version"] == "v1 → v2" and row["period"] == "2026-11"
    assert row["superseded_receipt"] != row["superseding_receipt"]
    assert (row["old_facts"], row["new_facts"]) == (5, 5)
    assert row["accepted_by"] == "workspace-import-connection"
    assert "Account (****7890)" in row["document"]


def test_no_lineage_without_a_correction(client: TestClient) -> None:
    accept(client, post(client, BASE))
    assert get(client, "lineage") == []


def test_owner_filter_never_hides_unowned_documents(
    client: TestClient, scenario: dict[str, str]
) -> None:
    # Only the unowned quarantined upload remains for another owner.
    assert len(get(client, "queue", owner="Someone Else")) == 1
    assert len(get(client, "queue", owner="Synth Owner")) == 4
    assert get(client, "lineage", owner="Someone Else") == []


def test_missing_unavailable_without_register(client: TestClient) -> None:
    rows = get(client, "missing")
    assert [r["status"] for r in rows] == ["unavailable"]
    assert rows[0]["days_overdue"] is None


def write_register(tmp: Path, body: str) -> Path:
    path = tmp / "ev" / intake.EXPECTED_DOCS_NAME
    path.write_text(
        "institution,doc_type,account_last4,cadence,owner,start,blocks,priority\n"
        + body,
        encoding="utf-8",
    )
    return path


def test_missing_checklist_lists_the_absent_statement(
    client: TestClient, tmp_path: Path
) -> None:
    accept(client, post(client, BASE))  # Nov 2026 BofA checking 7890
    write_register(
        tmp_path,
        "bofa,checking,7890,monthly,,2026-01-01,Cash-flow categorisation,high\n"
        "bofa,statement_pdf,7890,monthly,,2026-01-01,Cash-flow reconciliation,high\n",
    )
    rows = get(client, "missing", snapshot_date="2026-12-05")
    got = {(r["document"], r["period"]) for r in rows}
    assert ("Bank of America · Statement", "2026-11") in got  # the absent statement
    assert ("Bank of America · Checking", "2026-11") not in got  # received
    assert ("Bank of America · Checking", "2026-10") in got
    assert all(r["status"] == "missing" and r["days_overdue"] > 0 for r in rows)
    stmt = [
        r for r in rows if r["period"] == "2026-11" and "Statement" in r["document"]
    ]
    assert stmt[0]["blocks"] == "Cash-flow reconciliation"
    assert stmt[0]["account"] == "****7890"
    # The current month is not due yet.
    assert all(r["period"] != "2026-12" for r in rows)


def test_register_errors_are_unavailable_not_empty(
    client: TestClient, tmp_path: Path
) -> None:
    write_register(tmp_path, "bofa,checking,12,monthly,,,x,high\n")
    rows = get(client, "missing")
    assert rows[0]["status"] == "unavailable" and "last4" in rows[0]["document"]
    res = client.get("/w/missing", params={"snapshot_date": "nope"}, headers=AUTH)
    assert res.status_code in (200, 422)


def test_quarterly_and_annual_periods() -> None:
    q = intake._periods("quarterly", date(2026, 12, 5), None)
    assert [p[0] for p in q] == ["2026-Q3", "2026-Q2"]
    a = intake._periods("annual", date(2026, 12, 5), None)
    assert [p[0] for p in a] == ["2025"]
    m = intake._periods("monthly", date(2026, 12, 5), date(2026, 10, 1))
    assert [p[0] for p in m] == ["2026-11", "2026-10"]


def test_shipped_template_is_valid() -> None:
    items = intake.load_register(TEMPLATE)
    assert items and {i["cadence"] for i in items} <= set(intake.CADENCES)


def test_other_account_does_not_satisfy_the_register(
    client: TestClient, tmp_path: Path
) -> None:
    accept(client, post(client, BASE))  # account ...7890
    write_register(tmp_path, "bofa,checking,1111,monthly,,2026-01-01,x,low\n")
    rows = get(client, "missing", snapshot_date="2026-12-05")
    assert ("Bank of America · Checking", "2026-11") in {
        (r["document"], r["period"]) for r in rows
    }


def test_waiting_upload_counts_as_needs_review(client: TestClient) -> None:
    uid = post(client, BASE)
    rows = get(client, "queue")
    assert [(r["upload_id"], r["status"]) for r in rows] == [(uid, "needs review")]
    kpis = {c["label"]: c["value"] for c in get(client, "kpis")}
    assert kpis["Needs review"] == 1 and kpis["Possible duplicates"] == 0


def test_same_file_twice_is_one_version() -> None:
    doc = {
        "institution": "bofa",
        "doc_type": "checking",
        "last4": "7890",
        "period_start": "2026-11-01",
        "period_end": "2026-11-30",
        "sha256": "a" * 64,
    }
    assert intake.chains([doc, dict(doc)]) == {}
    assert len(intake.chains([doc, dict(doc, sha256="b" * 64)])) == 1


# -- review fixes: masking, register hardening, lineage keys -----------------
@pytest.mark.parametrize(
    "label",
    [
        "1234-5678-9012",
        "12-34-56-78",
        "123.456.789",
        "1234 5678",
        "4111-1111-1111-1111",
        "Acct 12 34 5",
    ],
)
def test_mask_counts_every_digit_across_separators(label: str) -> None:
    masked = intake.mask_label(label)
    digits = "".join(c for c in label if c.isdigit())
    assert sum(c.isdigit() for c in masked) <= 4
    assert masked.endswith(f"****{digits[-4:]})")


def test_short_labels_are_unchanged() -> None:
    assert intake.mask_label("Checking 7890") == "Checking 7890"
    assert intake.mask_label("12-34") == "12-34"


def test_separator_split_label_never_leaves_the_queue_or_lineage(
    client: TestClient,
) -> None:
    label = "Checking 12-34-56-78-90"
    accept(client, post(client, BASE, account_label=label))
    accept(client, post(client, CORRECTED, account_label=label))
    queue, lineage = get(client, "queue"), get(client, "lineage")
    for row in queue + lineage:
        for key in ("account", "document"):
            text = str(row.get(key, ""))
            assert "12-34" not in text and "34-56" not in text
            assert sum(c.isdigit() for c in text) <= 4, (key, text)
    assert queue[0]["account"] == "Account (****7890)"
    assert "Account (****7890)" in lineage[0]["document"]


def doc(**kw):
    base = {
        "institution": "bofa",
        "doc_type": "checking",
        "last4": "7890",
        "period_start": "2026-11-01",
        "period_end": "2026-11-30",
        "sha256": "a" * 64,
    }
    return {**base, **kw}


def test_no_lineage_without_an_account_last4() -> None:
    assert intake.chains([doc(last4=""), doc(last4="", sha256="b" * 64)]) == {}


def test_lineage_needs_the_full_period_not_just_the_month() -> None:
    mid = doc(period_start="2026-11-15", sha256="b" * 64)
    assert intake.chains([doc(), mid]) == {}
    assert len(intake.chains([doc(), doc(sha256="b" * 64)])) == 1


def _reg(tmp_path: Path, body: str | bytes) -> Path:
    path = tmp_path / "reg.csv"
    head = "institution,doc_type,account_last4,cadence,owner,start,blocks,priority\n"
    if isinstance(body, bytes):
        path.write_bytes(head.encode() + body)
    else:
        path.write_text(head + body, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "body",
    [
        "bofa,checking,7890,monthly,,,=HYPERLINK(1),high\n",
        "bofa,checking,7890,monthly,,,+1,high\n",
        "bofa,checking,7890,monthly,,,-1,high\n",
        "bofa,checking,7890,monthly,,,@SUM(1),high\n",
        'bofa,checking,7890,monthly,,,"\tx",high\n',
        'bofa,checking,7890,monthly,"\r=x",,x,high\n',
        "bofa,checking,7890,monthly,=cmd,,x,high\n",
    ],
)
def test_register_rejects_formula_cells(tmp_path: Path, body: str) -> None:
    with pytest.raises(intake.RegisterError, match="formula"):
        intake.load_register(_reg(tmp_path, body))


@pytest.mark.parametrize(
    "body, word",
    [
        ("bofa,checking,7890,monthly,<script>,,x,high\n", "owner"),
        ("bofa,checking,7890,monthly,,,acct 1234-5678-9012,high\n", "blocks"),
        ("bofa,checking,7890,monthly,,,<b>x</b>,high\n", "blocks"),
        ("bofa,checking,7890,monthly,,," + "x" * 300 + ",high\n", "long"),
    ],
)
def test_register_validates_owner_blocks_and_cell_length(
    tmp_path: Path, body: str, word: str
) -> None:
    with pytest.raises(intake.RegisterError, match=word):
        intake.load_register(_reg(tmp_path, body))


def test_register_bad_encoding_and_csv_are_register_errors(tmp_path: Path) -> None:
    with pytest.raises(intake.RegisterError):
        intake.load_register(_reg(tmp_path, b"bofa,checking,\xff\xfe,monthly,,,x,h\n"))
    with pytest.raises(intake.RegisterError):
        intake.load_register(_reg(tmp_path, "bofa," + "x" * 200_000 + "\n"))


def test_register_size_is_capped_before_reading(tmp_path: Path, monkeypatch) -> None:
    path = _reg(tmp_path, "bofa,checking,7890,monthly,,,x,high\n" * 20_000)
    monkeypatch.setattr(
        Path, "read_text", lambda *a, **k: pytest.fail("read before size check")
    )
    monkeypatch.setattr(
        Path, "read_bytes", lambda *a, **k: pytest.fail("read before size check")
    )
    with pytest.raises(intake.RegisterError, match="large"):
        intake.load_register(path)


def test_bad_register_bytes_are_unavailable_not_500(
    client: TestClient, tmp_path: Path
) -> None:
    path = tmp_path / "ev" / intake.EXPECTED_DOCS_NAME
    path.write_bytes(
        b"institution,doc_type,account_last4,cadence,owner,start,blocks,priority\n"
        b"bofa,checking,\xff\xfe,monthly,,,x,high\n"
    )
    rows = get(client, "missing")
    assert rows[0]["status"] == "unavailable"
