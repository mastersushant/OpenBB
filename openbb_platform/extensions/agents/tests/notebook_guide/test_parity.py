"""Numeric and artifact parity at the MCP story-tool layer (#230).

The same synthetic inputs go through the real ``story_adapters`` tools and the
results must equal the reference numbers frozen in the scenario fixtures
(hand-computed, rechecked independently in ``test_fixture_oracles``). Plain
arithmetic written in this file gives a second reference for artifacts. No
provider, network, or database is involved.
"""

# pylint: disable=redefined-outer-name

import csv
import hashlib
import io
import socket
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openbb_mcp_server.story_adapters import paper
from openbb_mcp_server.story_adapters.artifacts import compose_story_artifacts_app
from openbb_mcp_server.story_adapters.attribution import compose_attribution_app
from openbb_mcp_server.story_adapters.registry import compose_story_registry_app
from openpyxl import load_workbook

MANIFESTS = (
    Path(__file__).resolve().parents[2] / "openbb_agents" / "notebook_guide" / "stories"
)
ANALYTICS = "/api/v1/story/analytics"
ABS = 1e-12
LOOPBACK = {"127.0.0.1", "::1"}


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    """Override the package guard: allow only loopback.

    FastAPI's TestClient builds an in-process event loop, and on Windows that
    opens a loopback socket pair. Any non-loopback connection still fails.
    """
    real_connect = socket.socket.connect

    def guarded(sock, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if host not in LOOPBACK:
            raise AssertionError("parity tests must not open network connections")
        return real_connect(sock, address, *args, **kwargs)

    def deny(*_args, **_kwargs):
        raise AssertionError("parity tests must not open network connections")

    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)


def _weighted_return_via_brinson(weights: dict[str, float], returns: dict[str, float]):
    """Run the Brinson tool with benchmark weights equal and benchmark return 0.

    With w_p == w_b and r_b == 0 every selection term is w * r and allocation
    is zero, so the active return is exactly the weighted return.
    """
    client = TestClient(compose_attribution_app(FastAPI()))
    groups = [
        {"group": name, "w_p": w, "w_b": w, "r_p": returns[name], "r_b": 0.0}
        for name, w in weights.items()
    ]
    response = client.post(f"{ANALYTICS}/brinson", json={"groups": groups})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "scenario_id", ["two_asset_equal_weight", "three_asset_weighted_return"]
)
def test_brinson_tool_reproduces_weighted_return(scenario_factory, scenario_id):
    """The tool's active return equals the notebook's weighted return."""
    scenario = scenario_factory(scenario_id)
    body = _weighted_return_via_brinson(scenario.weights, scenario.returns)
    expected = scenario.expected["weighted_return"]
    assert body["active_return"] == pytest.approx(expected, abs=ABS)
    assert body["selection"] == pytest.approx(expected, abs=ABS)
    assert body["allocation"] == pytest.approx(0.0, abs=ABS)
    assert body["interaction"] == pytest.approx(0.0, abs=ABS)


def test_brinson_tool_reproduces_the_ten_asset_basket(scenario_factory):
    """Ten equal weights over identical closes give the basket return."""
    scenario = scenario_factory("synthetic_universe")
    returns = {a: c[-1] / c[0] - 1 for a, c in scenario.close.items()}
    for value in returns.values():
        assert value == pytest.approx(scenario.expected["asset_total_return"])
    body = _weighted_return_via_brinson(scenario.basket_weights, returns)
    assert body["active_return"] == pytest.approx(
        scenario.expected["basket_total_return"], abs=ABS
    )


def test_brinson_effects_sum_to_the_active_return():
    """Effects add up, and match a separate hand-computed split."""
    groups = [
        {"group": "Tech", "w_p": 0.6, "w_b": 0.5, "r_p": 0.10, "r_b": 0.08},
        {"group": "Bonds", "w_p": 0.4, "w_b": 0.5, "r_p": 0.02, "r_b": 0.03},
    ]
    client = TestClient(compose_attribution_app(FastAPI()))
    body = client.post(f"{ANALYTICS}/brinson", json={"groups": groups}).json()
    r_b = sum(g["w_b"] * g["r_b"] for g in groups)
    r_p = sum(g["w_p"] * g["r_p"] for g in groups)
    alloc = sum((g["w_p"] - g["w_b"]) * (g["r_b"] - r_b) for g in groups)
    select = sum(g["w_b"] * (g["r_p"] - g["r_b"]) for g in groups)
    inter = sum((g["w_p"] - g["w_b"]) * (g["r_p"] - g["r_b"]) for g in groups)
    assert body["active_return"] == pytest.approx(r_p - r_b, abs=ABS)
    assert body["allocation"] == pytest.approx(alloc, abs=ABS)
    assert body["selection"] == pytest.approx(select, abs=ABS)
    assert body["interaction"] == pytest.approx(inter, abs=ABS)
    assert body["active_return"] == pytest.approx(
        body["allocation"] + body["selection"] + body["interaction"], abs=ABS
    )


def test_whatif_tool_matches_hhi_by_hand():
    """Equal-weight ten-name basket has HHI 0.1 and effective N of 10."""
    names = [f"S{i}" for i in range(10)]
    request = {
        "basket": [{"symbol": n, "weight": 0.1} for n in names],
        "prices": {n: 100.0 for n in names},
        "trades": [],
    }
    client = TestClient(compose_attribution_app(FastAPI()))
    body = client.post(f"{ANALYTICS}/whatif_diff", json=request).json()
    assert body["hhi_before"] == pytest.approx(sum(0.1**2 for _ in names), abs=ABS)
    assert body["effective_n_before"] == pytest.approx(10.0, abs=1e-9)
    assert body["verdict"] == "unchanged"


@pytest.fixture
def paper_engine(tmp_path):
    """Yield a real TechTrade paper engine in a temp database."""
    pytest.importorskip("openbb_techtrade")
    engine = paper._techtrade_engine(  # pylint: disable=protected-access
        tmp_path / "paper.sqlite", Decimal("10000.00")
    )
    yield engine
    engine.close()


def _order(engine, side: str, quantity: int, plan_id: str) -> str:
    result = paper.run_action(
        engine,
        "submit_batch",
        {
            "plan_id": plan_id,
            "verdict_gate_pass": True,
            "tickets": [{"symbol": "AAA", "action": side, "quantity": str(quantity)}],
        },
    )
    return result["order_ids"][0]


def test_paper_tool_reproduces_cash_conservation(scenario_factory, paper_engine):
    """Fills through the MCP paper actions land on the fixture's account."""
    scenario = scenario_factory("paper_cash_conservation")
    for number, fill in enumerate(scenario.fills):
        side = "Buy" if fill["side"] == "buy" else "Sell"
        order_id = _order(paper_engine, side, fill["quantity"], f"plan-{number}")
        moment = datetime(2024, 1, 17, 14, 30 + number, tzinfo=timezone.utc)
        paper.run_action(
            paper_engine,
            "record_fill",
            {
                "order_id": order_id,
                "price": fill["price"],
                "filled_qty": str(fill["quantity"]),
                "at": moment.isoformat().replace("+00:00", "Z"),
                "commission": fill["fee"],
            },
        )
    state = paper.engine_state(paper_engine)
    expected = scenario.expected
    cash = Decimal(state["account"]["cash"])
    assert cash == Decimal(expected["cash"])
    assert Decimal(state["account"]["realized_pl"]) == Decimal(expected["realized_pnl"])
    (position,) = state["positions"]
    assert Decimal(position["quantity"]) == Decimal(expected["position_quantity"])
    fees = sum(Decimal(f["commission"]) for f in state["fills"])
    assert fees == Decimal(expected["fees"])
    equity = cash + Decimal(position["quantity"]) * Decimal(scenario.mark_price)
    assert equity == Decimal(expected["equity"])
    # The identity the fixture states independently of the engine.
    assert equity == (
        Decimal(scenario.starting_cash)
        + Decimal(expected["realized_pnl"])
        + Decimal(expected["unrealized_pnl"])
        - Decimal(expected["fees"])
    )


@pytest.fixture
def artifact_client(tmp_path):
    """Return registry plus artifact routes over temp storage."""
    store = tmp_path / "runs.sqlite"
    root = tmp_path / "artifacts"
    app = compose_story_registry_app(
        FastAPI(), principal="alice", manifest_dir=MANIFESTS, store_path=store
    )
    app = compose_story_artifacts_app(
        app, principal="alice", store_path=store, artifact_root=root
    )
    client = TestClient(app)
    response = client.post("/api/v1/story/runs", json={"story_id": "portfolio/03"})
    assert response.status_code == 200, response.text
    return client, root, response.json()["run_id"]


def test_table_artifact_bytes_match_the_reference_csv(
    scenario_factory, artifact_client
):
    """The weights table artifact is byte-identical to an independent render."""
    client, root, run_id = artifact_client
    scenario = scenario_factory("three_asset_weighted_return")
    rows = [
        [name, scenario.weights[name], scenario.returns[name]]
        for name in scenario.weights
    ]
    body = {
        "name": "weights",
        "format": "csv",
        "table": {"columns": ["asset", "weight", "return"], "rows": rows},
    }
    response = client.post(f"/api/v1/story/runs/{run_id}/artifacts/table", json=body)
    assert response.status_code == 200, response.text
    ref = response.json()["ref"]

    reference = io.StringIO(newline="")
    writer = csv.writer(reference, lineterminator="\n")
    writer.writerow(["asset", "weight", "return"])
    writer.writerows(rows)
    expected = reference.getvalue().encode()

    (path,) = list(root.rglob(f"{ref['artifact_id']}.*"))
    data = path.read_bytes()
    assert data == expected
    assert ref["sha256"] == hashlib.sha256(expected).hexdigest()
    assert ref["size_bytes"] == len(expected)

    # The weighted return recomputed from the stored artifact matches the fixture.
    parsed = list(csv.DictReader(io.StringIO(data.decode())))
    weighted = sum(float(r["weight"]) * float(r["return"]) for r in parsed)
    assert weighted == pytest.approx(scenario.expected["weighted_return"], abs=ABS)


def test_workbook_artifact_cells_match_the_reference(scenario_factory, artifact_client):
    """Workbook cells equal the fixture's paper-account numbers."""
    client, root, run_id = artifact_client
    expected = scenario_factory("paper_cash_conservation").expected
    metrics = ["cash", "realized_pnl", "unrealized_pnl", "fees", "equity"]
    rows = [[m, expected[m]] for m in metrics]
    body = {
        "name": "account",
        "sheets": [{"name": "Summary", "columns": ["metric", "value"], "rows": rows}],
    }
    response = client.post(f"/api/v1/story/runs/{run_id}/artifacts/workbook", json=body)
    assert response.status_code == 200, response.text
    ref = response.json()["ref"]
    (path,) = list(root.rglob(f"{ref['artifact_id']}.*"))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == ref["sha256"]
    sheet = load_workbook(path)["Summary"]
    cells = {r[0].value: r[1].value for r in sheet.iter_rows(min_row=2)}
    assert set(cells) == set(metrics)
    for metric in metrics:
        assert Decimal(str(cells[metric])) == Decimal(expected[metric])
