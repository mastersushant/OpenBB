# ruff: noqa: D103
"""The 12 fmp_cached gap routes (#1307) are classified and evidenced exactly once."""

from __future__ import annotations

from pathlib import Path

import pytest
from openbb_mcp_server.service.exposure_policy import ExposurePolicy

REPO = Path(__file__).resolve().parents[5]
ROUTES = [
    "employee_count",
    "house_trades_by_name",
    "insider_trading_latest",
    "insider_trading_reporting_name",
    "insider_trading_transaction_types",
    "press_releases_latest",
    "sec_company_search_cik",
    "sec_company_search_name",
    "sec_company_search_symbol",
    "senate_trades_by_name",
    "stock_news_latest",
]
SCOPE = "portfolio-venv-core-in-process"


@pytest.fixture(scope="module")
def policy() -> ExposurePolicy:
    return ExposurePolicy.load()


RESTRICTED = "financial_reports_xlsx"


@pytest.mark.parametrize("route", ROUTES)
def test_gap_route_has_the_same_grant_as_every_other_fmp_cached_route(policy, route):
    gap = policy.classify_operation(SCOPE, "GET", f"/api/v1/fmp_cached/{route}")
    peer = policy.classify_operation(SCOPE, "GET", "/api/v1/fmp_cached/house_latest")
    assert gap.rule_id == "fmp-cached-gap-routes"
    assert (gap.disposition, gap.access_class, gap.admitted_profiles) == (
        peer.disposition,
        peer.access_class,
        peer.admitted_profiles,
    )


def test_the_xlsx_workbook_route_is_restricted_from_every_mcp_profile(policy):
    decision = policy.classify_operation(
        SCOPE, "GET", f"/api/v1/fmp_cached/{RESTRICTED}"
    )
    assert decision.rule_id == "fmp-cached-xlsx-restricted"
    assert decision.disposition == "restricted"
    assert decision.admitted_profiles == ()
    assert decision.reason


def test_gap_family_names_implementation_and_test_files_that_exist():
    traceability = ExposurePolicy.load().document.traceability
    family = traceability.work_families[
        traceability.rule_owners["fmp-cached-gap-routes"]
    ]
    refs = list(family.source_evidence)
    assert any("/tests/" in ref for ref in refs), "needs test evidence"
    assert any("/tests/" not in ref for ref in refs), "needs implementation evidence"
    for ref in refs:
        assert (REPO / ref).is_file(), ref


def test_no_raw_store_file_is_part_of_the_evidence():
    traceability = ExposurePolicy.load().document.traceability
    family = traceability.work_families["fmp-cached-gap-fetchers"]
    assert not [ref for ref in family.source_evidence if "raw_response_store" in ref]


def test_the_existing_fmp_cached_routes_keep_their_rule(policy):
    existing = policy.classify_operation(
        SCOPE, "GET", "/api/v1/fmp_cached/house_latest"
    )
    assert existing.rule_id == "core-provider-and-compute"
