"""Contract tests for the advisor UX demo backend (no network, no DB).

python -m pytest deploy/docker/advisor-demo/tests -q
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from advisor_demo import agent, data, registry  # noqa: E402
from advisor_demo.app import app  # noqa: E402
from advisor_demo.widgets import REGISTRY  # noqa: E402

ORIGIN = "http://127.0.0.1:1420"


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


@pytest.fixture(scope="module")
def manifest(client):
    return client.get("/widgets.json").json()


def _check_shape(wtype: str, body, wid: str) -> None:
    if wtype == "markdown":
        assert isinstance(body, str) and body.strip(), wid
    elif wtype == "metric":
        assert isinstance(body, list) and body, wid
        for card in body:
            assert {"label", "value"} <= set(card), wid
    elif wtype == "table":
        assert isinstance(body, list), wid
        assert all(isinstance(r, dict) for r in body), wid
    elif wtype == "chart":
        assert isinstance(body, dict) and isinstance(body.get("data"), list), wid
        assert body["data"] and "layout" in body, wid
    elif wtype == "newsfeed":
        assert isinstance(body, list) and body, wid
        for item in body:
            assert {"title", "date", "author", "excerpt", "body"} <= set(item), wid
    else:  # pragma: no cover - guards new types
        pytest.fail(f"{wid}: untested widget type {wtype}")


def test_manifest_is_rich_and_well_formed(manifest):
    assert len(manifest) >= 90
    types = {w["type"] for w in manifest.values()}
    assert {"metric", "table", "chart", "markdown", "newsfeed"} <= types
    for wid, spec in manifest.items():
        assert spec["endpoint"] == f"w/{wid}"
        assert 1 <= spec["gridData"]["w"] <= 40, wid
        assert {p["paramName"] for p in spec["params"]} <= set(
            registry.PARAM_SPECS
        ), wid


@pytest.mark.parametrize("wid", sorted(REGISTRY))
def test_every_widget_returns_valid_data_for_its_type(client, manifest, wid):
    resp = client.get(f"/w/{wid}")
    assert resp.status_code == 200, wid
    _check_shape(manifest[wid]["type"], resp.json(), wid)
    if manifest[wid]["type"] == "table":
        cols = manifest[wid].get("data", {}).get("table", {}).get("columnsDefs")
        assert cols, f"{wid}: table needs columnsDefs"
        fields = {c["field"] for c in cols}
        for row in resp.json():
            assert set(row) <= fields, f"{wid}: row keys not in columnsDefs"


def test_hide_amounts_masks_money_but_not_counts(client):
    shown = client.get("/w/adv_ov_kpis").json()
    hidden = client.get("/w/adv_ov_kpis", params={"hide_amounts": "hide"}).json()
    assert "$" in shown[0]["value"]
    assert hidden[0]["value"] == registry.HIDDEN
    rows = client.get("/w/adv_acct_table", params={"hide_amounts": "hide"}).json()
    assert all(r["balance"] == registry.HIDDEN for r in rows)


def test_percent_columns_are_percentage_points(client):
    # Workspace's "percent" formatter appends % without multiplying by 100.
    rows = client.get("/w/adv_doc_review").json()
    assert rows[0]["confidence"] == 99.0


def test_shared_context_is_edited_only_on_the_context_bar(manifest):
    bar = {p["paramName"]: p for p in manifest["adv_context_bar"]["params"]}
    assert all(p.get("show", True) for p in bar.values())
    kpis = {p["paramName"]: p for p in manifest["adv_ov_kpis"]["params"]}
    assert kpis["household_id"]["show"] is False
    lots = {p["paramName"]: p for p in manifest["adv_pf_taxlots"]["params"]}
    assert lots["symbol"].get("show", True), "drill-through symbol stays visible"


def test_unknown_is_not_zero(client):
    rows = client.get("/w/adv_ov_obligations").json()
    hsa = [r for r in rows if r["account"] == "DEMO-HSA-01"][0]
    assert hsa["amount"] is None and hsa["state"] == "unknown"


def test_shared_context_changes_numbers(client):
    all_scope = client.get("/w/adv_ov_kpis").json()[0]["value"]
    cash = client.get("/w/adv_ov_kpis", params={"account_scope": "cash"}).json()[0][
        "value"
    ]
    assert all_scope != cash


def test_unknown_widget_is_404(client):
    assert client.get("/w/nope").status_code == 404


def test_apps_reference_only_existing_widgets(client, manifest):
    apps_json = client.get("/apps.json").json()
    names = [a["name"] for a in apps_json]
    assert names[0] == "Personal Financial Advisor"
    assert len(apps_json) == 7
    curated = apps_json[0]
    assert [t["name"] for t in curated["tabs"].values()] == [
        "Overview",
        "Accounts",
        "Documents & Review",
        "Portfolio",
        "Tax & Retirement",
        "Plans & Goals",
        "Reports",
        "Settings & Health",
    ]
    for app_ in apps_json:
        assert app_["selected_agent"] == agent.AGENT_ID
        group_names = {g["name"] for g in app_["groups"]}
        for group in app_["groups"]:
            assert set(group["widgetIds"]) <= set(manifest), group
        for tab in app_["tabs"].values():
            assert tab["layout"], tab["name"]
            for item in tab["layout"]:
                assert (
                    item["i"] in manifest
                ), f"{app_['name']}/{tab['name']}: {item['i']}"
                assert item["x"] + item["w"] <= 40
                assert set(item["groups"]) <= group_names


def test_every_widget_is_placed_somewhere(client):
    placed = {
        item["i"]
        for a in client.get("/apps.json").json()
        for t in a["tabs"].values()
        for item in t["layout"]
    }
    assert placed == set(REGISTRY)


def test_cors_allows_workspace_origin(client):
    resp = client.options(
        "/widgets.json",
        headers={"Origin": ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert resp.headers.get("access-control-allow-origin") == ORIGIN
    resp = client.options(
        "/widgets.json",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.headers.get("access-control-allow-origin") is None


def _query_payload() -> dict:
    wid = "11111111-1111-1111-1111-111111111111"

    def param(name, value):
        return {"name": name, "type": "text", "description": "", "current_value": value}

    return {
        "messages": [{"role": "human", "content": "How concentrated am I?"}],
        "widgets": {
            "primary": [
                {
                    "uuid": wid,
                    "origin": "Advisor Demo (synthetic)",
                    "widget_id": "adv_pf_concentration",
                    "name": "Concentration (HHI)",
                    "description": "",
                    "params": [
                        param("household_id", "demo-family"),
                        param("as_of", "2026-11-30"),
                        param("scenario", "baseline"),
                        param("account_scope", "all"),
                        param("secret_note", "1,234,567.89"),
                    ],
                }
            ],
            "secondary": [],
        },
        "workspace_state": {
            "current_dashboard_info": {
                "id": "d1",
                "name": "Personal Financial Advisor",
                "current_tab_id": "portfolio",
                "current_tab_name": "Portfolio",
                "tabs": [
                    {
                        "tab_id": "portfolio",
                        "tab_name": "Portfolio",
                        "widgets": [
                            {"widget_uuid": wid, "name": "Concentration (HHI)"}
                        ],
                    }
                ],
            }
        },
    }


def _events(text: str) -> list[tuple[str, dict]]:
    out = []
    for frame in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in frame.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_agents_json_declares_streaming_and_dashboard_context(client):
    body = client.get("/agents.json").json()
    spec = body[agent.AGENT_ID]
    assert spec["endpoints"]["query"] == "/v1/query"
    assert spec["features"]["streaming"] and spec["features"]["widget-dashboard-select"]
    # Workspace validates agents.json with zod: an empty `image` fails z.url()
    # and drops every agent from the holder.
    assert spec.get("image", "http://x") != ""
    assert {"name", "description", "endpoints"} <= set(spec)


def test_agent_streams_context_echo_with_citations(client):
    resp = client.post("/v1/query", json=_query_payload())
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = _events(resp.text)
    kinds = [e for e, _ in events]
    assert kinds[0] == "copilotStatusUpdate"
    assert "copilotCitationCollection" in kinds
    text = "".join(d["delta"] for e, d in events if e == "copilotMessageChunk")
    assert "Personal Financial Advisor > Portfolio" in text
    assert "Demo Family" in text and "2026-11-30" in text
    cites = [d for e, d in events if e == "copilotCitationCollection"][0]["citations"]
    assert cites[0]["source_info"]["widget_id"] == "adv_pf_concentration"
    # privacy: non-approved params never leave the agent
    assert "1,234,567.89" not in resp.text and "secret_note" not in resp.text


def test_agent_rejects_empty_messages(client):
    assert client.post("/v1/query", json={"messages": []}).status_code == 422


def test_fixture_is_synthetic():
    assert data.HOUSEHOLDS[data.DEFAULT_HOUSEHOLD] == "Demo Family"
    assert all(a[0].startswith("DEMO-") for a in data.ACCOUNTS)
