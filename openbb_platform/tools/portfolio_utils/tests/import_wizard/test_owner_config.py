"""Tests for the owner configuration store (#1493, AC-02). Synthetic fixtures only.

The publish target is an isolated SQLite sandbox under ``tmp_path``; nothing
here touches MySQL (the package conftest also installs the DB guard).
"""

# ruff: noqa: D103

from __future__ import annotations

import base64
import json
import logging
from datetime import date
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import config_store, owner_config
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.config_widgets import CONFIG_WIDGETS, readout
from portfolio_utils.import_wizard.migrate_owner_config import (
    OWNER_CONFIG_DDL,
    run as migrate_run,
)
from portfolio_utils.import_wizard.publish import sandbox_target
from portfolio_utils.import_wizard.service import UploadRequest, Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.validate import validate
from portfolio_utils.import_wizard.widgets import widgets_manifest

FIX = Path(__file__).parent / "fixtures"
TEMPLATES = (
    Path(__file__).resolve().parents[5] / "deploy" / "docker" / "advisor-templates"
)
TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def config_bytes(**changes) -> bytes:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    for key, value in changes.items():
        tree[key] = value
    return yaml.safe_dump(tree, sort_keys=False).encode()


def edited_weight() -> bytes:
    """v2: one model weight edited (VTI 40 -> 45, VXUS 20 -> 15) and a later as_of."""
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["as_of"] = "2026-06-01"
    tree["models"][0]["weights"] = {"VTI": 45, "VXUS": 15, "BND": 40}
    return yaml.safe_dump(tree, sort_keys=False).encode()


@pytest.fixture
def wizard(tmp_path: Path) -> Wizard:
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    target = sandbox_target(str(tmp_path / "evidence" / "staging" / "sandbox.sqlite"))
    return Wizard(store, target)


def upload(
    wizard: Wizard,
    data: bytes,
    doc_type: str = "config_yaml",
    name: str = "c.yaml",
    **kw,
) -> dict:
    upload_id = wizard.submit(
        UploadRequest(
            institution="owner", doc_type=doc_type, filename=name, data=data, **kw
        )
    )
    return wizard.process(upload_id)


def views(wizard: Wizard, view: str, **params) -> object:
    return readout(wizard.target, view, {k: str(v) for k, v in params.items()})


# -- schema and validation ------------------------------------------------------
def test_synthetic_yaml_and_template_validate() -> None:
    for path in (
        FIX / "household_config_synthetic.yaml",
        TEMPLATES / "household_config.yaml",
    ):
        checked = validate(path.read_bytes(), path.name)
        assert checked.ok and checked.kind == "yaml", (path, checked.reason)
        result = owner_config.extract_config("config_yaml", checked, None)
        assert not result.problem, (path, result.problem)
        assert not owner_config.check_merged([r.values for r in result.records])
    kinds = {r.values["kind"] for r in result.records}
    assert {
        "profile",
        "model",
        "model_weight",
        "bucket",
        "member_role",
        "account",
    } <= kinds


def test_weights_not_summing_to_100_are_quarantined(wizard: Wizard) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["models"][0]["weights"]["VTI"] = 35  # sums to 95
    state = upload(wizard, yaml.safe_dump(tree).encode())
    assert state["state"] == "failed" and state["quarantined"]
    assert "weights" in state["reason"] and "100" in state["reason"]
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["profiles"][0]["mix"]["cash"] = 15  # 105
    state = upload(wizard, yaml.safe_dump(tree).encode())
    assert state["quarantined"] and "mix" in state["reason"]


def test_unknown_keys_and_names_are_quarantined(wizard: Wizard) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["profiles"][0]["colour"] = "blue"
    state = upload(wizard, yaml.safe_dump(tree).encode())
    assert state["quarantined"] and "unknown key" in state["reason"]
    assert "blue" not in state["reason"]
    # Members are roles only: a name field is an unknown key, a name as role fails.
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["members"][0]["name"] = "Synthetic Person"
    assert upload(wizard, yaml.safe_dump(tree).encode())["quarantined"]
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    # An extra, unreferenced member whose "role" is a name: rejected by the enum.
    tree["members"].append({"role": "Synthetic Person"})
    state = upload(wizard, yaml.safe_dump(tree).encode())
    assert state["quarantined"] and "Synthetic" not in state["reason"]
    assert "members[3].role" in state["reason"]
    # Unknown top-level section and an unsupported schema version.
    assert upload(wizard, config_bytes(extra_section=[]))["quarantined"]
    assert "schema_version" in upload(wizard, config_bytes(schema_version=2))["reason"]


def test_dangling_references_are_quarantined(wizard: Wizard) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["buckets"][0]["model"] = "No such model"
    state = upload(wizard, yaml.safe_dump(tree).encode())
    assert state["quarantined"] and "undefined model" in state["reason"]


def test_unsafe_yaml_is_rejected_before_extraction() -> None:
    bomb = b"a: &a [x, x]\nb: [*a, *a]\n"
    assert not validate(bomb, "c.yaml").ok
    assert not validate(b"a: !!python/object:os.system x\n", "c.yaml").ok
    assert not validate(b"a: 1\na: 2\n", "c.yml").ok  # duplicate keys
    assert not validate(b"- just\n- a list\n", "c.yaml").ok
    assert not validate(b"a: 1\n---\nb: 2\n", "c.yaml").ok
    assert not validate(b"a: '=cmd()'\n", "c.yaml").ok  # formula-like text
    deep = validate(b"a: " + b"[" * 5000 + b"]" * 5000 + b"\n", "c.yaml")
    assert not deep.ok and "deep" in deep.reason


def test_unmasked_account_numbers_never_stored(wizard: Wizard) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["accounts"][0]["label"] = "Brokerage 99991234"
    state = upload(wizard, yaml.safe_dump(tree).encode())
    assert state["state"] == "blocked"
    labels = [
        r["values"]["payload"]["label"]
        for r in state["records"]
        if r["values"]["kind"] == "account"
    ]
    assert "Account (****1234)" in labels
    assert "99991234" not in json.dumps(state)


SPLIT_LABELS = [
    "Brokerage 1234-5678-9012",
    "X 123 456 789",
    "Acct 12.34.56.78",
    "Acct #12/34/56/78",
]


def test_masking_helper_semantics() -> None:
    from portfolio_utils.import_wizard.masking import (
        digit_count,
        is_masked_ok,
        mask_label,
    )

    assert digit_count("X 123 456 789") == 9
    assert is_masked_ok("Joint 1234") and not is_masked_ok("Joint 12345")
    assert mask_label("Joint 1234") == "Joint 1234"
    assert mask_label("X 123 456 789") == "Account (****6789)"
    assert mask_label("Brokerage 1234-5678-9012") == "Account (****9012)"


@pytest.mark.parametrize("label", SPLIT_LABELS)
def test_separator_split_digits_masked_in_account_label(
    wizard: Wizard, label: str
) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["accounts"][0]["label"] = label
    state = upload(wizard, yaml.safe_dump(tree).encode())
    labels = [
        r["values"]["payload"]["label"]
        for r in state["records"]
        if r["values"]["kind"] == "account"
    ]
    assert any(x.startswith("Account (****") for x in labels)
    assert all(owner_config.is_masked_ok(x) for x in labels)
    assert not any(c in json.dumps(state) for c in ("1234-5678", "123 456", "12.34.56"))


@pytest.mark.parametrize("label", SPLIT_LABELS)
def test_separator_split_digits_masked_in_holding_map_account(
    wizard: Wizard, label: str
) -> None:
    tree = yaml.safe_load((FIX / "household_config_synthetic.yaml").read_text())
    tree["accounts"][0]["label"] = label
    tree["holding_map"] = [{"symbol": "VTI", "account": label}]
    state = upload(wizard, yaml.safe_dump(tree).encode())
    maps = [
        r["values"]["payload"].get("account")
        for r in state["records"]
        if r["values"]["kind"] == "holding_map"
    ]
    assert all(owner_config.is_masked_ok(x or "") for x in maps)
    assert "Account (****" in json.dumps(maps)
    assert not any(c in json.dumps(state) for c in ("1234-5678", "123 456", "12.34.56"))


@pytest.mark.parametrize("label", SPLIT_LABELS)
def test_label_schema_rejects_unmasked_split_digits(label: str) -> None:
    for kind, fld in (("account", "label"), ("holding_map", "account")):
        base = {
            "account": {
                "label": "ok",
                "institution": "inst",
                "type": "brokerage",
                "tax_type": "taxable",
            },
            "holding_map": {"symbol": "VTI", "account": "ok"},
        }[kind]
        base[fld] = label
        assert owner_config.check(owner_config.KIND_SCHEMAS[kind], base)


@pytest.mark.parametrize("label", SPLIT_LABELS)
def test_account_register_csv_masks_split_digits(wizard: Wizard, label: str) -> None:
    csv_text = f'label,institution,type,tax_type\n"{label}",inst,brokerage,taxable\n'
    state = upload(wizard, csv_text.encode(), "account_register_csv", "r.csv")
    blob = json.dumps(state)
    assert "Account (****" in blob
    assert not any(c in blob for c in ("1234-5678", "123 456", "12.34.56"))


def test_yaml_unhashable_key_is_quarantined_not_a_500() -> None:
    result = validate(b"? [a, b]\n: 1\n", "c.yaml")
    assert not result.ok and "keys" in result.reason
    assert not validate(b"? {a: b}\n: 1\n", "c.yaml").ok


def test_validate_catches_type_error(monkeypatch) -> None:
    from portfolio_utils.import_wizard import validate as v

    def boom(*_a, **_k):
        raise TypeError("unhashable")

    monkeypatch.setattr(v, "_validate_csv", boom)
    assert not v.validate(b"a,b\n1,2\n", "c.csv").ok


def test_http_unhashable_yaml_key_is_not_a_500(client: TestClient) -> None:
    file_value = json.dumps(
        {"name": "c.yaml", "data": base64.b64encode(b"? [a, b]\n: 1\n").decode()}
    )
    res = client.post(
        "/upload",
        json={"document": "owner:config_yaml", "file": file_value},
        headers=AUTH,
    )
    assert res.status_code < 500, res.text


# -- versions, duplicates and as_of ----------------------------------------------
def test_publish_v1_duplicate_v2_and_as_of(wizard: Wizard, caplog) -> None:
    caplog.set_level(logging.INFO, logger="portfolio_utils.import_wizard")
    first = upload(wizard, config_bytes())
    assert first["state"] == "blocked", first.get("reason")
    assert first["counts"]["new"] == first["counts"]["staged"] > 0
    receipt = wizard.accept(first["upload_id"])
    assert receipt["tables"]["owner_config_version"] == {
        "inserted": 1,
        "skipped_duplicate": 0,
        "version_no": 1,
    }
    assert receipt["period"] == {"start": "2026-01-01", "end": "2026-01-01"}

    # Re-upload of the same file: detected as a duplicate, nothing new published.
    again = upload(wizard, config_bytes())
    assert again["exact_duplicate"] is True
    assert again["counts"]["new"] == 0 and again["counts"]["changed"] == 0
    assert wizard.accept(again["upload_id"])["receipt_id"] == receipt["receipt_id"]
    assert len(config_store.versions(wizard.target, "synthetic-household")) == 1

    # Editing one weight publishes v2 ...
    second = upload(wizard, edited_weight())
    assert second["counts"]["changed"] == 2 and second["counts"]["new"] == 0
    receipt2 = wizard.accept(second["upload_id"])
    assert receipt2["tables"]["owner_config_version"]["version_no"] == 2

    # ... and as_of before v2 still shows v1.
    before = views(wizard, "models", as_of="2026-03-01")
    after = views(wizard, "models", as_of="2026-07-01")
    core_before = next(r for r in before if r["model"] == "Core 60/40")
    core_after = next(r for r in after if r["model"] == "Core 60/40")
    assert (
        core_before["config_version"] == 1 and "VTI 40" in core_before["constituents"]
    )
    assert core_after["config_version"] == 2 and "VTI 45" in core_after["constituents"]
    assert core_before["config_as_of"] == "2026-01-01"
    # Before any version: unknown, never zero.
    (unknown,) = views(wizard, "models", as_of="2025-12-31")
    assert unknown["status"] == "unknown" and unknown["config_version"] is None
    # Logs carry ids, counts and hashes only.
    text = caplog.text
    for secret in ("Core 60/40", "VTI", "****0001", "Balanced"):
        assert secret not in text


def test_same_content_with_a_new_as_of_is_a_new_version(wizard: Wizard) -> None:
    wizard.accept(upload(wizard, config_bytes())["upload_id"])
    state = upload(wizard, config_bytes(as_of="2026-04-01"))
    assert state["counts"]["unchanged"] == state["counts"]["staged"]
    receipt = wizard.accept(state["upload_id"])
    assert receipt["tables"]["owner_config_version"]["version_no"] == 2
    assert views(wizard, "models", as_of="2026-02-01")[0]["config_version"] == 1
    assert views(wizard, "models", as_of="2026-04-01")[0]["config_version"] == 2


def test_partial_csv_upload_carries_other_kinds(wizard: Wizard) -> None:
    wizard.accept(upload(wizard, config_bytes())["upload_id"])
    csv_bytes = (TEMPLATES / "holding_map.csv").read_bytes()
    state = upload(
        wizard, csv_bytes, "holding_map_csv", "holding_map.csv", as_of=date(2026, 2, 1)
    )
    assert state["state"] == "blocked", state.get("reason")
    assert {r["values"]["kind"] for r in state["records"]} == {"holding_map"}
    wizard.accept(state["upload_id"])
    (version,) = [
        v
        for v in config_store.versions(wizard.target, "synthetic-household")
        if v["version_no"] == 2
    ]
    assert "holding_map" in version["kinds"] and "profile" in version["kinds"]
    # Profiles carried over unchanged into v2.
    assert views(wizard, "profiles", as_of="2026-02-02")[0]["config_version"] == 2


def test_account_register_csv_feeds_account_items(wizard: Wizard) -> None:
    wizard.accept(upload(wizard, config_bytes())["upload_id"])
    data = (TEMPLATES / "owner_config_accounts.csv").read_bytes()
    state = upload(
        wizard,
        data,
        "account_register_csv",
        "owner_config_accounts.csv",
        as_of=date(2026, 3, 1),
    )
    assert state["state"] == "blocked", state.get("reason")
    wizard.accept(state["upload_id"])
    accounts = config_store.items_in_force(
        wizard.target, "synthetic-household", "2026-03-02", "account"
    )
    assert accounts and all(a["payload"]["label"].count("****") == 1 for a in accounts)
    assert {"is_liability", "in_net_worth", "cadence_days", "tax_type"} <= set(
        accounts[0]["payload"]
    )


# -- readouts --------------------------------------------------------------------
def test_readouts_after_publish(wizard: Wizard) -> None:
    wizard.accept(upload(wizard, config_bytes())["upload_id"])
    profiles = views(wizard, "profiles", as_of="2026-02-01")
    balanced = next(r for r in profiles if r["profile"] == "Balanced")
    assert (balanced["equity"], balanced["bonds"], balanced["cash"]) == (60, 35, 5)
    assert "Retirement" in balanced["used_by"] and balanced["status"] == "ok"
    assign = views(wizard, "assign", as_of="2026-02-01", group_by="goal")
    assert {r["bucket"]: r["model"] for r in assign} == {
        "Retirement": "Core 60/40",
        "Near-term goals": "Capital preservation",
    }
    # A pivot with no configured buckets is "none configured", not invented.
    (none,) = views(wizard, "assign", as_of="2026-02-01", group_by="tag")
    assert none["status"] == "none configured" and none["profile"] is None
    members = views(wizard, "members", as_of="2026-02-01")
    assert {r["role"] for r in members} == {"Owner", "Spouse", "Joint"}
    assert all(set(r) >= {"member", "role", "buckets"} for r in members)
    sleeves = views(wizard, "sleeves", as_of="2026-02-01")
    assert sleeves[0]["sleeve"] == "Core equity" and sleeves[0]["target_pct"] is None
    chart = views(wizard, "profiles_mix", as_of="2026-02-01")
    assert [t["name"] for t in chart["data"]] == ["Equity", "Bonds", "Cash"]
    # Stale after review_every_days.
    assert views(wizard, "profiles", as_of="2027-06-01")[0]["status"] == "stale"


def test_readout_unavailable_when_target_fails(tmp_path: Path) -> None:
    def broken():
        raise OSError("down")

    from portfolio_utils.import_wizard.publish import SqlTarget  # noqa: PLC0415

    (row,) = readout(
        SqlTarget("sandbox", broken, "sqlite"), "profiles", {"as_of": "2026-01-01"}
    )
    assert row["status"] == "unavailable" and row["equity"] is None


# -- HTTP: token gate and manifest ----------------------------------------------
@pytest.fixture
def client(tmp_path: Path, monkeypatch, wizard: Wizard) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    return TestClient(create_app(wizard))


@pytest.mark.parametrize(
    "view", ["profiles", "assign", "profiles_mix", "models", "members", "sleeves"]
)
def test_config_routes_are_token_gated(
    client: TestClient, monkeypatch, view: str
) -> None:
    url = f"/pm/config/{view}"
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert (
        client.get(url, headers=AUTH, params={"as_of": "2026-01-01"}).status_code == 200
    )
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


def test_unknown_view_and_bad_date(client: TestClient) -> None:
    assert client.get("/pm/config/nope", headers=AUTH).status_code == 404
    assert (
        client.get("/pm/config/models", headers=AUTH, params={"as_of": "x"}).status_code
        == 422
    )


def test_http_upload_preview_accept(client: TestClient) -> None:
    data = config_bytes()
    file_value = json.dumps(
        {"name": "household_config.yaml", "data": base64.b64encode(data).decode()}
    )
    res = client.post(
        "/upload",
        json={"document": "owner:config_yaml", "file": file_value},
        headers=AUTH,
    )
    assert res.status_code == 200, res.text
    preview = client.get("/w/preview", headers=AUTH).json()
    assert preview and all(r["flags"].startswith("new") for r in preview)
    msg = client.post("/decide", json={"accept": True}, headers=AUTH).json()["message"]
    assert "accepted" in msg and " 0 rows" not in msg
    rows = client.get(
        "/pm/config/models", headers=AUTH, params={"as_of": "2026-02-01"}
    ).json()
    assert rows[0]["config_version"] == 1


def test_manifest_serves_the_six_config_widgets() -> None:
    manifest = widgets_manifest()
    ids = {
        "pm_pr_profiles",
        "pm_pr_assign",
        "pm_pr_compare",
        "pm_pr_models",
        "pm_pr_people",
        "pm_bk_sleeves",
    }
    assert ids == set(CONFIG_WIDGETS) and ids <= set(manifest)
    for wid in ids:
        assert "MOCK" not in manifest[wid]["name"]
        assert manifest[wid]["endpoint"].startswith("pm/config/")
        assert not manifest[wid].get("disableRetrievalForCopilot")
        names = {p["paramName"] for p in manifest[wid]["params"]}
        assert names == {"household_id", "as_of", "group_by"}


# -- migration -----------------------------------------------------------------
def test_migration_is_a_dry_run_by_default(capsys) -> None:
    def no_connect(_db):
        raise AssertionError("dry run must not connect")

    assert migrate_run(["--database", "synthetic_db"], connect=no_connect) == 0
    out = capsys.readouterr().out
    assert (
        "dry run" in out
        and "owner_config_version" in out
        and "owner_config_item" in out
    )
    assert len(OWNER_CONFIG_DDL) == 2 and all(
        "IF NOT EXISTS" in d for d in OWNER_CONFIG_DDL
    )
    assert all("DROP" not in d and "ALTER" not in d for d in OWNER_CONFIG_DDL)


def test_migration_apply_creates_missing_tables_only() -> None:
    existing = {"owner_config_version"}  # half-applied earlier
    executed: list[str] = []

    class Cur:
        last = None

        def execute(self, sql, params=()):
            executed.append(sql)
            if sql.startswith("SHOW TABLES"):
                self.last = params[0]
            elif sql.startswith("CREATE TABLE IF NOT EXISTS owner_config_item"):
                existing.add("owner_config_item")

        def fetchone(self):
            return (self.last,) if self.last in existing else None

    class Conn:
        def cursor(self):
            return Cur()

        def commit(self):
            pass

        def close(self):
            pass

    assert (
        migrate_run(["--database", "d", "--apply", "--yes"], connect=lambda _d: Conn())
        == 0
    )
    creates = [s for s in executed if s.startswith("CREATE")]
    assert len(creates) == 1 and "owner_config_item" in creates[0]
