"""Tests for the PM bucket rollup engine and widgets (#1500, AC-09).

Synthetic fixtures only. The publish target is an isolated SQLite sandbox
under ``tmp_path``; nothing here touches MySQL (the package conftest also
installs the DB guard).
"""

# ruff: noqa: D103
# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from portfolio_utils.import_wizard import config_store, owner_config
from portfolio_utils.import_wizard.app import create_app
from portfolio_utils.import_wizard.publish import SqlTarget, sandbox_target
from portfolio_utils.import_wizard.service import Wizard
from portfolio_utils.import_wizard.store import EvidenceStore
from portfolio_utils.import_wizard.widgets import widgets_manifest
from portfolio_utils.pm import rollup
from portfolio_utils.pm.rollup import (
    UNASSIGNED,
    Inputs,
    Position,
    build,
    compute,
    mask_label,
    match_account,
)
from portfolio_utils.pm.widgets import ROLLUP_WIDGETS, VIEWS, _sunburst, render

TOKEN = "synthetic-test-token"  # noqa: S105  # nosec B105
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SNAPSHOT = "2026-06-30"
AS_OF = "2026-07-01"
HOUSEHOLD = "synthetic-household"

BROKERAGE, ROTH, CHECKING = (
    "Brokerage ****0001",
    "Roth IRA ****0003",
    "Checking ****0002",
)
# (account as stored by the importer, symbol, quantity, current value)
POSITIONS = [
    ("Brokerage (****0001)", "VTI", 10, 1000.0),
    ("Brokerage (****0001)", "VXUS", 10, 500.0),
    ("Brokerage (****0001)", "BND", 10, 400.0),
    ("Brokerage (****0001)", "NVDA", 1, 300.0),
    ("Brokerage (****0001)", "JNJ", 1, 200.0),
    ("Roth IRA (****0003)", "SCHD", 10, 600.0),
    ("Roth IRA (****0003)", "VTI", 2, 250.0),
    ("Roth IRA (****0003)", "BND", 2, 150.0),
    ("Old plan (****0009)", "XOM", 1, 100.0),  # unregistered, unmapped
    ("Old plan (****0009)", "JPM", 1, 50.0),  # unregistered, unmapped
]
TOTAL = 3550.0
EXPECTED = {
    "goal": {
        "Retirement": 2150.0,
        "Growth": 300.0,
        "Income": 800.0,
        "Near-term goals": 150.0,
        UNASSIGNED: 150.0,
    },
    "sleeve": {
        "Core equity": 1750.0,
        "Core bonds": 550.0,
        "Satellite": 300.0,
        "Dividend": 800.0,
        UNASSIGNED: 150.0,
    },
    "account": {"taxable": 2400.0, "tax_free": 1000.0, UNASSIGNED: 150.0},
    "tag": {"core": 2300.0, "satellite": 300.0, "income": 800.0, UNASSIGNED: 150.0},
}


def _item(kind: str, payload: dict) -> dict:
    return {
        "kind": kind,
        "key": owner_config.item_key(kind, payload),
        "schema_version": owner_config.SCHEMA_VERSION,
        "payload": payload,
    }


def _map(symbol, goal, sleeve, tag, account=None) -> dict:
    out = {"symbol": symbol, "goal": goal, "sleeve": sleeve, "tag": tag}
    if account:
        out["account"] = account
    return out


HOLDING_MAP = [
    _map("VTI", "Retirement", "Core equity", "core"),
    _map("VXUS", "Retirement", "Core equity", "core"),
    _map("BND", "Retirement", "Core bonds", "core"),
    _map("NVDA", "Growth", "Satellite", "satellite"),
    _map("JNJ", "Income", "Dividend", "income"),
    _map("SCHD", "Income", "Dividend", "income"),
    # More specific than the generic BND entry: Roth BND funds near-term goals.
    _map("BND", "Near-term goals", "Core bonds", "core", ROTH),
]


def config_items(holding_map: list[dict] | None = None) -> list[dict]:
    roles = [{"role": r} for r in ("Owner", "Spouse", "Joint")]
    accounts = [
        {
            "label": BROKERAGE,
            "institution": "fidelity",
            "type": "brokerage",
            "tax_type": "taxable",
            "owner_role": "Owner",
            "cadence_days": 30,
        },
        {
            "label": ROTH,
            "institution": "fidelity",
            "type": "retirement",
            "tax_type": "tax_free",
            "owner_role": "Spouse",
            "cadence_days": 30,
        },
        {
            "label": CHECKING,
            "institution": "bofa",
            "type": "checking",
            "tax_type": "taxable",
            "owner_role": "Joint",
            "cadence_days": 7,
        },
    ]
    goals = [{"name": g} for g in ("Retirement", "Growth", "Income", "Near-term goals")]
    sleeves = [
        {"name": s} for s in ("Core equity", "Core bonds", "Satellite", "Dividend")
    ]
    return (
        [_item("member_role", r) for r in roles]
        + [_item("account", a) for a in accounts]
        + [_item("goal", g) for g in goals]
        + [_item("sleeve", s) for s in sleeves]
        + [_item("holding_map", m) for m in (holding_map or HOLDING_MAP)]
    )


def bank_items(cash: list[dict], *labels: str) -> list[dict]:
    """Return the configuration with extra checking accounts and CASH entries."""
    extra = [
        _item(
            "account",
            {
                "label": label,
                "institution": "bofa",
                "type": "checking",
                "tax_type": "taxable",
                "owner_role": "Joint",
                "cadence_days": 7,
            },
        )
        for label in labels
    ]
    return config_items(HOLDING_MAP + cash) + extra


def publish(target, *, as_of="2026-01-01", receipt="r1", review=365, items=None):
    kinds = ["member_role", "account", "goal", "sleeve", "holding_map"]
    kinds += sorted({i["kind"] for i in items or []} - set(kinds))
    config_store.publish_config(
        target,
        household=HOUSEHOLD,
        as_of=as_of,
        review_every_days=review,
        covered=kinds,
        new_items=items or config_items(),
        receipt_id=receipt,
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


def add_bank(target, account: str, balance: str | None, posted: str) -> None:
    conn = target.connect()
    conn.execute(
        "INSERT INTO bank_transactions (institution, account_type, account_name, "
        "posted_date, amount, running_balance, txn_fingerprint, source_file_sha256, "
        "source_line, import_receipt_id, importer, importer_version) "
        "VALUES ('bofa', 'checking', ?, ?, '1.00', ?, ?, 'x', 1, 'r', 'i', '1')",
        (account, posted, balance, f"fp-{posted}-{balance}"),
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


def sums(result) -> dict[str, float | None]:
    return {g.name: g.value for g in result.all_groups()}


# -- acceptance: 10 holdings, 8 mapped -------------------------------------------
@pytest.mark.parametrize("group_by", ["goal", "sleeve", "account", "tag"])
def test_ten_holdings_eight_mapped_per_pivot_sums(loaded, group_by) -> None:
    result = compute(loaded, group_by=group_by, as_of=AS_OF)
    assert len(result.holdings) == 10
    assert sum(h.mapped for h in result.holdings) == 8
    assert sums(result) == EXPECTED[group_by]
    assert result.total_value == TOTAL
    assert result.unassigned is not None and result.unassigned.holdings == 2
    assert result.unassigned.symbols == ["JPM", "XOM"]
    assert {h.symbol for h in result.unmapped} == {"JPM", "XOM"}
    assert sum(g.weight for g in result.all_groups()) == pytest.approx(1.0)
    assert result.status == "ok" and result.config_version == 1
    assert result.positions_as_of == SNAPSHOT


def test_switching_group_by_changes_groups_and_keeps_the_total(loaded) -> None:
    by_goal = compute(loaded, group_by="goal", as_of=AS_OF)
    by_tag = by_goal.pivot("tag")
    assert {g.name for g in by_goal.groups} != {g.name for g in by_tag.groups}
    assert sums(by_tag) == EXPECTED["tag"]
    totals = {sum(v for v in sums(by_goal.pivot(d)).values()) for d in EXPECTED}
    assert totals == {TOTAL}


def test_groups_are_largest_first_and_unassigned_is_separate(loaded) -> None:
    result = compute(loaded, group_by="goal", as_of=AS_OF)
    assert [g.name for g in result.groups][:2] == ["Retirement", "Income"]
    assert UNASSIGNED not in {g.name for g in result.groups}
    assert result.all_groups()[-1].name == UNASSIGNED


# -- matching ---------------------------------------------------------------------
def test_account_specific_map_entry_wins_over_the_generic_one(loaded) -> None:
    result = compute(loaded, group_by="goal", as_of=AS_OF)
    bnd = {h.account: h.goal for h in result.holdings if h.symbol == "BND"}
    assert bnd == {
        "Brokerage (****0001)": "Retirement",
        "Roth IRA (****0003)": "Near-term goals",
    }


def test_match_account_requires_positive_evidence() -> None:
    accounts = [{"label": BROKERAGE}, {"label": ROTH}, {"label": "Joint savings"}]
    assert match_account("Individual (****0001)", accounts)["label"] == BROKERAGE
    assert match_account("Individual (****0004)", accounts) is None
    assert match_account("Joint savings", accounts)["label"] == "Joint savings"
    # Whole words, never substrings.
    assert match_account("Joint savings plus", accounts) is None
    assert match_account("Joint", accounts) is None
    twins = [{"label": "Brokerage ****0001"}, {"label": "Trust ****0001"}]
    assert match_account("Trust (****0001)", twins)["label"] == "Trust ****0001"
    assert match_account("Other (****0001)", twins) is None  # ambiguous: no guess


@pytest.mark.parametrize(
    "raw,masked",
    [
        ("Joint 4111-1111-1111-1111", "Joint ****1111"),
        ("Acct 1234 5678", "Acct ****5678"),
        ("Plan 1.234.567", "Plan ****4567"),
        ("Brokerage ****12345678", "Brokerage ****5678"),
        ("Brokerage ****0001", "Brokerage ****0001"),
        ("College 2035", "College 2035"),
    ],
)
def test_mask_label_counts_every_digit(raw, masked) -> None:
    assert mask_label(raw) == masked


def test_long_account_numbers_never_leave_the_module(target) -> None:
    publish(target)
    add_positions(target, [("Joint 1234-5678-9012", "VTI", 1, 10.0)])
    doc = render(target, "rollup", {"as_of": AS_OF})
    text = str(doc) + str(render(target, "holdings_by_bucket", {"as_of": AS_OF}))
    assert "Joint ****9012" in text and "1234" not in text and "5678" not in text


# -- unknown, zero, stale, unavailable --------------------------------------------
def test_unparsed_value_is_unknown_not_zero(target) -> None:
    publish(target)
    add_positions(
        target,
        [
            ("Brokerage (****0001)", "VTI", 10, 0.0),  # read as 0: unknown
            ("Brokerage (****0001)", "NVDA", 0, 0.0),  # a real zero
            ("Brokerage (****0001)", "VXUS", 1, 100.0),
        ],
    )
    result = compute(target, group_by="goal", as_of=AS_OF)
    vti = next(h for h in result.holdings if h.symbol == "VTI")
    nvda = next(h for h in result.holdings if h.symbol == "NVDA")
    assert vti.value is None and vti.status == "unknown"
    assert nvda.value == 0.0 and nvda.status == "ok"
    retirement = result.group("Retirement")
    assert retirement.value == 100.0 and retirement.unknown_values == 1
    assert retirement.status == "unknown" and result.status == "unknown"
    assert result.total_value == 100.0


def test_all_unknown_group_has_no_value(target) -> None:
    publish(target)
    add_positions(target, [("Brokerage (****0001)", "VTI", 10, 0.0)])
    result = compute(target, group_by="goal", as_of=AS_OF)
    (group,) = result.groups
    assert group.value is None and group.weight is None
    assert result.total_value is None


def test_no_config_in_force_puts_everything_in_unassigned(target) -> None:
    publish(target, as_of="2027-01-01")
    add_positions(target)
    result = compute(target, group_by="goal", as_of=AS_OF)
    assert result.config_status == "unknown" and result.status == "unknown"
    assert result.groups == [] and result.unassigned.holdings == 10
    assert result.unassigned.value == TOTAL


def test_no_positions_at_that_date_is_unknown(loaded) -> None:
    result = compute(loaded, group_by="goal", as_of="2026-06-29")
    assert result.status == "unknown" and result.total_value is None
    assert result.holdings == [] and result.positions_as_of is None
    (row,) = render(loaded, "buckets", {"as_of": "2026-06-29"})
    assert row["value"] is None and row["status"] == "unknown"


def test_snapshot_of_a_datetime_column_is_found_on_its_day(target) -> None:
    publish(target)
    add_positions(target, POSITIONS[:1], snapshot=f"{SNAPSHOT} 16:00:00")
    assert compute(target, as_of=SNAPSHOT).positions_as_of == SNAPSHOT


def test_old_positions_and_old_config_are_stale(target) -> None:
    publish(target, review=30)
    add_positions(target)
    fresh = compute(target, as_of="2026-07-15")  # positions 15 d < 30 d cadence
    assert {h.status for h in fresh.holdings if h.account.startswith("Brok")} == {"ok"}
    old = compute(target, as_of="2026-08-15")  # positions 46 d old
    brokerage = [h for h in old.holdings if h.account.startswith("Brokerage")]
    assert {h.status for h in brokerage} == {"stale"}
    assert old.config_status == "stale" and old.status == "stale"


def test_each_account_uses_its_own_latest_snapshot(target) -> None:
    items = [
        (
            _item("account", {**i["payload"], "cadence_days": 2})
            if i["kind"] == "account" and i["payload"]["label"] == ROTH
            else i
        )
        for i in config_items()
    ]
    publish(target, items=items)
    roth = [r for r in POSITIONS if r[0].startswith("Roth")]
    others = [r for r in POSITIONS if not r[0].startswith("Roth")]
    doubled = [(a, s, q, v * 2) for a, s, q, v in roth]
    add_positions(target, doubled, snapshot="2026-06-20")  # superseded
    add_positions(target, roth, snapshot="2026-06-28")  # Roth's latest
    add_positions(target, others, snapshot=SNAPSHOT)  # everyone else's latest
    add_positions(target, others, snapshot="2026-07-05")  # after as_of
    result = compute(target, as_of=AS_OF)
    assert result.total_value == TOTAL and len(result.holdings) == 10
    assert result.positions_as_of == "2026-06-28"  # the oldest account date
    by_account: dict[str, set] = {}
    for h in result.holdings:
        by_account.setdefault(h.account.split()[0], set()).add((h.as_of, h.status))
    assert by_account["Roth"] == {("2026-06-28", "stale")}  # 3 d > 2 d cadence
    assert by_account["Brokerage"] == {(SNAPSHOT, "ok")}
    assert result.status == "stale"


def test_unregistered_account_uses_the_default_stale_days(loaded) -> None:
    result = compute(loaded, as_of="2026-07-10")  # 10 d > 7 d default
    old_plan = {h.status for h in result.holdings if h.account.startswith("Old")}
    assert old_plan == {"stale"}


def test_store_unavailable(tmp_path: Path) -> None:
    def broken():
        raise OSError("down")

    result = compute(SqlTarget("sandbox", broken, "sqlite"), as_of=AS_OF)
    assert result.status == "unavailable" and result.total_value is None
    (row,) = render(SqlTarget("sandbox", broken, "sqlite"), "buckets", {})
    assert row["status"] == "unavailable" and row["value"] is None


# -- account scope ----------------------------------------------------------------
def test_account_scope_filters_registered_accounts_and_counts_the_rest(loaded) -> None:
    result = compute(loaded, group_by="goal", as_of=AS_OF, account_scope="taxable")
    assert {h.account for h in result.holdings} == {"Brokerage (****0001)"}
    assert result.out_of_scope == 5 and result.total_value == 2400.0
    assert "5 holdings outside the account scope" in result.notes
    retirement = compute(loaded, as_of=AS_OF, account_scope="retirement")
    assert result.out_of_scope + len(result.holdings) == 10
    assert {h.account for h in retirement.holdings} == {"Roth IRA (****0003)"}
    with pytest.raises(ValueError):
        compute(loaded, as_of=AS_OF, account_scope="everything")


# -- bank cash --------------------------------------------------------------------
def test_mapped_bank_cash_joins_its_bucket(target) -> None:
    cash = _map("CASH", "Near-term goals", "Core bonds", "core", CHECKING)
    publish(target, items=config_items(HOLDING_MAP + [cash]))
    add_positions(target)
    add_bank(target, "BofA checking (****0002)", "1,000.00", "2026-06-25")
    add_bank(target, "BofA checking (****0002)", "1,250.00", "2026-06-29")
    add_bank(target, "BofA checking (****0002)", "9,999.00", "2026-07-05")  # after
    add_bank(target, "BofA savings (****0005)", "5.00", "2026-06-29")  # not mapped
    result = compute(target, group_by="goal", as_of=AS_OF)
    assert result.group("Near-term goals").value == 150.0 + 1250.0
    assert result.total_value == TOTAL + 1250.0
    assert result.bank_accounts_unmapped == 1
    by_tax = result.pivot("account")
    assert by_tax.group("taxable").value == 2400.0 + 1250.0


def test_mapped_bank_cash_without_a_balance_is_unknown(target) -> None:
    cash = _map("CASH", "Near-term goals", "Core bonds", "core", CHECKING)
    publish(target, items=config_items(HOLDING_MAP + [cash]))
    add_positions(target)
    result = compute(target, group_by="goal", as_of=AS_OF)
    bank = next(h for h in result.holdings if h.source == "bank")
    assert bank.value is None and bank.status == "unknown"
    assert result.group("Near-term goals").unknown_values == 1


def test_two_cash_entries_on_one_balance_count_it_once_unassigned(target) -> None:
    first = _map("CASH", "Near-term goals", "Core bonds", "core", CHECKING)
    second = _map("CASH", "Retirement", "Core bonds", "core", "BofA Checking ****0002")
    publish(target, items=bank_items([first, second], "BofA Checking ****0002"))
    add_positions(target)
    add_bank(target, "BofA checking (****0002)", "1,250.00", "2026-06-29")
    result = compute(target, group_by="sleeve", as_of=AS_OF)
    bank = [h for h in result.holdings if h.source == "bank"]
    assert [(h.value, h.mapped) for h in bank] == [(1250.0, False)]
    assert result.total_value == TOTAL + 1250.0
    assert result.unassigned.value == 150.0 + 1250.0
    assert any("ambiguous" in n and "****0002" in n for n in result.notes)
    assert result.bank_accounts_unmapped == 0


def test_cash_entries_matching_several_balances_never_drop_value(target) -> None:
    bofa = _map("CASH", "Near-term goals", "Core bonds", "core", "BofA ****0002")
    chase = _map("CASH", "Retirement", "Core bonds", "core", "Chase ****0002")
    publish(target, items=bank_items([bofa, chase], "BofA ****0002", "Chase ****0002"))
    add_positions(target)
    add_bank(target, "BofA checking (****0002)", "1,250.00", "2026-06-29")
    add_bank(target, "Chase checking (****0002)", "300.00", "2026-06-29")
    result = compute(target, group_by="sleeve", as_of=AS_OF)
    bank = sorted((h.value, h.mapped) for h in result.holdings if h.source == "bank")
    assert bank == [(300.0, False), (1250.0, False)]
    assert result.total_value == TOTAL + 1550.0
    assert result.unassigned.value == 150.0 + 1550.0
    assert sum("ambiguous" in n for n in result.notes) == 2


def test_one_cash_entry_matching_two_balances_never_drops_value(target) -> None:
    cash = _map("CASH", "Near-term goals", "Core bonds", "core", CHECKING)
    publish(target, items=config_items(HOLDING_MAP + [cash]))
    add_positions(target)
    add_bank(target, "BofA checking (****0002)", "1,250.00", "2026-06-29")
    add_bank(target, "Chase checking (****0002)", "300.00", "2026-06-29")
    result = compute(target, group_by="goal", as_of=AS_OF)
    assert result.total_value == TOTAL + 1550.0
    assert result.group("Near-term goals").value == 150.0  # not guessed
    assert all(not h.mapped for h in result.holdings if h.source == "bank")


def test_unreadable_bank_table_without_cash_mapped_adds_no_note(
    target, monkeypatch
) -> None:
    publish(target)
    add_positions(target)

    def broken(*_args):
        raise OSError("no bank table")

    monkeypatch.setattr(rollup, "read_bank_balances", broken)
    result = compute(target, as_of=AS_OF)
    assert "bank balances unavailable" not in result.notes
    assert result.total_value == TOTAL and result.status == "ok"


def test_sunburst_ids_are_unique_and_opaque() -> None:
    account = "Retire (****1234)"
    inputs = Inputs(
        as_of=AS_OF,
        positions=[
            Position(account, "VTI", 100.0, 1, SNAPSHOT),
            Position(account, "BND", 50.0, 1, SNAPSHOT),
        ],
        positions_as_of=SNAPSHOT,
        config={
            "holding_map": [
                _map("VTI", "College 2030", "Core 2031", "core"),
                _map("BND", "College 2030", "Core 2031", "core"),
            ]
        },
    )
    trace = _sunburst(build(inputs, "goal"), {})["data"][0]
    ids = trace["ids"]
    assert len(set(ids)) == len(ids) == 4
    assert all(p == "" or p in ids for p in trace["parents"])
    assert all(i.startswith("n") and i[1:].isdigit() for i in ids)
    assert {"VTI", "BND", "College 2030"} <= set(trace["labels"])
    assert sum(trace["values"]) == 150.0


# -- reuse by AC-10 / AC-16 -------------------------------------------------------
def test_build_is_pure_and_takes_caller_inputs() -> None:
    inputs = Inputs(
        as_of=AS_OF,
        positions=[Position("Brokerage (****0001)", "VTI", 50.0, 1, SNAPSHOT)],
        positions_as_of=SNAPSHOT,
        config={
            "holding_map": [_map("VTI", "Retirement", "Core equity", "core")],
            "account": [{"label": BROKERAGE, "tax_type": "taxable"}],
        },
        config_version=3,
        config_as_of="2026-01-01",
        config_kinds=["holding_map", "account"],
    )
    result = build(inputs, "account")
    assert sums(result) == {"taxable": 50.0} and result.status == "ok"
    with pytest.raises(ValueError):
        build(inputs, "country")


# -- widgets and HTTP ---------------------------------------------------------------
@pytest.fixture
def client(tmp_path: Path, monkeypatch, loaded) -> TestClient:
    monkeypatch.setenv("IMPORT_WIZARD_TOKEN", TOKEN)
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN_FILE", raising=False)
    store = EvidenceStore(tmp_path / "evidence")
    store.ensure()
    return TestClient(create_app(Wizard(store, loaded)))


@pytest.mark.parametrize("view", VIEWS)
def test_pm_routes_are_token_gated(client: TestClient, monkeypatch, view) -> None:
    url = f"/pm/{view}"
    assert client.get(url).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(url, headers=AUTH, params={"as_of": AS_OF}).status_code == 200
    monkeypatch.delenv("IMPORT_WIZARD_TOKEN")
    assert client.get(url, headers=AUTH).status_code == 503


def test_bad_params_and_unknown_view(client: TestClient) -> None:
    assert client.get("/pm/nope", headers=AUTH).status_code == 404
    for params in ({"group_by": "country"}, {"as_of": "x"}, {"account_scope": "z"}):
        assert client.get("/pm/buckets", headers=AUTH, params=params).status_code == 422
    # The AC-02 config routes still resolve.
    assert client.get("/pm/config/models", headers=AUTH).status_code == 200


def test_bucket_list_follows_group_by_over_http(client: TestClient) -> None:
    def rows(group_by):
        params = {"as_of": AS_OF, "group_by": group_by}
        return client.get("/pm/buckets", headers=AUTH, params=params).json()

    for dim, expected in EXPECTED.items():
        got = rows(dim)
        assert {r["bucket"]: r["value"] for r in got} == expected
        assert all(r["config_version"] == 1 for r in got)
    unassigned = next(r for r in rows("goal") if r["bucket"] == UNASSIGNED)
    assert unassigned["holdings"] == 2 and unassigned["symbols"] == "JPM, XOM"


def _bands(**targets: float) -> list[dict]:
    names = {"near_term": "Near-term goals"}
    return [
        _item(
            "target_band",
            {"dimension": "goal", "bucket": names.get(k, k), "target_pct": v},
        )
        for k, v in targets.items()
    ]


def test_largest_drift_kpi_comes_from_the_drift_rows(target, tmp_path) -> None:
    # Weights: Retirement 60.56 %, Growth 8.45 %, Income 22.54 %, Near-term 4.23 %.
    # Retirement +10.56 pp is the largest out-of-band drift.
    bands = _bands(Retirement=50, Growth=10, Income=30, near_term=10)
    publish(target, items=config_items() + bands)
    add_positions(target)
    kpis = {c["label"]: c for c in render(target, "kpis", {"as_of": AS_OF})}
    assert kpis["Largest drift"]["value"] == "Retirement +10.56 pp"
    # All in band: still the largest drift (Growth -1.55 pp), never "unknown".
    other = sandbox_target(str(tmp_path / "in_band.sqlite"))
    publish(
        other,
        items=config_items() + _bands(Retirement=62, Growth=10, Income=24, near_term=4),
    )
    add_positions(other)
    kpis = {c["label"]: c for c in render(other, "kpis", {"as_of": AS_OF})}
    assert kpis["Largest drift"]["value"] == "Growth -1.55 pp"


def test_widget_outputs(client: TestClient) -> None:
    def get(view, **params):
        params.setdefault("as_of", AS_OF)
        return client.get(f"/pm/{view}", headers=AUTH, params=params).json()

    kpis = {c["label"]: c["value"] for c in get("kpis")}
    assert kpis["Managed assets"] == "3,550" and kpis["Unassigned holdings"] == 2
    # No target bands configured: no bucket has a drift yet.
    assert kpis["Largest drift"] == "unknown" == kpis["Harvestable losses"]
    sunburst = get("sunburst")["data"][0]
    assert sum(sunburst["values"]) == TOTAL and UNASSIGNED in sunburst["labels"]
    groups = get("groups", group_by="tag")["data"][0]
    assert groups["x"][-1] == UNASSIGNED and sum(groups["y"]) == pytest.approx(
        100, abs=0.05
    )
    detail = get("bucket_detail", group_by="goal")
    assert detail.startswith("### Retirement") and "2,150" in detail
    assert "XOM" in get("bucket_detail", bucket=UNASSIGNED) and "holding_map" in (
        get("bucket_detail", bucket=UNASSIGNED)
    )
    holdings = get("holdings_by_bucket", group_by="sleeve")
    assert len(holdings) == 10 and holdings[0]["symbol"] == "VTI"
    assert {r["mapped"] for r in holdings if r["bucket"] == UNASSIGNED} == {False}
    tags = {r["bucket"]: r["value"] for r in get("tags", group_by="goal")}
    assert tags == EXPECTED["tag"]
    doc = get("rollup", group_by="account")
    assert doc["config_version"] == 1 and doc["holding_count"] == 10
    assert {u["symbol"] for u in doc["unmapped"]} == {"JPM", "XOM"}


def test_manifest_serves_the_seven_rollup_widgets() -> None:
    manifest = widgets_manifest()
    ids = {
        "pm_ov_kpis",
        "pm_ov_sunburst",
        "pm_ov_groups",
        "pm_bk_list",
        "pm_bk_detail",
        "pm_bk_holdings",
        "pm_bk_tags",
    }
    assert ids == set(ROLLUP_WIDGETS) and ids <= set(manifest)
    for wid in ids:
        assert "MOCK" not in manifest[wid]["name"].upper()
        assert manifest[wid]["endpoint"].startswith("pm/")
        names = {p["paramName"] for p in manifest[wid]["params"]}
        assert {"household_id", "account_scope", "as_of", "group_by"} <= names


def test_logs_carry_counts_only(loaded, caplog) -> None:
    with caplog.at_level(logging.DEBUG, logger="portfolio_utils.pm"):
        compute(loaded, group_by="goal", as_of=AS_OF)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "10 holdings" in text
    for leak in ("3550", "1000", "****0001", "Retirement", "VTI"):
        assert leak not in text
