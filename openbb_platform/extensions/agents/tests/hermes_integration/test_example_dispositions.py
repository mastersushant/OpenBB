"""Guards for the documentation-example dispositions (#1354, HFP-P14).

Static only: the inventory JSON, the workflow manifests, a policy CSV and the
Python source of production packages are read. No notebook is executed and no
notebook output is read; example notebooks are opened as JSON solely to count
literal ``obb.`` symbols in code cells.
"""

# ruff: noqa: D103

from __future__ import annotations

import ast
import csv
import json
import re
from pathlib import Path

import pytest

EXT = Path(__file__).resolve().parents[3]  # .../openbb_platform/extensions
REPO = EXT.parents[1]
PKG = EXT / "agents" / "openbb_agents" / "hermes_integration"
INVENTORY = PKG / "examples_disposition.json"
POLICY_CSV = (
    EXT
    / "mcp_server"
    / "openbb_mcp_server"
    / "assets"
    / "capability_policy_operations.csv"
)

ELEVEN = frozenset(
    {
        "COMMUNITY_EXAMPLE_TEMPLATE.ipynb",
        "copperToGoldRatio.ipynb",
        "financialStatements.ipynb",
        "findSymbols.ipynb",
        "googleColab.ipynb",
        "impliedEarningsMove.ipynb",
        "loadHistoricalPriceData.ipynb",
        "openbbPlatformAsLLMTools.ipynb",
        "openbb_vs_langchain.ipynb",
        "platform_standardization.ipynb",
        "usdLiquidityIndex.ipynb",
    }
)
PRODUCTION_ROOTS = (
    EXT / "mcp_server" / "openbb_mcp_server" / "story_adapters",
    PKG,
    EXT / "portfolio_intel" / "openbb_portfolio_intel",
    EXT / "techtrade" / "openbb_techtrade",
)
# HFP production roots where yfinance may never appear in a provider allowlist.
HFP_ROOTS = (PRODUCTION_ROOTS[0], PRODUCTION_ROOTS[1], PRODUCTION_ROOTS[3])
# Legacy widget backend fallback tracks (pre-HFP); pinned so nothing new joins.
LEGACY_YFINANCE_FILES = frozenset(
    {
        "openbb_portfolio_intel/providers/registry.py",
        "openbb_portfolio_intel/providers/health_probers.py",
        "openbb_portfolio_intel/widget_backend/widgets_endpoints.py",
    }
)
FORBIDDEN_ROOTS = frozenset(
    {
        "nbclient",
        "nbformat",
        "nbconvert",
        "papermill",
        "IPython",
        "ipykernel",
        "jupyter_client",
        "jupyter_core",
        "notebook",
    }
)
FORBIDDEN_SEGMENTS = frozenset({"notebook_state", "notebooks", "notebooks_local"})


def _load() -> dict:
    return json.loads(INVENTORY.read_text(encoding="utf-8"))


def _tool_names() -> set[str]:
    with POLICY_CSV.open(encoding="utf-8", newline="") as handle:
        return {row["mcp_tool"] for row in csv.DictReader(handle) if row["mcp_tool"]}


def _workflow_ids() -> set[str]:
    return {
        json.loads(p.read_text(encoding="utf-8"))["workflow_id"]
        for p in (PKG / "workflows").glob("*.workflow.json")
    }


def inventory_errors(inv: dict, tools: set[str], workflows: set[str]) -> list[str]:
    """Return every completeness or vocabulary violation in ``inv``."""
    errs: list[str] = []
    vocab = inv["vocabulary"]
    approved = set(inv["production_provider_policy"]["approved"])
    never = set(inv["production_provider_policy"]["never"])
    seen = [Path(e["source"]).name for e in inv["examples"]]
    if len(seen) != len(set(seen)):
        errs.append("duplicate example")
    if set(seen) != ELEVEN:
        errs.append(f"example set mismatch: {sorted(set(seen) ^ ELEVEN)}")
    for e in inv["examples"]:
        name = Path(e["source"]).name
        if not (REPO / e["source"]).is_file():
            errs.append(f"{name}: source missing")
        if e["disposition"] not in vocab["disposition"]:
            errs.append(f"{name}: bad disposition")
        for t in e["story_tools"]:
            if t not in tools:
                errs.append(f"{name}: unknown tool {t}")
        for w in e["workflows"]:
            if w not in workflows:
                errs.append(f"{name}: unknown workflow {w}")
        if not e["evidence"]:
            errs.append(f"{name}: no evidence")
        for ev in e["evidence"]:
            if not (REPO / ev).is_file():
                errs.append(f"{name}: evidence missing {ev}")
        for p in e["approved_providers"]:
            if p not in approved or p in never:
                errs.append(f"{name}: provider {p} not approved")
        mapped = bool(e["story_tools"] or e["workflows"])
        if (e["disposition"] == "analytics") != mapped:
            errs.append(f"{name}: only analytics rows map to a tool or workflow")
        if (e["disposition"] == "excluded") != bool(e["reason_code"]):
            errs.append(f"{name}: reason_code only (and always) for excluded")
        if e["reason_code"] and e["reason_code"] not in vocab["reason_code"]:
            errs.append(f"{name}: bad reason_code")
        for v in e["provider_variants"]:
            if v["outcome"] not in vocab["outcome"]:
                errs.append(f"{name}: bad outcome {v['provider']}")
            elif v["outcome"] == "mapped":
                if v["production_source"] not in approved:
                    errs.append(f"{name}: variant {v['provider']} maps off-policy")
                if e["disposition"] != "analytics":
                    errs.append(f"{name}: mapped variant on non-analytics row")
            elif v["production_source"] or v["reason_code"] not in vocab["reason_code"]:
                errs.append(f"{name}: unsupported variant {v['provider']} malformed")
            if v["provider"] in never and (
                v["outcome"] != "unsupported"
                or v["reason_code"] != "disallowed_provider"
            ):
                errs.append(f"{name}: {v['provider']} must be disallowed_provider")
    return errs


def test_inventory_is_complete_and_resolves() -> None:
    assert inventory_errors(_load(), _tool_names(), _workflow_ids()) == []


def test_inventory_guard_detects_violations() -> None:
    base = _load()
    tools, wfs = _tool_names(), _workflow_ids()

    def broken(mutate) -> list[str]:
        inv = json.loads(json.dumps(base))
        mutate(inv)
        return inventory_errors(inv, tools, wfs)

    analytics = next(
        i for i, e in enumerate(base["examples"]) if e["disposition"] == "analytics"
    )
    assert broken(lambda i: i["examples"].pop())
    assert broken(lambda i: i["examples"].append(dict(i["examples"][0])))
    assert broken(lambda i: i["examples"][0].update(disposition="runnable"))
    assert broken(lambda i: i["examples"][analytics].update(story_tools=["story_nope"]))
    assert broken(lambda i: i["examples"][0].update(evidence=["nope/missing.py"]))
    assert broken(lambda i: i["examples"][0].update(approved_providers=["yfinance"]))
    assert broken(lambda i: i["examples"][analytics].update(story_tools=[]))
    assert broken(
        lambda i: i["examples"][analytics]["provider_variants"].append(
            {
                "provider": "yfinance",
                "outcome": "mapped",
                "production_source": "fmp_cached",
                "reason_code": None,
            }
        )
    )


@pytest.mark.parametrize(
    "entry", _load()["examples"], ids=lambda e: Path(e["source"]).name
)
def test_notebook_symbols_match_classification(entry: dict) -> None:
    nb = json.loads((REPO / entry["source"]).read_text(encoding="utf-8"))
    code = " ".join(
        "".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"
    )
    has_obb = bool(re.search(r"\bobb\.", code))
    assert has_obb == (entry["disposition"] != "template")


def _py_files(root: Path) -> list[Path]:
    return sorted(
        p for p in root.rglob("*.py") if "tests" not in p.relative_to(root).parts
    )


def notebook_import_violations(source: str) -> list[str]:
    bad: list[str] = []
    for node in ast.walk(ast.parse(source)):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names = [mod] + [f"{mod}.{a.name}" for a in node.names]
        for name in names:
            parts = name.split(".")
            if parts[0] in FORBIDDEN_ROOTS or FORBIDDEN_SEGMENTS & set(parts):
                bad.append(name)
    return bad


def yfinance_allowlist_hits(source: str) -> list[int]:
    """Line numbers of yfinance string literals inside collection literals."""
    hits: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            elts = (
                [*node.keys, *node.values] if isinstance(node, ast.Dict) else node.elts
            )
            hits += [
                e.lineno
                for e in elts
                if isinstance(e, ast.Constant)
                and isinstance(e.value, str)
                and "yfinance" in e.value.lower()
            ]
    return hits


def test_production_never_imports_notebook_execution_state() -> None:
    found: list[str] = []
    for root in PRODUCTION_ROOTS:
        assert root.is_dir(), root
        for path in _py_files(root):
            bad = notebook_import_violations(path.read_text(encoding="utf-8"))
            found += [f"{path.name}: {b}" for b in bad]
    assert found == []


def test_notebook_import_guard_detects_violations() -> None:
    for src in (
        "import nbclient",
        "from IPython.display import display",
        "import papermill as pm",
        "from openbb_agents.hermes_integration.notebook_state import x",
        "from .notebook_state import x",
    ):
        assert notebook_import_violations(src), src
    assert not notebook_import_violations("import json\nfrom pathlib import Path")


def test_no_hfp_production_allowlist_contains_yfinance() -> None:
    found: list[str] = []
    for root in HFP_ROOTS:
        assert root.is_dir(), root
        for path in _py_files(root):
            found += [
                f"{path.name}:{n}"
                for n in yfinance_allowlist_hits(path.read_text(encoding="utf-8"))
            ]
    assert found == []


def test_legacy_yfinance_tracks_are_pinned() -> None:
    root = PRODUCTION_ROOTS[2]
    hit = {
        path.relative_to(root.parent).as_posix()
        for path in _py_files(root)
        if yfinance_allowlist_hits(path.read_text(encoding="utf-8"))
    }
    assert hit <= LEGACY_YFINANCE_FILES, hit - LEGACY_YFINANCE_FILES


def test_yfinance_guard_detects_violations() -> None:
    assert yfinance_allowlist_hits('PROVIDERS = ("fmp_cached", "yfinance")')
    assert yfinance_allowlist_hits('P = {"yfinance-snapshot": 1}')
    assert yfinance_allowlist_hits('P = ["a", "YFinance"]')
    assert not yfinance_allowlist_hits('P = ("fmp_cached", "sec")')
