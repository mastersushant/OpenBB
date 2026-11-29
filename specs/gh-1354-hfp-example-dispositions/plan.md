# Plan: HFP-P14 documentation example and provider-variant dispositions (#1354)

Base `origin/portfolio` @ `aeea515fa`. Branch `feat/hfp-example-dispositions-gh-1354`. Parent #1328 (HFP-F06).
Requirements PF-04 (primary), PF-03. Sources: `docs/Specs/gh-1312-hermes-financial-planning/spec.md` PF-04,
`research.md` section 4 (the eleven `docs/examples` notebooks, listed verbatim there and used verbatim here),
plans of #1348 and #1351. No notebook is modified, run or imported. No live provider calls, DBs or PII.

## Lead decisions (final, 2026-11-28)

- T01: a machine-readable disposition inventory lists each of the eleven examples with source path, capability,
  disposition (closed vocabulary `analytics`, `explanation`, `setup_only`, `template`, `excluded`), the production
  story tool/workflow it maps to (or none), approved provider(s), and an independent evidence reference.
- T02: alternate-provider tutorials map to an approved production source (`fmp_cached` / `sec`) or an explicit
  `unsupported` outcome with a reason code; production policy stays cache-first and never authorizes the disallowed
  provider.
- T03: a guard test validates inventory completeness (each example once, closed vocabulary, referenced tools/workflows
  exist, evidence references resolve) and AST-scans production packages for notebook-execution-state imports and for
  `yfinance` in production provider allowlists; each guard is reverse-verified.
- Service-level cases: reference already-merged tests (#1348/#1351) as evidence for analytics rows; no new engines;
  rows without a service-level case are marked `explanation`/`template`/`excluded` honestly.

## Decisions made in this plan

- Inventory location: `openbb_platform/extensions/agents/openbb_agents/hermes_integration/examples_disposition.json`,
  next to the workflow manifests (`workflows/`) and policy loaders that the admission code reads; tools are checked
  against the `mcp_tool` column of `mcp_server/.../assets/capability_policy_operations.csv`, workflows against
  `hermes_integration/workflows/*.workflow.json`.
- The eleven are the research.md section 4 table. Excluded rows carry `reason_code` `no_service_capability`: research
  names them as future stories, and no story tool exists yet (no new engines here).
- Provider variants come from the `provider="..."` arguments in each notebook's code cells. For an `analytics` row a
  variant maps to the cache-first source (`fmp` -> `fmp_cached`), or is `unsupported` (`disallowed_provider` for
  yfinance, `provider_not_approved` otherwise). Variants of non-analytics rows are `unsupported`
  (`example_not_production`), yfinance always `disallowed_provider`.
- Guard scope: yfinance may not appear in an allowlist in HFP production (`story_adapters`, `hermes_integration`,
  `techtrade`). `portfolio_intel` legacy widget backend (`providers/registry.py`, `health_probers.py`,
  `widget_backend/widgets_endpoints.py`) already carries yfinance fallback tracks; those three files are a pinned
  exception set so any new occurrence fails, and the legacy tracks are an open question for the lead (not changed
  here: out of this issue's scope).

## Dispositions

| Example | Disposition | Tool | Evidence |
|---|---|---|---|
| financialStatements | analytics | `story_single_name_analysis` | mcp `test_single_name.py` |
| openbbPlatformAsLLMTools | explanation | none | mcp `test_registry.py` |
| platform_standardization, openbb_vs_langchain | explanation | none | guard test |
| googleColab | setup_only | none | guard test |
| COMMUNITY_EXAMPLE_TEMPLATE | template | none | guard test (no `obb.` symbol) |
| copperToGoldRatio, usdLiquidityIndex, findSymbols, loadHistoricalPriceData, impliedEarningsMove | excluded (`no_service_capability`) | none | guard test |

## Verification

New test plus `agents` package suite (`-m "not integration and not requires_agents and not requires_mysql and not nightly"`).
Reverse verification and results are appended below.

## Results (2026-11-28)

- New `agents/tests/hermes_integration/test_example_dispositions.py`: 18 tests pass.
- Reverse verification (inject, observe failure, restore): `import papermill` in `story_adapters/scenario_evidence.py`
  fails the notebook-import scan; `("fmp_cached", "yfinance")` appended to `hermes_integration/models.py` fails the
  yfinance allowlist scan; removing an example, or pointing one at `story_nope`, fails the inventory test. Detector
  self-tests (`*_guard_detects_violations`) also cover duplicates, bad vocabulary, missing evidence, off-policy providers.
- Evidence for `excluded`/`explanation`/`setup_only`/`template` rows is the guard test itself (static notebook symbol
  check); only `financialStatements` (analytics) cites a service-level test.
- Open question: `portfolio_intel` legacy provider tracks still list yfinance (pinned exception, unchanged).
