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

from advisor_demo import agent, apps, data, pdfs, prompts, registry  # noqa: E402
from advisor_demo.app import app  # noqa: E402
from advisor_demo.widgets import REGISTRY  # noqa: E402

ORIGIN = "http://127.0.0.1:1420"
TOKEN = "test-advisor-token"  # noqa: S105  # nosec B105 - test value


@pytest.fixture(autouse=True)
def _mock_agent_mode(monkeypatch):
    """Run these contract tests against the canned DEMO (mock) assistant."""
    monkeypatch.setenv("ADVISOR_AGENT_MODE", "mock")
    monkeypatch.delenv("ADVISOR_DEMO_TOKEN_FILE", raising=False)
    monkeypatch.setenv("ADVISOR_DEMO_TOKEN", TOKEN)
    monkeypatch.setenv("ADVISOR_DEMO_QUERY_PER_MINUTE", "10000")


@pytest.fixture(scope="module")
def client():
    """Return an authorized client (the token gate itself: test_security.py).

    Module-scoped fixtures (``manifest``) run before the autouse one, so the
    token is configured here as well.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("ADVISOR_DEMO_TOKEN_FILE", raising=False)
        mp.setenv("ADVISOR_DEMO_TOKEN", TOKEN)
        mp.setenv("ADVISOR_DEMO_QUERY_PER_MINUTE", "10000")
        yield TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})


@pytest.fixture(scope="module")
def manifest(client):
    return client.get("/widgets.json").json()


@pytest.fixture(scope="module")
def full_manifest():
    """Every mock the server can render (placed or not)."""
    return {wid: spec.manifest() for wid, spec in REGISTRY.items()}


def _check_shape(wtype: str, body, wid: str) -> None:
    if wtype == "pdf":
        assert isinstance(body, bytes) and body.startswith(b"%PDF-"), wid
    elif wtype == "markdown":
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
    # Shrinks as components go real (#1487); batch 3 leaves 36 placed mocks.
    assert len(manifest) >= 30
    assert set(manifest) == apps.placed_mock_ids()
    types = {w["type"] for w in manifest.values()}
    assert {"metric", "table", "chart", "markdown"} <= types
    for wid, spec in manifest.items():
        if wid in registry.LIVE:  # real stack status (#1515)
            assert spec["endpoint"].startswith("ops/settings/"), wid
        else:
            assert spec["endpoint"] == f"w/{wid}"
        assert 1 <= spec["gridData"]["w"] <= 40, wid
        assert {p["paramName"] for p in spec["params"]} <= set(
            registry.PARAM_SPECS
        ), wid


@pytest.mark.parametrize("wid", sorted(REGISTRY))
def test_every_widget_returns_valid_data_for_its_type(client, full_manifest, wid):
    manifest = full_manifest
    resp = client.get(f"/w/{wid}")
    assert resp.status_code == 200, wid
    if manifest[wid]["type"] == "pdf":
        assert resp.headers["content-type"] == "application/pdf"
        _check_shape("pdf", resp.content, wid)
        return
    _check_shape(manifest[wid]["type"], resp.json(), wid)
    if manifest[wid]["type"] == "table":
        cols = manifest[wid].get("data", {}).get("table", {}).get("columnsDefs")
        assert cols, f"{wid}: table needs columnsDefs"
        fields = {c["field"] for c in cols}
        for row in resp.json():
            assert set(row) <= fields, f"{wid}: row keys not in columnsDefs"


def test_hide_amounts_masks_money_but_not_counts(client):
    shown = client.get("/w/adv_pf_kpis").json()
    hidden = client.get("/w/adv_pf_kpis", params={"hide_amounts": "hide"}).json()
    assert "$" in shown[0]["value"]
    assert hidden[0]["value"] == registry.HIDDEN
    rows = client.get("/w/adv_acct_table", params={"hide_amounts": "hide"}).json()
    assert all(r["balance"] == registry.HIDDEN for r in rows)


def test_shared_context_is_set_only_in_the_context_header(full_manifest):
    manifest = full_manifest
    # No widget shows household/scope/as-of/scenario/amounts in its header:
    # the overlay-patched context header sets them once for the app.
    for wid, spec in manifest.items():
        for param in spec["params"]:
            if param["paramName"] in registry.CTX:
                assert param["show"] is False, (wid, param["paramName"])
    lots = {p["paramName"]: p for p in manifest["adv_pf_taxlots"]["params"]}
    assert lots["symbol"].get("show", True), "drill-through symbol stays visible"


def test_context_sent_widget_is_gone(manifest, client):
    assert "adv_ai_context" not in REGISTRY
    assert "adv_ai_context" not in manifest
    assert client.get("/w/adv_ai_context").status_code == 404


def test_kpi_tiles_are_tall_enough_for_two_rows(manifest):
    for wid, spec in manifest.items():
        if spec["type"] == "metric":
            assert spec["gridData"]["h"] >= registry.METRIC_MIN_H, wid


def test_cashflow_and_obligations_are_real_widgets(client):
    for wid in ("adv_ov_cashflow", "adv_ov_obligations"):
        assert wid not in REGISTRY
        assert wid in apps.REAL and apps.REAL[wid].backend == "Portfolio"
        assert client.get(f"/w/{wid}").status_code == 404


def test_shared_context_changes_numbers(client):
    all_scope = client.get("/w/adv_pf_kpis").json()[0]["value"]
    cash = client.get("/w/adv_pf_kpis", params={"account_scope": "cash"}).json()[0][
        "value"
    ]
    assert all_scope != cash


def test_unknown_widget_is_404(client):
    assert client.get("/w/nope").status_code == 404


EXPECTED_TABS = {
    "Personal Financial Advisor": [
        "Overview",
        "Accounts",
        "Documents & Review",
        "Portfolio",
        "Tax & Retirement",
        "Plans & Goals",
        "Reports",
        "Settings & Health",
        "Portfolio Intelligence",
        "Stock Research",
        "Data & Operations",
    ],
    "Trading Intelligence": [
        "Market Overview",
        "Screener & Signals",
        "Trade Plans & Paper Orders",
        "Intraday Session",
        "Risk & Journal",
        "Backtest & Validation",
    ],
    "Portfolio Manager": [
        "Overview",
        "Buckets",
        "Profiles & Models",
        "Allocation & Drift",
        "Risk & Analytics",
        "Performance & Attribution",
        "Tax Lots & Harvesting",
        "Trading Accounts",
    ],
}
REAL_IDS = json.loads((Path(__file__).parent / "real_widget_ids.json").read_text())


def _layout(app_):
    return {i["i"]: i for t in app_["tabs"].values() for i in t["layout"]}


def test_three_apps_mirror_the_approved_mockup(client, manifest):
    apps_json = client.get("/apps.json").json()
    assert [a["name"] for a in apps_json] == list(EXPECTED_TABS)
    known = set(manifest) | set(apps.REAL)
    for app_ in apps_json:
        assert app_["selected_agent"] == agent.AGENT_ID, app_["name"]
        tabs = list(app_["tabs"].values())
        assert [t["name"] for t in tabs] == EXPECTED_TABS[app_["name"]]
        assert all(t["id"] == k for k, t in app_["tabs"].items())
        group_names = {g["name"] for g in app_["groups"]}
        # The context header renders on dashboards with a household group.
        assert "household_id" in {g.get("paramName") for g in app_["groups"]}
        # Hide-amounts is a per-device display preference, never a group.
        assert "hide_amounts" not in {g.get("paramName") for g in app_["groups"]}
        for group in app_["groups"]:
            assert set(group["widgetIds"]) <= known, group
        for tab in tabs:
            assert tab["layout"][0]["i"] == "adv_context_bar", tab["name"]
            for item in tab["layout"]:
                assert item["i"] in known, f"{tab['name']}: {item['i']}"
                assert item["x"] + item["w"] <= 40
                assert set(item["groups"]) <= group_names
    advisor, trading, pm = apps_json
    advanced = [t for t in advisor["tabs"] if t.startswith(apps.ADVANCED_TAB_PREFIX)]
    assert len(advanced) == 3
    assert not any(
        t.startswith(apps.ADVANCED_TAB_PREFIX) for a in (trading, pm) for t in a["tabs"]
    )
    # TechTrade, intraday and backtesting moved out of the advisor app.
    advisor_ids = set(_layout(advisor))
    assert not advisor_ids & {"tt_scan_table", "pi_paper_blotter", "bt_runs"}
    # The advisor Portfolio tab is a summary that links to Portfolio Manager.
    portfolio = [i["i"] for i in advisor["tabs"]["portfolio"]["layout"]]
    assert "nav_pf_pm" in portfolio and "pi_brinson_attribution" not in portfolio
    for app_ in apps_json:
        assert "nav_apps" in _layout(app_) or app_ is advisor


def test_apps_reference_only_widgets_their_backend_serves(client, manifest):
    """Every placed id is a mock served here or a real id its backend serves."""
    for app_ in client.get("/apps.json").json():
        for wid in _layout(app_):
            if wid in apps.REAL:
                backend = apps.REAL[wid].backend
                assert wid in REAL_IDS[backend], f"{wid} not served by {backend}"
            else:
                assert wid in manifest, wid


def test_real_widgets_first_and_mocks_are_labelled(client, manifest):
    apps_json = client.get("/apps.json").json()
    placed = {wid for a in apps_json for wid in _layout(a)}
    real = placed & set(apps.REAL)
    mocks = placed - set(apps.REAL)
    # Real widgets are referenced by their own backend's id, never re-served here.
    assert real and not real & set(REGISTRY)
    assert mocks == set(manifest)
    for wid in mocks - registry.CHROME - registry.LIVE:
        assert manifest[wid]["name"].startswith("MOCK — not built yet"), wid
    for wid in (registry.CHROME | registry.LIVE) & mocks:
        assert not manifest[wid]["name"].startswith("MOCK"), wid
    # Real widgets per app (each app places some).
    for app_ in apps_json:
        assert set(_layout(app_)) & set(apps.REAL), app_["name"]
    advisor = apps_json[0]
    (ticker,) = [g for g in advisor["groups"] if g["type"] == "ticker"]
    assert "pi_equity_key_stats" in ticker["widgetIds"]
    assert "portfolio_cost_basis" not in ticker["widgetIds"]
    (ti_ticker,) = [g for g in apps_json[1]["groups"] if g["type"] == "ticker"]
    assert {"tt_signal_card", "pi_charting"} <= set(ti_ticker["widgetIds"])
    # Market Overview pins the index quote to index symbols via layout state.
    quote = _layout(apps_json[1])["equity_price_quote_fmp_cached_obb"]
    assert quote["state"]["params"]["symbol"].startswith("^GSPC")
    # A real OpenBB widget with a text `symbol` follows the header's symbol group.
    (sym,) = [
        g
        for g in advisor["groups"]
        if g.get("paramName") == "symbol" and g["type"] == "param"
    ]
    assert "equity_ownership_government_trades_fmp_cached_obb" in sym["widgetIds"]


def test_group_by_pivot_is_a_portfolio_manager_header_param(client):
    advisor, trading, pm = client.get("/apps.json").json()
    for app_ in (advisor, trading):
        assert "group_by" not in {g.get("paramName") for g in app_["groups"]}
    (group,) = [g for g in pm["groups"] if g.get("paramName") == "group_by"]
    assert group["defaultValue"] == "goal"
    walled = {i["i"] for i in pm["tabs"][apps.WALLED_TAB]["layout"]}
    # Trading Accounts never pivots with the long-term buckets.
    assert not walled & set(group["widgetIds"])
    pm_mocks = {w for w in _layout(pm) if w.startswith("pm_") and w not in walled}
    # Asset location is always on the account/tax pivot (#1501).
    # Goal projections are always on the goal pivot (#1504).
    fixed = {
        "pm_pr_profiles",
        "pm_pr_models",
        "pm_bk_location",
        "pm_bk_fan",
        "pm_rk_mc",
    }
    assert pm_mocks - fixed <= set(group["widgetIds"])
    # Since advisor batch 3 (#1487) every Portfolio Manager widget outside the
    # walled tab is real, so no mock is left to pivot; the real backend's
    # group_by handling is covered by the pm tests.
    assert not pm_mocks & set(REGISTRY)


def test_trading_accounts_are_walled_off_and_read_only(client, manifest):
    pm = client.get("/apps.json").json()[2]
    walled = [i["i"] for i in pm["tabs"][apps.WALLED_TAB]["layout"]]
    assert walled[1] == "pm_tr_guard"
    assert "WALLED OFF" in client.get("/w/pm_tr_guard").json()
    assert not set(walled) & apps.ORDER_WIDGETS
    for wid in (w for w in walled if w.startswith("pm_tr_ibkr")):
        assert "read-only" in manifest[wid]["name"].lower() or "view only" in (
            manifest[wid]["name"].lower()
        ), wid
    # No app places the live-execution bridge; only Trading's paper tabs place
    # the paper ticket, behind the PAPER ONLY guard.
    apps_json = client.get("/apps.json").json()
    for app_ in apps_json:
        assert "tt_execute_bridge" not in _layout(app_)
        for tab in app_["tabs"].values():
            ids = [i["i"] for i in tab["layout"]]
            if "pi_paper_ticket" in ids:
                assert app_["name"] == "Trading Intelligence"
                assert "ti_paper_guard" in ids


def test_every_tab_has_assistant_prompts(client):
    for app_ in client.get("/apps.json").json():
        assert app_["prompts"], app_["name"]
        for tab in app_["tabs"].values():
            got = prompts.TAB_PROMPTS.get((app_["name"], tab["name"]))
            assert got and len(got) >= 2, (app_["name"], tab["name"])
    assert prompts.prompts_for("Portfolio Manager (2)", "Buckets") == (
        prompts.TAB_PROMPTS[("Portfolio Manager", "Buckets")]
    )


# Real widgets' params as their own widgets.json on :6902 / :6120 declares them
# (names and types only; checked against the live backends on 2026-12-03).
REAL_PARAMS = {
    "portfolio_positions": {"owner": "endpoint", "account": "endpoint"},
    "portfolio_summary": {"owner": "endpoint", "account": "endpoint"},
    "portfolio_allocation": {"owner": "endpoint"},
    "portfolio_cost_basis": {"symbol": "endpoint", "account": "endpoint"},
    "portfolio_tax_summary": {"owner": "endpoint"},
    "portfolio_performance": {"owner": "endpoint"},
    "stock_fundamentals": {"symbol": "endpoint"},
    "stock_decision": {"symbol": "endpoint"},
    "tt_scan_table": {"symbol": "ticker"},
}


def test_header_drives_real_widgets_by_their_own_param_names(client):
    apps_json = client.get("/apps.json").json()
    seen = set()
    for app_ in apps_json:
        groups = {
            (g["type"], g.get("paramName")): g
            for g in app_["groups"]
            if g["type"] != "ticker"
        }
        tickers = [g for g in app_["groups"] if g["type"] == "ticker"]
        layout = _layout(app_)
        for wid, params in REAL_PARAMS.items():
            if wid not in layout:
                continue
            seen.add(wid)
            for name, ptype in params.items():
                if ptype == "ticker":
                    assert wid in tickers[0]["widgetIds"], wid
                else:
                    group = groups[("endpointParam", name)]
                    assert wid in group["widgetIds"], (wid, name)
                    # The default owner/account is never baked into the app.
                    if name in ("owner", "account"):
                        assert group["defaultValue"] == ""
    assert seen == set(REAL_PARAMS)
    advisor = apps_json[0]
    groups = {(g["type"], g.get("paramName")): g for g in advisor["groups"]}
    as_of = groups[("param", "snapshot_date")]
    assert as_of["defaultValue"] == data.DEFAULT_AS_OF
    assert "portfolio_positions" in as_of["widgetIds"]
    layout = _layout(advisor)
    assert set(layout["portfolio_positions"]["groups"]) == {
        groups[("endpointParam", "owner")]["name"],
        groups[("endpointParam", "account")]["name"],
        as_of["name"],
    }
    assert set(layout["stock_decision"]["groups"]) == {
        groups[("endpointParam", "symbol")]["name"]
    }
    # PI account widgets follow the header's household and account scope (#1494).
    assert "pi_xray_sector" not in apps.UNMAPPED_REAL
    assert {
        groups[("endpointParam", "owner")]["name"],
        groups[("endpointParam", "account")]["name"],
    } <= set(layout["pi_xray_sector"]["groups"])
    assert "pi_paper_blotter" in apps.UNMAPPED_REAL


def test_field_review_and_evidence_are_real_and_linked(client):
    """#1499: both widgets live on the import-wizard backend, not mocked here."""
    assert "adv_doc_review" not in REGISTRY and "adv_doc_evidence" not in REGISTRY
    assert apps.REAL["adv_doc_review"].backend == apps.IMPORT
    assert apps.REAL["adv_doc_evidence"].backend == apps.IMPORT
    group = [
        g
        for g in client.get("/apps.json").json()[0]["groups"]
        if g.get("paramName") == "pdf_anchor"
    ][0]
    assert {"adv_doc_review", "adv_doc_evidence"} <= set(group["widgetIds"])
    # The raw-document viewer is never requested by the AI agent.
    assert "adv_doc_evidence" in agent.NO_RETRIEVAL
    assert "adv_doc_review" not in agent.NO_RETRIEVAL


def test_pdf_is_well_formed_and_unknown_doc_404(client):
    body = client.get("/docs/DOC-0104.pdf").content
    assert body.startswith(b"%PDF-1.4") and body.rstrip().endswith(b"%%EOF")
    assert b"/Count 2" in body
    xref = int(body.rsplit(b"startxref\n", 1)[1].split(b"\n")[0])
    assert body[xref:].startswith(b"xref")
    assert client.get("/docs/REAL-1.pdf").status_code == 404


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
                        param("private_note", "1,234,567.89"),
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


def test_agent_requests_full_widget_data_for_the_view(client):
    resp = client.post("/v1/query", json=_query_payload())
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = _events(resp.text)
    assert [e for e, _ in events] == ["copilotStatusUpdate", "copilotFunctionCall"]
    call = events[1][1]
    assert call["function"] == "get_widget_data"
    (source,) = call["input_arguments"]["data_sources"]
    assert source["id"] == "adv_pf_concentration"
    assert source["widget_uuid"] == "11111111-1111-1111-1111-111111111111"
    # Every param goes through; nothing is filtered out any more.
    assert source["input_args"]["private_note"] == "1,234,567.89"
    # Workspace drops the tool round unless extra_state is non-empty.
    assert call["extra_state"]["advisor_view"]["tab"] == "Portfolio"


def _follow_up(call: dict, data_items: list) -> dict:
    first = _query_payload()
    return {
        "messages": [
            *first["messages"],
            {
                "role": "ai",
                "content": json.dumps(
                    {
                        "function": call["function"],
                        "input_arguments": call["input_arguments"],
                    }
                ),
            },
            {
                "role": "tool",
                "function": call["function"],
                "input_arguments": call["input_arguments"],
                "data": data_items,
                "extra_state": call["extra_state"],
            },
        ],
        "widgets": first["widgets"],
    }


def test_agent_answers_from_full_widget_values_and_shows_them(client):
    first = _events(client.post("/v1/query", json=_query_payload()).text)
    call = first[1][1]
    rows = [
        {"label": "HHI (0-1)", "value": 0.117},
        {"label": "Largest name", "value": "VTI 31.4%"},
        {"label": "Private balance", "value": "1,234,567.89"},
    ]
    item = {"content": json.dumps(rows), "data_format": {"data_type": "object"}}
    resp = client.post("/v1/query", json=_follow_up(call, [{"items": [item]}]))
    assert resp.status_code == 200
    events = _events(resp.text)
    kinds = [e for e, _ in events]
    assert "copilotFunctionCall" not in kinds
    assert "copilotCitationCollection" in kinds
    text = "".join(d["delta"] for e, d in events if e == "copilotMessageChunk")
    assert "Personal Financial Advisor > Portfolio" in text
    assert "Demo Family" in text and "2026-11-30" in text
    assert "HHI **0.117**" in text and "VTI 31.4%" in text
    # The visible "context sent" block holds exactly what arrived, values included.
    block = text.split("```json\n", 1)[1].split("\n```", 1)[0]
    (widget,) = json.loads(block)["widgets"]
    assert widget["widget_id"] == "adv_pf_concentration"
    assert widget["data"] == rows
    assert widget["params"]["private_note"] == "1,234,567.89"
    cites = [d for e, d in events if e == "copilotCitationCollection"][0]["citations"]
    assert cites[0]["source_info"]["widget_id"] == "adv_pf_concentration"
    # The sidebar suggests the current tab's own prompts.
    (sugg,) = [d for e, d in events if e == "copilotPromptSuggestions"]
    expected = prompts.TAB_PROMPTS[("Personal Financial Advisor", "Portfolio")]
    assert sugg["suggestions"] == expected
    assert expected[0] in text


def test_agent_suggests_prompts_for_new_app_tabs():
    for app_name, tab in (
        ("Portfolio Manager (2)", "Tax Lots & Harvesting"),
        ("Trading Intelligence", "Market Overview"),
    ):
        view = {"app": app_name, "tab": tab}
        frame = agent._suggestions(view)  # pylint: disable=protected-access
        got = json.loads(frame.split("data: ", 1)[1])["suggestions"]
        assert got == prompts.prompts_for(app_name, tab) != prompts.GENERIC


def _header_symbol_payload() -> dict:
    """Build a request: a real ticker widget on stale AAPL first, header on NVDA."""
    payload = _query_payload()
    bar, real, other_tab = (f"{n}2222222-2222-2222-2222-222222222222" for n in "abc")

    def param(name, value, ptype="text"):
        return {"name": name, "type": ptype, "description": "", "current_value": value}

    ctx = [
        param("household_id", "demo-single"),
        param("account_scope", "taxable"),
        param("as_of", "2026-10-31"),
        param("scenario", "rsu_sale"),
        param("hide_amounts", "show"),
        param("symbol", "NVDA"),
    ]
    payload["widgets"]["primary"].insert(
        0,
        {
            "uuid": real,
            "origin": "Portfolio Intelligence",
            "widget_id": "pi_equity_key_stats",
            "name": "Key Stats",
            "description": "",
            "params": [param("symbol", "AAPL", "ticker")],
        },
    )
    payload["widgets"]["secondary"] = [
        {
            "uuid": other_tab,
            "origin": "Portfolio Intelligence",
            "widget_id": "tt_signal_card",
            "name": "Signal",
            "description": "",
            "params": [param("symbol", "AAPL", "ticker")],
        },
        {
            "uuid": bar,
            "origin": "Advisor Demo (synthetic)",
            "widget_id": "adv_context_bar",
            "name": "Context & Trust Bar",
            "description": "",
            "params": ctx,
        },
    ]
    tab = payload["workspace_state"]["current_dashboard_info"]["tabs"][0]
    tab["widgets"] += [{"widget_uuid": bar}, {"widget_uuid": real}]
    return payload


def test_agent_shared_context_comes_from_the_header_not_real_widgets(client):
    events = _events(client.post("/v1/query", json=_header_symbol_payload()).text)
    call = events[1][1]
    shared = call["extra_state"]["advisor_view"]["shared_context"]
    # The context header's values (carried by the context bar) win over a real
    # widget's stale ticker, even when that widget is listed first.
    assert shared == {
        "household_id": "demo-single",
        "account_scope": "taxable",
        "as_of": "2026-10-31",
        "scenario": "rsu_sale",
        "symbol": "NVDA",
    }
    # And every widget the agent asks Workspace for is fetched on that symbol.
    by_id = {s["id"]: s for s in call["input_arguments"]["data_sources"]}
    assert by_id["pi_equity_key_stats"]["input_args"]["symbol"] == "NVDA"
    assert by_id["adv_pf_concentration"]["input_args"]["household_id"] == "demo-single"


def test_agent_answer_names_the_header_symbol(client):
    first = _events(client.post("/v1/query", json=_header_symbol_payload()).text)
    call = first[1][1]
    follow = _follow_up(call, [{"items": [{"content": "[]"}]}] * 3)
    text = "".join(
        d["delta"]
        for e, d in _events(client.post("/v1/query", json=follow).text)
        if e == "copilotMessageChunk"
    )
    assert "symbol: NVDA" in text
    assert "AAPL" not in text.split("```json", 1)[0]


def test_context_bar_carries_the_header_symbol_hidden(full_manifest):
    params = {p["paramName"]: p for p in full_manifest["adv_context_bar"]["params"]}
    assert params["symbol"]["show"] is False


def test_agent_rejects_empty_messages(client):
    assert client.post("/v1/query", json={"messages": []}).status_code == 422


def test_fixture_is_synthetic():
    assert data.HOUSEHOLDS[data.DEFAULT_HOUSEHOLD] == "Demo Family"
    assert all(a[0].startswith("DEMO-") for a in data.ACCOUNTS)
    assert all("SYNTHETIC" in title for title, _pages in pdfs.DOCS.values())


IMPORT_WIZARD_PKG = Path(__file__).resolve().parents[4] / (
    "openbb_platform/tools/portfolio_utils"
)


def test_documents_tab_places_the_import_wizard_first(client):
    """The #1488 wizard is the primary flow on Documents & Review (#1487)."""
    apps_json = client.get("/apps.json").json()
    advisor = apps_json[0]
    docs = advisor["tabs"]["documents"]
    assert docs["name"] == "Documents & Review"
    ids = [item["i"] for item in docs["layout"]]
    # Context bar, then the wizard's widgets, then the review widgets.
    assert ids[1 : 1 + len(apps.IMPORT_WIDGETS)] == list(apps.IMPORT_WIDGETS)
    assert {"adv_doc_review", "adv_doc_evidence"} <= set(ids)
    layout = {item["i"]: item for item in docs["layout"]}
    # Wizard and preview side by side, directly under the context bar.
    top = layout["adv_context_bar"]["h"]
    assert layout["import_wizard"]["y"] == layout["import_preview"]["y"] == top
    assert all(
        item["y"] > top for wid, item in layout.items() if wid.startswith("adv_doc")
    )
    (upload,) = [g for g in advisor["groups"] if g.get("paramName") == "upload_id"]
    assert upload["type"] == "param" and upload["defaultValue"] == ""
    assert set(upload["widgetIds"]) == {
        "import_wizard",
        "import_preview",
        "adv_doc_review",
    }
    assert upload["name"] in layout["import_wizard"]["groups"]
    assert upload["name"] in layout["import_preview"]["groups"]
    # Only the advisor app's Documents & Review tab places the wizard.
    for n, app_ in enumerate(apps_json):
        for tid, tab in app_["tabs"].items():
            placed = {i["i"] for i in tab["layout"]} & set(apps.IMPORT_WIDGETS)
            if placed:
                assert (n, tid) == (0, "documents"), (app_["name"], tid)


def test_wizard_widget_ids_exist_in_the_import_wizard_widgets_json():
    """Placed ids match what the import-wizard backend's widgets.json serves."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    assert set(apps.IMPORT_WIDGETS) <= set(served)
    assert set(REAL_IDS[apps.IMPORT]) == set(served)
    for wid in apps.IMPORT_WIDGETS:
        assert apps.REAL[wid].backend == apps.IMPORT
    # Every widget placed from this backend matches its served size (#1495).
    for wid in (w for w, r in apps.REAL.items() if r.backend == apps.IMPORT):
        assert wid in served, wid
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        served_params = {p["paramName"] for p in served[wid]["params"]}
        for marker in apps.REAL[wid].params:
            name = apps.REAL_PARAM_GROUPS.get(marker, (None, None, marker))[2]
            assert name in served_params, (wid, name)
    # The preview stays hidden from the AI sidebar (#1488).
    assert served["import_preview"]["disableRetrievalForCopilot"] is True
    # The separate one-tab "Document Import" app is gone.
    assert import_widgets.apps_manifest() == []


def test_owner_config_widgets_are_real_and_follow_the_header(client):
    """#1493 (AC-02): the six Profiles & Models / sleeves views are real."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    assert not set(apps.CONFIG_WIDGETS) & set(REGISTRY)  # no mock left here
    pm = client.get("/apps.json").json()[2]
    layout = _layout(pm)
    groups = {g.get("paramName"): g for g in pm["groups"]}
    for wid in apps.CONFIG_WIDGETS:
        assert apps.REAL[wid].backend == apps.IMPORT and wid in layout
        assert "MOCK" not in served[wid]["name"]
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        names = {p["paramName"] for p in served[wid]["params"]}
        for param in ("household_id", "as_of", "group_by"):
            assert param in names and wid in groups[param]["widgetIds"], (wid, param)


def test_networth_widgets_are_real_and_follow_the_header(client):
    """#1496 (AC-05): Household KPIs and Net Worth Trend are real."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    advisor = client.get("/apps.json").json()[0]
    layout = _layout(advisor)
    groups = {g.get("paramName"): g for g in advisor["groups"]}
    for wid in ("adv_ov_kpis", "adv_ov_networth"):
        assert wid not in REGISTRY  # no mock left
        assert apps.REAL[wid].backend == apps.IMPORT and wid in layout
        assert "MOCK" not in served[wid]["name"]
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        names = {p["paramName"] for p in served[wid]["params"]}
        for param in ("household_id", "account_scope", "as_of"):
            assert param in names and wid in groups[param]["widgetIds"], (wid, param)


def test_rollup_widgets_are_real_and_follow_the_header(client):
    """#1500 (AC-09): the seven bucket rollup views are real."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    assert not set(apps.ROLLUP_WIDGETS) & set(REGISTRY)  # no mock left here
    pm = client.get("/apps.json").json()[2]
    layout = _layout(pm)
    groups = {g.get("paramName"): g for g in pm["groups"]}
    for wid in apps.ROLLUP_WIDGETS:
        assert apps.REAL[wid].backend == apps.IMPORT and wid in layout
        assert "MOCK" not in served[wid]["name"]
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        names = {p["paramName"] for p in served[wid]["params"]}
        for param in ("household_id", "account_scope", "as_of", "group_by"):
            assert param in names and wid in groups[param]["widgetIds"], (wid, param)


def test_drift_widgets_are_real_and_follow_the_header(client):
    """#1501 (AC-10): allocation, drift and asset location are real."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    assert not set(apps.DRIFT_WIDGETS) & set(REGISTRY)  # no mock left here
    layouts = [_layout(a) for a in client.get("/apps.json").json()]
    groups = [
        {g.get("paramName"): g for g in a["groups"]}
        for a in client.get("/apps.json").json()
    ]
    for wid in apps.DRIFT_WIDGETS:
        assert apps.REAL[wid].backend == apps.IMPORT
        assert "MOCK" not in served[wid]["name"]
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        names = {p["paramName"] for p in served[wid]["params"]}
        assert set(apps.REAL[wid].params) <= names, wid
        (n,) = [i for i, layout in enumerate(layouts) if wid in layout]
        for param in apps.REAL[wid].params:
            assert wid in groups[n][param]["widgetIds"], (wid, param)


def test_rebalance_widgets_are_real_preview_only_and_follow_the_header(client):
    """#1507 (AC-16): rebalancing proposal and next actions are real."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    assert not set(apps.REBALANCE_WIDGETS) & set(REGISTRY)  # no mock left here
    assert not set(apps.REBALANCE_WIDGETS) & apps.ORDER_WIDGETS
    pm = client.get("/apps.json").json()[2]
    groups = {g.get("paramName"): g for g in pm["groups"]}
    for wid in apps.REBALANCE_WIDGETS:
        assert apps.REAL[wid].backend == apps.IMPORT and wid in _layout(pm)
        assert "MOCK" not in served[wid]["name"]
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        names = {p["paramName"] for p in served[wid]["params"]}
        assert set(apps.REAL[wid].params) <= names, wid
        for param in apps.REAL[wid].params:
            assert wid in groups[param]["widgetIds"], (wid, param)
    assert "preview only" in served["pm_al_rebal"]["name"].lower()


def test_risk_widgets_are_real_and_follow_the_header(client):
    """#1503 (AC-12): correlation and drawdown on real holdings are real."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    assert not set(apps.RISK_WIDGETS) & set(REGISTRY)  # no mock left here
    layouts = [_layout(a) for a in client.get("/apps.json").json()]
    groups = [
        {g.get("paramName"): g for g in a["groups"]}
        for a in client.get("/apps.json").json()
    ]
    for wid in apps.RISK_WIDGETS:
        assert apps.REAL[wid].backend == apps.IMPORT
        assert "MOCK" not in served[wid]["name"]
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        names = {p["paramName"] for p in served[wid]["params"]}
        assert set(apps.REAL[wid].params) <= names, wid
        (n,) = [i for i, layout in enumerate(layouts) if wid in layout]
        for param in apps.REAL[wid].params:
            assert wid in groups[n][param]["widgetIds"], (wid, param)


def test_agent_never_requests_the_import_preview():
    ctx = {
        "primary_widgets": [],
        "widgets_in_view": [
            {"widget_id": wid, "uuid": f"u-{wid}", "origin": "Document Import"}
            for wid in apps.IMPORT_WIDGETS
        ],
    }
    requested = {w["widget_id"] for w in agent._targets(ctx)}  # noqa: SLF001
    assert "import_preview" not in requested
    assert {"import_wizard", "import_history"} <= requested


def test_agent_explicit_selection_limits_the_data_it_requests():
    """A widget added to the chat is the only one whose data is fetched.

    Without a selection the agent reads the tab's widgets; with one, the
    other widgets on the tab (possibly real account data) stay out of the
    model's context (found while verifying the live agent, #1489).
    """
    mock = {
        "widget_id": "pm_tx_kpis",
        "uuid": "u-mock",
        "origin": "Advisor Demo (synthetic)",
    }
    real = {
        "widget_id": "pi_cost_basis",
        "uuid": "u-real",
        "origin": "Portfolio Intelligence",
    }
    selected = {"primary_widgets": [mock], "widgets_in_view": [mock, real]}
    assert [w["uuid"] for w in agent._targets(selected)] == ["u-mock"]  # noqa: SLF001
    tab_only = {"primary_widgets": [], "widgets_in_view": [mock, real]}
    assert [w["uuid"] for w in agent._targets(tab_only)] == [  # noqa: SLF001
        "u-mock",
        "u-real",
    ]


def test_agent_metadata_log_line_reaches_the_container_log():
    """The per-call ``advisor_llm`` line (model, status, tokens) is INFO (#1489)."""
    import logging  # pylint: disable=import-outside-toplevel

    from advisor_demo import (
        app as app_module,
    )  # pylint: disable=import-outside-toplevel

    log = logging.getLogger("advisor_demo.llm")
    assert log.isEnabledFor(logging.INFO)
    package = logging.getLogger("advisor_demo")
    before = len(package.handlers)
    app_module._configure_logging()  # noqa: SLF001  # idempotent
    assert len(package.handlers) == before >= 1


def test_tax_widgets_are_real_and_follow_the_header(client):
    """#1506 (AC-15): gains budget and harvest candidates are real."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    pm = client.get("/apps.json").json()[2]
    layout = _layout(pm)
    groups = {g.get("paramName"): g for g in pm["groups"]}
    for wid in ("pm_tx_kpis", "pm_tx_tlh"):
        assert wid not in REGISTRY  # no mock left
        assert apps.REAL[wid].backend == apps.IMPORT and wid in layout
        assert "MOCK" not in served[wid]["name"]
        for param in ("owner", "account", "snapshot_date", "household_id"):
            assert param in {p["paramName"] for p in served[wid]["params"]}
        for param in ("household_id", "group_by"):
            assert wid in groups[param]["widgetIds"], (wid, param)


def test_intake_register_widgets_are_real_and_match_their_backend():
    """AC-07 (#1498): the intake widgets are served by the import wizard."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    assert set(apps.INTAKE_WIDGETS) <= set(served)
    for wid in apps.INTAKE_WIDGETS:
        assert apps.REAL[wid].backend == apps.IMPORT
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        assert not served[wid]["name"].startswith("MOCK"), wid
    assert "adv_doc_duplicates" not in apps.placed_ids()
    assert "adv_doc_duplicates" not in apps.REAL


def test_report_list_and_manifest_are_real_and_match_their_backend():
    """AC-25 part a (#1516): list and manifest real; preview and approvals MOCK."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    for wid in ("adv_rep_list", "adv_rep_manifest"):
        assert wid not in REGISTRY, wid
        assert apps.REAL[wid].backend == apps.IMPORT
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        assert not served[wid]["name"].startswith("MOCK"), wid
        assert wid in apps.placed_ids()
    for wid in ("adv_rep_preview", "adv_rep_approvals"):
        assert wid in REGISTRY and wid not in apps.REAL, wid



def test_goal_widgets_are_real_and_follow_the_header(client):
    """#1504 (AC-13): goals, progress and projections are real (not advice)."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    assert not set(apps.GOAL_WIDGETS) & set(REGISTRY)  # no mock left here
    layouts = [_layout(a) for a in client.get("/apps.json").json()]
    groups = [
        {g.get("paramName"): g for g in a["groups"]}
        for a in client.get("/apps.json").json()
    ]
    for wid in apps.GOAL_WIDGETS:
        assert apps.REAL[wid].backend == apps.IMPORT
        assert "MOCK" not in served[wid]["name"]
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        names = {p["paramName"] for p in served[wid]["params"]}
        assert set(apps.REAL[wid].params) <= names, wid
        (n,) = [i for i, layout in enumerate(layouts) if wid in layout]
        for param in apps.REAL[wid].params:
            assert wid in groups[n][param]["widgetIds"], (wid, param)



def test_tax_year_widgets_are_real_and_follow_the_header(client):
    """#1505 (AC-14): the six Tax & Retirement tax-year views are real."""
    sys.path.insert(0, str(IMPORT_WIZARD_PKG))
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard import widgets as import_widgets

    served = import_widgets.widgets_manifest()
    pfa = client.get("/apps.json").json()[0]
    layout = _layout(pfa)
    groups = {g.get("paramName"): g for g in pfa["groups"]}
    for wid in apps.TAX_YEAR_WIDGETS:
        assert wid not in REGISTRY  # no mock left
        assert apps.REAL[wid].backend == apps.IMPORT and wid in layout
        assert "MOCK" not in served[wid]["name"]
        grid = served[wid]["gridData"]
        assert (apps.REAL[wid].w, apps.REAL[wid].h) == (grid["w"], grid["h"]), wid
        for param in ("owner", "account", "snapshot_date", "household_id"):
            assert param in {p["paramName"] for p in served[wid]["params"]}
        assert wid in groups["household_id"]["widgetIds"], wid


def test_market_overview_and_regime_are_real_1508(client, manifest):
    """AC-17 (#1508): sector heat, breadth and regime come from OpenBB Platform."""
    heat = "fmp_cached_sector_performance_snapshot_fmp_cached_obb"
    breadth = "fmp_cached_market_breadth_custom_obb"
    regime = "regime_history_fmp_cached_obb"
    for wid in ("ti_mkt_heat", "ti_mkt_breadth", "ti_mkt_regime", "bt_regime"):
        assert wid not in manifest and wid not in REGISTRY, wid
    trading = client.get("/apps.json").json()[1]
    market = [i["i"] for i in trading["tabs"]["ti-market"]["layout"]]
    assert {heat, breadth, regime} <= set(market)
    backtest = [i["i"] for i in trading["tabs"]["ti-backtest"]["layout"]]
    assert regime in backtest
    assert regime in REAL_IDS["OpenBB Platform"]
    assert "regime_detect_fmp_cached_obb" in REAL_IDS["OpenBB Platform"]
    # Breadth and regime follow the header's as-of; the heat map keeps its own date.
    (as_of,) = [g for g in trading["groups"] if g.get("paramName") == "as_of"]
    assert {breadth, regime} <= set(as_of["widgetIds"])
    assert heat not in as_of["widgetIds"] and heat in apps.UNMAPPED_REAL
