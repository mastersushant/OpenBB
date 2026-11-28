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
| 8 | `estimate_coverage` | latest 10-K `fy` | `AnalystEstimates` fiscal years | `fy+1` missing → diagnostic `estimate_period_missing` (not proof of error) |

Basis: annual (10-K, `fp == FY`) duration facts; matched on exact period end date; units `USD` / `shares` only (other
unit → `unit_mismatch`); when several filings report the same (concept, start, end) the latest-filed value is used and
`restated` is recorded (both values kept in the evidence). Tolerance constant `MATCH_TOLERANCE = 0.01`.
Status vocabulary: `match`, `discrepancy`, `diagnostic`, `unknown`, `not_applicable`. Limitation vocabulary (closed):
`source_unavailable`, `truncated_filing`, `unsupported_tag`, `period_not_matched`, `share_class_ambiguous`,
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

## 6. Owner LIVE steps

See §8 (written when the code lands).

## 7. Derivations

(written with the fixtures)
