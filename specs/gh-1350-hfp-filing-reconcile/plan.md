# Plan: HFP-P11 reconcile seven-phase analysis with independent filings (#1350)

Base `origin/portfolio` @ `6081842d3`. Branch `feat/hfp-filing-reconcile-gh-1350`. Parent HFP-F05, depends on HFP-P10 (#1348).
Requirements PF-05 (primary), PF-15. Sources: `docs/Specs/gh-1312-hermes-financial-planning/spec.md` W2 (filing-versus-vendor
reconciliation paragraph and reviewer feedback), `plan.md` `VendorReconciliationReport`, `research.md` R18. Patterns from
the merged plans of #1348 (story tools, policy assets, hand-derived fixtures, closed vocabulary) and #1342 (workflow
catalog/admission). Synthetic and recorded public filing shapes only. No live DB, no live SEC/FMP call in tests.

## Lead decisions (final, 2026-11-28)

- Do NOT reimplement the seven phases: bridge the actual pipeline (T01) as a story tool/workflow stage that preserves
  each phase's gates, verdicts and source timestamps.
- T02: an independent filing-evidence adapter reads public SEC filing facts (XBRL company facts / filing shapes) through
  a seam; in tests use RECORDED public filing shapes or synthetic filings as fixtures — no live SEC/FMP calls in tests,
  no live DBs (`openbb_fmp_cache_test`, `openbb_fmp_cache`). The matched-basis discrepancy report (the eight vendor
  diagnostics the issue names — identify them from the spec/pipeline; if ambiguous, record the selection in the plan)
  compares vendor (fmp_cached) values with filing values on the same basis (period, units, share class, restatement)
  and runs BEFORE any synthesis sees pipeline conclusions (ordering enforced in the workflow, tested).
- Unknowns are first-class: truncated filings, unsupported XBRL tags, repeated legitimate share counts, basis mismatches
  → closed-vocabulary unknown/diagnostic states; never overwrite vendor data, never apply unselected heuristics, never
  invent values.
- T03: deterministic scorecard + differences section with missing-source abstention; no illustrative trade tickets, no
  buy/sell levels.
- Expected values in fixtures are derived independently (by hand / from the filing facts), never by running the code
  under test. Provider rule: fmp_cached preferred, never yfinance; if an fmp_cached endpoint is missing, report it to the
  lead (don't file issues).
- Live single-name run against real data is an owner LIVE step (exact steps below); public tickers only, no private data.
- Reuse the #1348 policy-asset pattern for any new story tools (rule paths, CSV rows + CSV sha, story-analytics members,
  contract pins); new tools read-only.
- Reverse-verify every load-bearing test (CLAUDE.md Testing Rules 7/11).
- Fix round (2026-11-28, review F1-F8):
  - F1: duration concepts (`CostOfRevenue`, `OperatingIncomeLoss`, `FairValueAdjustmentOfWarrants`,
    `WeightedAverageNumberOfDilutedSharesOutstanding`) need a `start` and a 350-380 day span; instant concepts
    are unchanged. Distinct annual values sharing one end (after the latest-filed rule) are never chosen: new
    closed code `period_ambiguous` (subject `<concept>@<end>`), and that period is not compared (no existing code
    fit: `period_not_matched` means the vendor period has no filing fact).
  - F2: the vendor seam echoes estimate `date`s (`VendorSnapshot.estimate_dates`; no provider declares a fiscal
    year). The fiscal year is derived against the filing (section 2, row 8). The seam's field map is pinned by a
    contract test on the real fmp_cached fetchers' data models; it found the income field is
    `total_operating_income` (not `operating_income`), now mapped.
  - F3: cover facts are de-duplicated by (end, value), latest-filed accession kept, before the class gate.
  - F4/F5: `symbol` uses the evidence pattern and must equal `filing.symbol` (422 `symbol_mismatch`); `as_of` is
    a validated ISO date and filing rows filed after it are ignored (cover and annual).
  - F6: a vendor-snapshot error yields every check `unknown` / `vendor_value_missing` (exception type logged only).
  - F7: SEC read via aiohttp, 60 s total timeout, 50 MB cap on the decompressed body, no redirects; failure reads
    as `source_unavailable`.
  - Split: models and vocabularies moved to `story_adapters/filing_models.py` (imported one way only).
  - Input schemas of `story_filing_evidence`, `story_vendor_reconciliation`, `story_reconcile_memo` changed
    (tools new in this branch): pins refreshed in `contract_schema_pins.json` and the workflow manifest.
- Review round 2 (2026-11-28):
  - L1: `FilingFact.start`/`end` use `IsoDate`, so a non-ISO client-supplied fact date is a 422; and
    `estimate_fiscal_years` returns `None` (check `unknown`) on any `ValueError`/`OverflowError` from date
    arithmetic (e.g. an estimate date of `0001-01-01`). The `story_vendor_reconciliation` input-schema pin is
    refreshed in `contract_schema_pins.json` and the workflow manifest.
  - L2 (accepted limitation): two share classes with identical cover counts at the same date collapse to one
    fact. Rare; documented, not handled.
  - I1: vendor shares, float and estimates are current values, not filtered by `as_of`; only annual periods
    are. A back-dated `as_of` therefore compares historical cover shares with today's vendor shares (intended);
    the owner should prefer a current `as_of`.
  - I2: SEC requests use the upstream `openbb_sec` placeholder User-Agent. If the owner LIVE run gets 403 or
    throttling, a configurable User-Agent is a follow-up (never put a real name or email in code).

## 1. Mapping (T01)

The pipeline bridge already exists: `story_single_name_analysis` (`story_adapters/single_name.py`) loads the real
`Analysis/stock_analysis.run_full_analysis`, returns every phase, `diagnostics.gates`, `stopped_at`, `phases_not_run`
and provenance (engine sha256, provider, windows). It is reused unchanged (its schema pin stays). It does not expose a
per-phase source timestamp, so a new **pure** tool `story_phase_evidence` reads its response and returns, per phase
`p1`..`p7`: `ran`, `gate_passed`, `gate_notes`, `verdict` (p3 `bullish_count`, p4 `valuation_verdict`, p7
`action_label`; other phases have none → `null`), `source_as_of` = the latest ISO date in that phase's returned frame
rows (columns `date`, `period_ending`, `timestamp`, `report_date`), `source_as_of_status` `known` | `as_of_unknown`.
A gate-failure synthetic p7 is already dropped by the bridge and stays "not run". Trade fields of p7 (stops, targets,
tranches) are never copied (lead decision: no buy/sell levels).

## 2. The eight diagnostics (T02) — selection

Taken verbatim from spec W2 reviewer feedback / plan `VendorReconciliationReport` (R18 template §2). No ambiguity.

| # | check id | filing fact (us-gaap/dei) | vendor (fmp_cached) | rule |
|---|---|---|---|---|
| 1 | `cover_shares` | `dei:EntityCommonStockSharesOutstanding` latest cover date | `ShareStatistics.outstanding_shares` | rel. diff ≤ 1% match else discrepancy; >1 share class on the cover date → unknown `share_class_ambiguous` (classes are never summed) |
| 2 | `float_vs_shares` | cover shares (if known) | `float_shares`, `outstanding_shares` | float > vendor shares or > cover shares → discrepancy |
| 3 | `preferred_equity` | `StockholdersEquity`, `TemporaryEquityCarryingAmountAttributableToParent` (FY end) | `BalanceSheet.total_common_equity` same period | no temporary equity tag → not_applicable; vendor ≈ filing SE → match; vendor ≈ SE+temp → discrepancy `preferred_in_common` ; else discrepancy |
| 4 | `cogs_basis` | `CostOfRevenue` per FY | `IncomeStatement.cost_of_revenue` per matching FY end | all matched periods within 1% → match; mixed → discrepancy (basis switch) |
| 5 | `cash` | `CashAndCashEquivalentsAtCarryingValue` FY end | `BalanceSheet.cash_and_cash_equivalents` | match/discrepancy at matched period |
| 6 | `fair_value_gains` | `FairValueAdjustmentOfWarrants`, `OperatingIncomeLoss` FY | `IncomeStatement.operating_income` | no warrant tag → not_applicable; vendor ≈ filing op. income → match; else discrepancy |
| 7 | `diluted_shares` | `WeightedAverageNumberOfDilutedSharesOutstanding` per FY | `weighted_average_diluted_shares_outstanding` per FY | vendor value repeated over ≥3 periods: filing differs → discrepancy `stale_repeated`; filing repeats too → diagnostic `repeated_shares` (legitimate); filing absent → diagnostic; else per-period compare |
| 8 | `estimate_coverage` | latest 10-K `fy` | `AnalystEstimates` `date` → fiscal year (rule below) | `fy+1` missing → diagnostic `estimate_period_missing` (not proof of error) |

Estimate fiscal year: anchor = latest annual period end reported with the latest `fy`; an estimate `date` belongs
to the first fiscal-year end (anchor month/day) on or after it, with 7 days slack for 52/53-week years; its label is
that end's year plus (`latest_fy` - anchor year). So a fiscal year ending in January carries the prior calendar
year's label when the filer labels it so (FY2024 ends 2025-02-01), and its own year when the filer does.

Basis: annual (10-K, `fp == FY`) facts filed on or before `as_of`; duration concepts only with a 350-380 day span
(a Q4 row inside a 10-K is not annual); matched on exact period end date; units `USD` / `shares` only (other
unit → `unit_mismatch`); when several filings report the same (concept, start, end) the latest-filed value is used and
`restated` is recorded (both values kept in the evidence). Tolerance constant `MATCH_TOLERANCE = 0.01`.
Status vocabulary: `match`, `discrepancy`, `diagnostic`, `unknown`, `not_applicable`. Limitation vocabulary (closed):
`source_unavailable`, `truncated_filing`, `unsupported_tag`, `period_not_matched`, `period_ambiguous`, `share_class_ambiguous`,
`unit_mismatch`, `restated`, `repeated_shares`, `vendor_value_missing`, `estimate_period_missing`.
Missing concept → `unsupported_tag` (no fallback to alternative tags = no unselected heuristic). A company-facts payload
without `facts` or without the `dei`/`us-gaap` taxonomy → `truncated_filing`. Vendor values are echoed, never modified.

## 3. Tools, workflow, ordering

Module `story_adapters/filing_reconcile.py` (`build_router()`, included by `compose_story_analytics_app`):
`story_filing_evidence` (SEC read via seam `_company_facts(symbol)`), `story_vendor_reconciliation` (fmp_cached read
via seam `_vendor_snapshot(symbol, as_of)`; input `filing` only — request model `extra="forbid"` so pipeline output
cannot be passed), `story_phase_evidence` (pure, T01), `story_reconcile_memo` (pure, T03). All read-only.
Policy: paths added to the provider-read analytics rule, four CSV rows + CSV sha, four `platform-story-analytics`
members, four schema pins.
Workflow `synthetic.filing_reconcile`: `filing` → `reconcile` → `analysis` (`story_single_name_analysis`, depends on
`reconcile`) → `phases` → `memo` (needs `reconcile` + `phases`) → tables → checkpoint. Ordering test: every stage that
consumes pipeline output is topologically after `reconcile`, and `reconcile` has no transitive dependency on `analysis`.

## 4. Scorecard and differences (T03)

Scorecard rows: eight checks (match→PASS, diagnostic→CAUTION, discrepancy→FAIL, unknown→UNKNOWN,
not_applicable→N/A) and seven gates (passed→PASS, failed→FAIL, not run/unknown→UNKNOWN). Differences: for each check in
`discrepancy`/`diagnostic`, the pipeline phases that consume that vendor field (`cover_shares`/`float_vs_shares` → p1,p4;
`preferred_equity` → p4; `cogs_basis`/`fair_value_gains` → p2; `cash` → p2,p4; `diluted_shares` → p4;
`estimate_coverage` → p1,p7) with their gate and verdict. Abstention: filing `source_unavailable`/`truncated_filing`
→ `abstained: true`, reason code, no difference rows; phase not run → row status `abstained` for that phase.
Output carries no prices, stops, targets or tickets.

## 5. Fixtures (hand-derived)

`tests/story_adapters/fixtures/filing_reconcile/` synthetic company-facts JSON shaped exactly like
`data.sec.gov/api/xbrl/companyfacts` (`cik`, `entityName`, `facts.{dei,us-gaap}.<tag>.units.<unit>[{start,end,val,accn,fy,fp,form,filed}]`)
plus a vendor snapshot; expected statuses in `filing_reconcile_expected.json` with the arithmetic in §7.

## 6. Owner LIVE steps (public ticker, real data; after the wiring in the Handoff lands)

1. With `.venv_portfolio`, fmp_cached credentials configured and `OPENBB_ANALYSIS_DIR` pointing at `Analysis/`, start the
   portfolio-ops MCP server (as in #1342 L6a).
2. Call `story_filing_evidence {"symbol": "MSFT", "as_of": "<last trading day>"}`; expect `available: true`, one cover
   fact, annual facts with accession numbers. Then `story_vendor_reconciliation` with that output; record the eight
   statuses and every limitation code. Only then call `story_single_name_analysis {"symbol": "MSFT"}`,
   `story_phase_evidence` on its response and `story_reconcile_memo`.
3. Expect 15 scorecard rows, differences only for discrepancy/diagnostic checks, no price/stop/target fields. Repeat for
   one multi-class issuer (e.g. `GOOGL`): `cover_shares` must read `unknown` / `share_class_ambiguous`.
4. Record exit codes and any status that looks wrong against the 10-K by hand; do not edit fmp_cached data.

## 7. Derivations (fixture `tests/story_adapters/fixtures/filing_reconcile_synthetic.json`)

Tolerance 1% of the larger magnitude.
1. cover: filing 100,000,000 (10-Q cover 2026-10-20) vs vendor 35,000,000 → |65M| > 1M → discrepancy.
2. float: vendor float 40M > vendor shares 35M → discrepancy.
3. preferred: SE 2024 500M = vendor 500M; 2025 vendor 650M vs 600M → discrepancy; 600M + 50M temp equity = 650M →
   `preferred_in_common@2025-12-31`.
4. COGS: 2024 300M = 300M; 2025 380M vs 400M (5%) → discrepancy. Vendor 2023 has no filing COGS → `period_not_matched`.
5. cash: 2024 80M = 80M; 2025 10-K 90M, 10-K/A (filed later) 92M → filing 92M (`restated`, prior 90M) = vendor 92M → match.
6. fair value: warrant tag present (20M); op. income 2024 100M = 100M, 2025 vendor 140M vs 120M → discrepancy.
7. diluted: vendor 99M in 2023/2024/2025 (run of 3 → `repeated_shares`); filing 95M/97M/99M; 2023 95 vs 99 (4.04% of 99) →
   discrepancy. Variant: filing 99M ×3 → all match and filing repeats → diagnostic. Truncated filing → diagnostic.
8. estimates: latest 10-K fy 2025 (anchor 2025-12-31) → dates 2024-12-31, 2025-12-31 → FY2024, FY2025; FY2026
   not in [2024, 2025] → diagnostic `estimate_period_missing`.
Memo: differences = cover(p1,p4) + float(p1,p4) + preferred(p4) + COGS(p2) + fair value(p2) + diluted(p4) + estimates(p1,p7)
= 10 rows; p7 did not run (stopped at p4) → `abstained`. Gates p1–p3 PASS, p4 FAIL, p5–p7 UNKNOWN; 8 + 7 = 15 rows.

## 8. Implementation notes and reverse verification (2026-11-28)

`story_adapters/filing_reconcile.py` (pure functions + seams `_company_facts`, `_vendor_snapshot` + `build_router()`),
`tests/story_adapters/test_filing_reconcile.py` (11 tests, through FastAPI `TestClient`, counted seams).
Mutations, each observed failing then restored: latest-filed→first-filed (2 fail); share classes not gated (1);
matched==0 → match (1); missing tag not unknown (1); legitimate repeat → match (1); no abstention (1); first-row as-of
(1); estimate target fy (2); truncation detection off (1); preferred always n/a (3); tolerance 10% (2).
Diluted shares with a truncated filing reads `diagnostic` (vendor repeat unverified), per §2 row 7.

## 9. Wiring notes (2026-11-28, second session)

- Router: composed by `compose_story_analytics_app`. The first draft lacked the auth dependency and the
  `mcp_config` names, so the tools surfaced as `story_analytics_filing_*` without auth; now identical to #1348
  (`Depends(AuthService().auth_hook)`, MCP names = operation ids). Exposed in portfolio-read and portfolio-ops.
- Policy: four paths in rule `story-basket-analytics` (access `provider_read`, read-only), four CSV rows, catalog sha
  `4a996c1d…` (LF blob; recomputed on the rebase onto #1351), four `platform-story-analytics` members, four input-schema pins.
- Workflow `synthetic.filing_reconcile` (9 stages): `filing` → `reconcile` (input: `filing` only) → `analysis`
  (`depends_on: [reconcile]`, no inputs) → `phases` → `memo` (inputs `reconciliation` + `phases`) → three tables →
  checkpoint. Runner inputs `{"symbol": "SYN", "as_of": "2026-11-27"}`.
- **`_PURE_TOOLS` decision:** all five analysis tools (`story_filing_evidence`, `story_vendor_reconciliation`,
  `story_single_name_analysis`, `story_phase_evidence`, `story_reconcile_memo`) are members. Every one feeds a later
  stage, so a reused-but-not-recomputed stage would leave its consumer without input (the #1348 catalyst argument).
  The SEC/vendor reads take an explicit `as_of`; the pipeline has no `as_of` (its `end_date` is today), so a resume on
  a later day fails `resume_output_mismatch` by design rather than mixing sources across days.
- Journey `web/filing_journey.py`: counted seams `_company_facts`, `_vendor_snapshot` and a stand-in
  `stock_analysis` module (via `single_name.load_pipeline`) that stops at the p4 gate; 9 stages, 4 artifacts (3 tables
  + the job record), call order `_company_facts`, `_vendor_snapshot`, `run_full_analysis`, egress 0. Tables equal
  §7 (eight statuses; 15 scorecard rows, gates p1–p3 PASS, p4 FAIL, p5–p7 UNKNOWN).
- Reverse verification (each observed failing, then restored): `analysis` without the `reconcile` dependency (static
  ordering test); `analysis` moved before `reconcile` (journey call order became `_company_facts`,
  `run_full_analysis`, `_vendor_snapshot`); reconcile builder leaks all outputs (argument test);
  `story_single_name_analysis` removed from `_PURE_TOOLS` (resume test); memo given empty phases (table test);
  `checks` table branch removed (table test).
- Live-path risk 1 (`_company_facts`): not changed. The SEC provider has no raw companyfacts helper with a persistent
  cache (`get_standardized_financials` returns resolved records; its `CachedSession(expire_after=…)` uses the default
  in-memory backend, which would not survive per-call `asyncio.run`). `asyncio.run` runs in FastAPI's worker thread
  for this sync route, so it does not nest a loop. Owner LIVE step 2 confirms it.
- Live-path risk 2 (`_vendor_snapshot` field names): unchanged; confirmation stays with owner LIVE step 2.

## Handoff (2026-11-28, context budget)

Status (update, second session): Handoff steps 1-4 are done (see section 9 and git log). Remaining: owner LIVE
steps (section 6) and lead-side review gates.

Done: T01 (phase evidence over the existing bridge), T02 (filing adapter + eight checks), T03 (scorecard, differences,
abstention) as pure tools with tests. **Not done** (next agent, follow #1348 exactly):
1. `compose_story_analytics_app` (`story_adapters/analytics.py`): `composed.include_router(filing_reconcile.build_router())`.
2. Policy assets: four POST paths (`/api/v1/story/analytics/filing/{evidence,reconciliation,phases,memo}`) and
   operation ids in rule `story-basket-analytics` of `assets/capability_policy.json` (+ module/test source paths,
   rationale), four rows in `capability_policy_operations.csv` (`portfolio-venv-core-in-process,POST,<path>,activatable,<op>,False,`),
   recompute the CSV sha in the json, four `platform-story-analytics` members, four pins in
   `tests/story_adapters/contract_schema_pins.json` (`tool_input_schema_sha256`).
3. Workflow `hermes_integration/workflows/synthetic.filing_reconcile.workflow.json`: `filing` → `reconcile` →
   `analysis` (`story_single_name_analysis`, depends_on `reconcile`) → `phases` → `memo` → tables → checkpoint; runner
   `_ARGUMENTS` for the four tools; ordering test (no stage consuming `analysis` precedes `reconcile`; `reconcile` has no
   transitive dependency on `analysis`). The `analysis` stage needs a fixture-backed pipeline seam in tests.
4. CI lint gates (pylint/mypy/codespell) on `filing_reconcile.py` not yet run; black/ruff clean.
