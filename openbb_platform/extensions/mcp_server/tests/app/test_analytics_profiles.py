"""Profile contracts for the 33 baseline analytical operations."""

import csv
import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest
from fastapi import FastAPI
from openbb_backtest.backtest_router import router as backtest_router
from openbb_financialtoolkit.financialtoolkit_router import (
    router as financialtoolkit_router,
)
from openbb_mcp_server.app.app import create_mcp_server
from openbb_mcp_server.models.settings import MCPSettings
from openbb_mcp_server.service.exposure_policy import ExposurePolicy
from openbb_portfolio_intel.portfolio_intel_router import (
    router as portfolio_intel_router,
)
from openbb_regime.regime_router import router as regime_router
from openbb_techtrade.techtrade_router import router as techtrade_router

_ASSETS = Path(__file__).parents[2] / "openbb_mcp_server" / "assets"
_FAMILIES = {
    "backtest": "/api/v1/backtest",
    "techtrade": "/api/v1/techtrade",
    "portfolio_intel": "/api/v1/portfolio_intel",
    "regime": "/api/v1/regime",
}
_SOURCE_IDENTITY_HASH = (
    "df989ee42b02ea532d330739bd7e616613c69aef2ef841b44d96ca2c116f71d6"
)


def _rows() -> dict[str, list[dict[str, str]]]:
    with (_ASSETS / "capability_policy_operations.csv").open(
        encoding="utf-8",
        newline="",
    ) as stream:
        catalog = list(csv.DictReader(stream))
    return {
        family: [row for row in catalog if row["path"].startswith(prefix)]
        for family, prefix in _FAMILIES.items()
    }


def test_exact_33_route_denominator_is_locked():
    """Baseline extension counts cannot shrink or silently absorb aliases."""
    rows = _rows()
    assert {family: len(items) for family, items in rows.items()} == {
        "backtest": 10,
        "techtrade": 12,
        "portfolio_intel": 10,
        "regime": 1,
    }
    identities = {
        (row["method"], row["path"]) for items in rows.values() for row in items
    }
    assert len(identities) == 33


def test_analytical_effects_are_profile_classified():
    """Writes, private state, metadata, and provider reads remain distinct."""
    policy = ExposurePolicy.load()
    rows = [row for items in _rows().values() for row in items]
    decisions = {
        row["path"]: policy.classify_operation(
            row["scope"],
            row["method"],
            row["path"],
        )
        for row in rows
    }
    assert Counter(item.disposition for item in decisions.values()) == {
        "direct": 30,
        "metadata_only": 3,
    }
    operator_writes = {
        "/api/v1/backtest/bundle/ingest",
        "/api/v1/techtrade/export",
        "/api/v1/techtrade/replay",
        "/api/v1/techtrade/tune",
    }
    for path in operator_writes:
        decision = decisions[path]
        assert decision.access_class == "filesystem_write"
        assert decision.admitted_profiles == ("portfolio-ops",)
    paper = decisions["/api/v1/portfolio_intel/paper/alerts"]
    assert paper.access_class == "private_portfolio_read"
    assert "platform-standard" not in paper.admitted_profiles
    metadata = {
        "/api/v1/backtest/about",
        "/api/v1/techtrade/about",
        "/api/v1/portfolio_intel/about",
    }
    for row in rows:
        decision = decisions[row["path"]]
        expected: tuple[str, str, tuple[str, ...]]
        if row["path"] in operator_writes:
            expected = ("direct", "filesystem_write", ("portfolio-ops",))
        elif row["path"] == "/api/v1/portfolio_intel/paper/alerts":
            expected = (
                "direct",
                "private_portfolio_read",
                ("portfolio-read", "portfolio-ops"),
            )
        elif row["path"] in metadata:
            expected = (
                "metadata_only",
                "public_metadata",
                ("platform-standard", "portfolio-read", "portfolio-ops"),
            )
        else:
            expected = (
                "direct",
                "provider_read",
                ("platform-standard", "portfolio-read", "portfolio-ops"),
            )
        assert (
            decision.disposition,
            decision.access_class,
            decision.admitted_profiles,
        ) == expected


def test_read_profiles_do_not_inherit_operator_operations():
    """Approved analytical reads stay callable without admitting write effects."""
    policy = ExposurePolicy.load()
    for path in (
        "/api/v1/backtest/bundle/ingest",
        "/api/v1/techtrade/export",
        "/api/v1/techtrade/tune",
    ):
        assert not policy.is_operation_admitted(
            "POST",
            path,
            "portfolio-read",
        )
        assert policy.is_operation_admitted("POST", path, "portfolio-ops")


def test_analytical_catalog_tools_have_unique_source_identities():
    """Approved tools retain original operation IDs without adapter aliases."""
    rows = [row for items in _rows().values() for row in items]
    tools = [row["mcp_tool"] for row in rows if row["mcp_tool"]]
    assert len(tools) == len(set(tools)) == 33


def test_source_router_surfaces_match_reviewed_denominators():
    """Original routers retain all approved operations and expose no silent aliases."""
    excluded_regime = {
        (method, route.path)
        for route in regime_router.api_router.routes
        if route.path != "/detect"
        for method in route.methods
    }
    # /history (#1508) serves the Workspace regime widget; like /about it is
    # not part of the reviewed MCP analytics denominator.
    assert excluded_regime == {("GET", "/about"), ("GET", "/history")}
    source: list[tuple[str, str, str | None]] = []
    for prefix, router in (
        ("/api/v1/backtest", backtest_router),
        ("/api/v1/techtrade", techtrade_router),
        ("/api/v1/portfolio_intel", portfolio_intel_router),
        ("/api/v1/regime", regime_router),
    ):
        for route in router.api_router.routes:
            if (
                prefix.endswith("/regime")
                and (next(iter(route.methods)), route.path) in excluded_regime
            ):
                continue
            source.extend(
                (method, f"{prefix}{route.path}", route.operation_id)
                for method in route.methods
            )
    catalog = {
        (row["method"], row["path"]) for items in _rows().values() for row in items
    }
    assert {(method, path) for method, path, _ in source} == catalog
    payload = json.dumps(sorted(source), separators=(",", ":"))
    assert hashlib.sha256(payload.encode()).hexdigest() == _SOURCE_IDENTITY_HASH
    assert not ExposurePolicy.load().is_operation_admitted(
        "GET",
        "/api/v1/regime/about",
        "portfolio-ops",
    )
    assert not ExposurePolicy.load().is_operation_admitted(
        "GET",
        "/api/v1/regime/history",
        "portfolio-ops",
    )


def test_runtime_profiles_require_checkout_local_analytical_modules():
    """Required analytics fail explicitly; optional numerical engines stay opt-in."""
    document = json.loads(
        (_ASSETS / "runtime_profiles.json").read_text(encoding="utf-8")
    )
    required = {
        "openbb_backtest": "openbb_platform/extensions/backtest",
        "openbb_techtrade": "openbb_platform/extensions/techtrade",
        "openbb_portfolio_intel": "openbb_platform/extensions/portfolio_intel",
        "openbb_regime": "openbb_platform/extensions/regime",
    }
    for profile_name in ("portfolio-read", "portfolio-ops"):
        profile = document["profiles"][profile_name]
        for module, source in required.items():
            assert module in profile["required_modules"]
            assert profile["module_sources"][module] == source
        assert profile["optional_analytics"] == ["openbb-financialtoolkit"]
        assert profile["optional_module_sources"]["openbb-financialtoolkit"] == {
            "openbb_financialtoolkit": "openbb_platform/extensions/financialtoolkit"
        }


@pytest.mark.asyncio
async def test_sensitive_toolkit_headers_are_absent_from_real_mcp_schemas():
    """MCP conversion enforces exclude_args rather than trusting metadata alone."""
    app = FastAPI()
    app.include_router(
        financialtoolkit_router.api_router,
        prefix="/api/v1/financialtoolkit",
    )
    settings = MCPSettings(
        api_prefix="/api/v1",
        capability_profile=None,
        default_tool_categories=["all"],
        default_skills_dir=None,
    )
    mcp = create_mcp_server(settings, app)
    tools = [
        tool
        for tool in await mcp.list_tools()
        if tool.name.startswith("financialtoolkit_")
    ]
    assert len(tools) == 67
    for tool in tools:
        assert "X-FMP-API-Key" not in tool.parameters.get("properties", {})
        assert "api_key" not in tool.parameters.get("properties", {})
    prompt_schemas = {
        tool.name: (
            set(tool.parameters["properties"]),
            tuple(tool.parameters.get("required", [])),
        )
        for tool in tools
        if tool.name
        in {
            "financialtoolkit_ratios_valuation",
            "financialtoolkit_ratios_price_to_earnings",
            "financialtoolkit_technicals_rsi",
            "financialtoolkit_technicals_moving_average",
            "financialtoolkit_performance_sharpe_ratio",
            "financialtoolkit_models_intrinsic_value",
        }
    }
    tool_schemas = {tool.name: tool.parameters for tool in tools}
    ratio_fields = {
        "start_date",
        "end_date",
        "quarterly",
        "period",
        "rounding",
        "growth",
        "lag",
        "trailing",
        "symbols",
    }
    technical_fields = {
        "start_date",
        "end_date",
        "quarterly",
        "period",
        "close_column",
        "rounding",
        "symbols",
    }
    assert prompt_schemas == {
        "financialtoolkit_ratios_valuation": (ratio_fields, ("symbols",)),
        "financialtoolkit_ratios_price_to_earnings": (
            ratio_fields,
            ("symbols",),
        ),
        "financialtoolkit_technicals_rsi": (
            technical_fields,
            ("symbols",),
        ),
        "financialtoolkit_technicals_moving_average": (
            technical_fields,
            ("symbols",),
        ),
        "financialtoolkit_performance_sharpe_ratio": (
            {
                "start_date",
                "end_date",
                "quarterly",
                "period",
                "rolling",
                "rounding",
                "growth",
                "lag",
                "symbols",
            },
            ("symbols",),
        ),
        "financialtoolkit_models_intrinsic_value": (
            {
                "symbols",
                "growth_rate",
                "perpetual_growth_rate",
                "weighted_average_cost_of_capital",
                "start_date",
                "end_date",
                "quarterly",
                "periods",
                "cash_flow_type",
                "rounding",
            },
            (
                "growth_rate",
                "perpetual_growth_rate",
                "weighted_average_cost_of_capital",
                "symbols",
            ),
        ),
    }
    symbols_schema = tool_schemas["financialtoolkit_performance_sharpe_ratio"][
        "properties"
    ]["symbols"]
    assert symbols_schema["type"] == "array"
    assert symbols_schema["items"]["type"] == "string"


def test_malformed_exclude_args_keeps_fail_soft_customization():
    """Invalid metadata cannot crash server creation before validation."""
    app = FastAPI()

    @app.get(
        "/api/v1/synthetic",
        openapi_extra={"mcp_config": {"exclude_args": 1}},
    )
    async def synthetic(value: str = "ok"):
        return value

    settings = MCPSettings(
        api_prefix="/api/v1",
        default_tool_categories=["all"],
        default_skills_dir=None,
    )
    create_mcp_server(settings, app)


@pytest.mark.asyncio
async def test_portfolio_profile_admits_installed_toolkit_surface():
    """Optional installation plus reviewed catalog makes all 67 tools available."""
    app = FastAPI()
    app.include_router(
        financialtoolkit_router.api_router,
        prefix="/api/v1/financialtoolkit",
    )
    settings = MCPSettings(
        api_prefix="/api/v1",
        capability_profile="portfolio-read",
        default_tool_categories=["all"],
        default_skills_dir=None,
    )
    mcp = create_mcp_server(
        settings,
        app,
        auth=("synthetic-user", "x" * 32),
    )
    names = {
        tool.name
        for tool in await mcp.list_tools()
        if tool.name.startswith("financialtoolkit_")
    }
    assert len(names) == 67
