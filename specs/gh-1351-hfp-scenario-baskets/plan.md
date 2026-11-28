# Plan: HFP-P12 core portfolio scenario and analyst-basket workflows (#1351)

Base `origin/portfolio` @ `6081842d3`. Branch `feat/hfp-scenario-baskets-gh-1351`. Parent #1328 (HFP-F06).
Requirements PF-03 (primary), PF-06 (Brinson attribution, moved here by #1348 Q1). Sources:
`docs/Specs/gh-1312-hermes-financial-planning/spec.md` PF-03/PF-06, `research.md` §3 (notebooks `portfolio/01`-`08`),
plans of #1348 (story-tool + workflow + policy-asset pattern) and #1358 (`BackendSelection`, legacy defaults).
Synthetic data only. No live DB, no live FMP/SEC call in tests, no notebook runtime dependency.

## Lead decisions (final, 2026-11-28)

- T01: map the eight core portfolio tutorial capabilities to runtime workflows / existing story tools and approved
  provider contracts (table in the plan: capability → engine → story tool → workflow stage → provider). No notebook
  runtime dependency anywhere.
- Do NOT reimplement engines. Add at most thin story tools or workflow manifests (sibling workflows via the existing
  catalog/admission; don't modify `synthetic.basket_xray` / `synthetic.lookthrough_xray`), reusing the #1348
  policy-asset pattern for any new tool (read-only).
- T02: qualify what-if attribution (incl. Brinson with an explicit synthetic benchmark) and analyst-basket outputs
  against INDEPENDENT hand-derived scenario fixtures (synthetic `SYN-*` tickers, round numbers, derivation written in
  the plan); every scenario keeps a do-nothing baseline comparison.
- T03: each result records mode/source provenance (provider, as-of, backend selection where simulation is involved —
  via the #1358 `BackendSelection`, legacy default); fixture gaps or provider mismatches BLOCK the affected result
  (closed-vocabulary codes, partial outcomes visible) rather than mixing modes or inventing values.
- No live FMP/SEC calls in tests; no live DBs; fmp_cached preferred, never yfinance; report any fmp_cached gap to the
  lead (don't file issues). Controlled Hermes replay via the #1342/#1348 in-process journey pattern with counted
  fixture seams and zero egress. Real-UI rendering is an owner LIVE step (exact steps in the plan).
- Reverse-verify every load-bearing test (CLAUDE.md Testing Rules 7/11).
- Fix round (2026-11-28), F1: the shared input types (`_FINITE`, `_PRICE`, `_SYMBOL`, `_WEIGHT`, `Trade`,
  `_json_safe`) live in the leaf module `story_adapters/_fields.py`, imported by both `attribution` and
  `scenario_evidence` (no import cycle, pylint R0401 clean); `attribution` keeps importing them so existing imports
  and the input-schema pins are unchanged.
- Zero-weight benchmark group: standard Brinson-Fachler convention. A benchmark group with no portfolio weight gets
  `w_p = 0`, `r_p := r_b` (its selection and interaction are 0, allocation is computed, R_p unaffected) and a
  NON-blocking note from a separate closed vocabulary (`notes: [{code: "zero_weight_group", subject:
  "<baseline|scenario>_group:<g>"}]`; notes never block and never carry values). Still BLOCKED (`fixture_gap`): a
  portfolio with no held weight at all (`<baseline|scenario>_portfolio`) and a held group missing from the benchmark
  (`benchmark_group:<g>`).
- F2: holdings and analyst-basket weights must be unique and sum to 1 (abs tol 1e-9), never renormalized; otherwise
  `fixture_gap` `holdings_weights` (blocks `whatif` and `analyst_basket`; attribution is then `upstream_blocked`)
  or `basket_weights` (blocks `analyst_basket`). Duplicate holdings are now a block, not a 422. `whatif` and
  `analyst_basket` use the same do-nothing baseline weights.
- F3: duplicate `symbol_returns` block attribution (`fixture_gap` `return:<symbol>`); benchmark groups must be
  unique (`benchmark_groups`) with weights summing to 1 (`benchmark_weights`); either violation blocks only the
  attribution section (no 422).
- F4: groups come from `holdings`; a trade buying a new symbol needs a 0-weight holding with its group, otherwise
  `fixture_gap group:<symbol>` (stated in the tool docstring).
- F5: the blocked-run WARNING logs codes and counts only (`fixture_gap=1, upstream_blocked=1`), never subjects or
  tickers.

## 1. Capability mapping (T01)

Notebooks are references only (never run, never imported). "Provider" is the approved contract a real-path run
would use for the stage inputs; the synthetic workflow declares `provider: synthetic`, `mode: synthetic`.

| # | Tutorial capability | Engine (unchanged) | Story tool(s) | Workflow / stage | Provider contract |
|---|---|---|---|---|---|
| 1 | `portfolio/01` provider orientation, quotes, freshness | provider registry, `equity.price.quote` | none (input provenance only) | `synthetic.scenario_baskets` `scenario` stage `sources[]` (provider, mode, as-of) | `fmp_cached` (quotes) |
| 2 | `portfolio/02` single-name deep dive | `stock_analysis.run_full_analysis` | `story_single_name_analysis` (exists) | not a scenario stage; single-name track | `fmp_cached` + `sec` |
| 3 | `portfolio/03` basket x-ray and risk | `basket_lookthrough.*`, `analytics.risk` | `story_basket_effective_positions`, `story_concentration`, `story_risk_contribution`, `story_xray_evidence` | `synthetic.basket_xray`, `synthetic.lookthrough_xray` (#1342/#1348, untouched) | `sec` (N-PORT), `fmp_cached` |
| 4 | `portfolio/04` events and smart money | `events_smartmoney.merge_event_calendars` | `story_catalyst_calendar` (#1348), `story_candidate_trades` (conviction → trades) | `synthetic.lookthrough_xray` `catalysts` | `fmp_cached` |
| 5 | `portfolio/05` what-if, Brinson attribution, paper | `trade_preview.whatif_weight_diff`, `brinson.oracle.brinson_reference` | `story_whatif_diff`, `story_brinson_attribution` (exist); **new** `story_scenario_evidence` (baseline vs scenario + provenance); paper tools stay legacy-only (#1358) | **new** `synthetic.scenario_baskets` `scenario` → `scenario_table` → `checkpoint` | prices `fmp_cached`; benchmark synthetic/explicit |
| 6 | `portfolio/06` backtest and validation | `openbb_backtest` (`execute_run`, validate) | `backtest_run` etc. | none here: simulation evidence links to the Nautilus track (#1355-#1357); results carry `BackendSelection` (default `legacy`, #1358) | `fmp_cached` |
| 7 | `portfolio/07` offline recording, end-to-end | run registry, receipts, resume (#1341) | `story_run_*`, `story_artifact_*` | every workflow's `checkpoint` + artifact tables | n/a |
| 8 | `portfolio/08` analyst-recommendations basket | `basket_lookthrough.concentration` (+ look-through/construction via #1348) | `story_concentration`; **new** `story_scenario_evidence` `analyst_basket` section | `synthetic.scenario_baskets` `scenario` | `fmp_cached` (profile), `sec` (N-PORT); basket backtest vs SPY = simulation → `BackendSelection` |

fmp_cached gap check: what-if prices need `equity.price.quote` and attribution group returns need historical prices,
both in fmp_cached; **no fmp_cached gap found** for the scenario inputs.

## 2. New thin tool `story_scenario_evidence` (T02/T03)

Module `story_adapters/scenario_evidence.py` (`build_router()`), included by `compose_attribution_app` (prefix
`/api/v1/story/analytics`, path `/scenario_evidence`). Pure: calls the existing engines twice per section
(do-nothing baseline and scenario), never reimplements them; group weights/returns are sums / weight-weighted means
of the caller's per-symbol inputs (glue, documented). Policy assets (#1348 pattern): path on rule
`story-attribution-whatif`, CSV row + catalog sha, member of `platform-story-attribution`, contract schema pin.

Input: `as_of`, `mode` (`synthetic|fixture|live`), `holdings [{symbol, weight, group}]` (= do-nothing),
`prices`, `trades`, `account_size`, `symbol_returns [{symbol, return}]`, `benchmark {name, groups [{group, weight,
return}]}`, `analyst_basket [{symbol, weight}]`, `sources [{section, source, kind (market|reference|simulation),
mode, provider, as_of, backend_selection?}]`.

Output: `{as_of, mode, status: complete|partial|blocked, sections: [{section (whatif|attribution|analyst_basket),
status (ok|blocked), sources, blocks: [{code, subject}], verdict?, benchmark?}], comparisons: [{section, metric,
baseline, scenario, delta}], blocks: [...]}`. Comparisons exist only for `ok` sections; blocked sections expose
codes, never values.

Closed block vocabulary (eight codes): `fixture_gap` (missing price/return/group/benchmark/basket/sources),
`provider_mismatch` (provider not approved for the mode; e.g. `yfinance`, or `synthetic` in live mode),
`mixed_modes` (source mode ≠ request mode), `mismatched_as_of`, `as_of_unknown`, `backend_selection_missing`
(simulation source without a `BackendSelection`), `backend_not_qualified` (backend ≠ `legacy`; no capability is
qualified today, #1358), `upstream_blocked` (attribution scenario needs the what-if scenario weights).
Approved providers: `synthetic → {synthetic}`, `fixture → {fixture}`, `live → {fmp_cached, sec}`.

## 3. Independent fixture (T02) — `tests/story_adapters/fixtures/scenario_baskets_expected.json`

Hand-derived (never by running the code). Account 100,000; as-of 2026-10-30.

Holdings (do-nothing): SYN-AAA 0.50 tech @100 (500 sh); SYN-BBB 0.25 tech @50 (500 sh); SYN-CCC 0.15 energy @40
(375 sh); SYN-DDD 0.10 bonds @20 (500 sh). Trades: SYN-AAA −250 sh (−25,000); SYN-DDD +1,250 sh (+25,000); total
stays 100,000.

What-if: baseline weights .50/.25/.15/.10, HHI = .25+.0625+.0225+.01 = **0.345**, eff-N = 1/.345 = 2.898551;
scenario weights .25/.25/.15/.35, HHI = .0625+.0625+.0225+.1225 = **0.27**, eff-N = 3.703704; ΔHHI = −0.075,
verdict `diversified`.

Returns: AAA +12%, BBB +6%, CCC −4%, DDD +2%. Group r_p: baseline tech = (.5×.12+.25×.06)/.75 = .075/.75 = 0.10;
scenario tech = (.25×.12+.25×.06)/.5 = .045/.5 = 0.09; energy −0.04; bonds 0.02. Benchmark `SYN-BENCH`: tech .40 @
+8%, energy .20 @ −2%, bonds .40 @ +1%; R_b = .032 − .004 + .004 = 0.032.

Brinson-Fachler (alloc = (w_p−w_b)(r_b−R_b), sel = w_b(r_p−r_b), inter = (w_p−w_b)(r_p−r_b)):
- Baseline (w_p .75/.15/.10): R_p = .075−.006+.002 = .071; active **0.039**; allocation .0168+.0026+.0066 =
  **0.026**; selection .008−.004+.004 = **0.008**; interaction .007+.001−.003 = **0.005**.
- Scenario (w_p .50/.15/.35): R_p = .045−.006+.007 = .046; active **0.014**; allocation .0048+.0026+.0011 =
  **0.0085**; selection .004−.004+.004 = **0.004**; interaction .001+.001−.0005 = **0.0015**.
- Δ: active −0.025, allocation −0.0175, selection −0.004, interaction −0.0035.

Second case, `sell_all_energy` (base trades plus SYN-CCC −375 sh, −15,000): scenario value 85,000 = AAA 25,000 +
BBB 25,000 + DDD 1,750 sh × 20 = 35,000. Weights AAA 5/17, BBB 5/17, CCC 0, DDD 7/17; HHI = (25+25+49)/289 = 99/289
= 0.342561, eff-N 289/99 = 2.919192, ΔHHI −0.002439 (`diversified`). Groups: tech 10/17 @ .09, energy 0 (Brinson-
Fachler zero-weight convention: r_p := r_b = −.02, note `scenario_group:energy`), bonds 7/17 @ .02.
- R_p = (10×.09 + 7×.02)/17 = 1.04/17 = **0.0611765**; active = (1.04 − .544)/17 = .496/17 = **0.0291765**.
- Allocation: tech (10/17 − .4)(.08 − .032) = (3.2/17)(.048) = .1536/17; energy (0 − .2)(−.02 − .032) = **+.0104**
  = .1768/17; bonds (7/17 − .4)(.01 − .032) = (.2/17)(−.022) = −.0044/17; total .326/17 = **0.0191765**.
- Selection: tech .4(.09 − .08) = .004; energy .2 × 0 = 0; bonds .4(.02 − .01) = .004; total **0.008**.
- Interaction: tech (3.2/17)(.01) = .032/17; energy 0; bonds (.2/17)(.01) = .002/17; total .034/17 = **0.002**.
- Check: (.326 + .136 + .034)/17 = .496/17. Baseline unchanged (§3 above); Δ active −0.0098235, allocation
  −0.0068235, selection 0, interaction −0.003. Asserted with tolerance 1e-9.

Baseline zero-weight case (test only): holdings AAA .60 tech, CCC 0 energy, DDD .40 bonds; R_p = .072 + .008 = .08,
active .048, allocation .0096 + .0104 + 0 = .02, selection .016 + 0 + .004 = .02, interaction .008; note
`baseline_group:energy`.

Analyst basket: SYN-ETF-A .40, SYN-ETF-B .20, SYN-ETF-C .20, SYN-ETF-D .10, SYN-ETF-E .10 (kill-shot drop 20%).
Baseline = current holdings: HHI 0.345, top1 0.50, kill_shot 0.10; basket: HHI .16+.04+.04+.01+.01 = **0.26**,
eff-N 3.846154, top1 0.40, kill_shot 0.08; Δ HHI −0.085, Δ top1 −0.10, Δ kill_shot −0.02.

## 4. Tasks and tests

- **T01**: mapping table above; workflow `synthetic.scenario_baskets` (stages `scenario`, `scenario_table`,
  `checkpoint`) admitted through the existing registry glob / `admit_workflow`; runner `synthetic_inputs`,
  `_ARGUMENTS`, `_PURE_TOOLS`, `evidence_table` `comparisons` branch.
- **T02**: `test_scenario_evidence.py` (FastAPI `TestClient`, real engines): comparisons equal the fixture; the
  existing `story_whatif_diff` and `story_brinson_attribution` equal the same fixture independently; do-nothing
  baseline present for every section.
- **T03**: blocking tests per code (partial status, other sections still computed, blocked section has no values);
  provenance echoed; simulation source with legacy `BackendSelection` accepted and recorded. Journey
  `web/scenario_journey.py` (#1348 `xray_journey` pattern): preview → approve → start → worker → run card,
  `provider_calls == {}` (pure workflow, refused seams counted at 0), egress refused 0, artifact equals fixture.

## 5. Owner LIVE steps (real UI)

1. After merge, start the WebUI, HFP sidecar, `openbb-mcp` portfolio-ops and the jobs worker exactly as in #1342
   L6a/L6b.
2. `& $py -m openbb_agents.hermes_integration.web.web_journey --stack live --webui http://127.0.0.1:<port> --workflow synthetic.scenario_baskets`
   (Edge). Select `synthetic.scenario_baskets` → Preview (Send) → Approve → Start (Send).
3. Expect: run card `succeeded`; one evidence table (`scenario_table`) with sha256; open it: rows for `whatif`,
   `attribution`, `analyst_basket` with baseline/scenario/delta equal to §3, status `ok`, provenance
   `synthetic@synthetic@2026-10-30`. Record exit code and any mismatch.

## 6. Open questions

- Q1: Should the analyst-basket section also carry the basket backtest vs a benchmark? It is simulation-dependent;
  this PBI only records/validates `BackendSelection` provenance and leaves the run to the Nautilus track.

## Implementation notes (2026-11-28)

- Tool `story_scenario_evidence` (`story_adapters/scenario_evidence.py`), routed through `compose_attribution_app`;
  input-schema pin `bab60b29…`; live portfolio-ops profile now lists 468 tools.
- Workflow `synthetic.scenario_baskets` (3 stages: `scenario`, `scenario_table`, `checkpoint`); runner adds
  `SCENARIO_*` synthetic inputs (equal to the fixture inputs; a test guards drift), `_scenario_args`,
  `story_scenario_evidence` in `_PURE_TOOLS`, and an `evidence_table` `comparisons` branch (columns section, metric,
  baseline, scenario, delta, status, provenance `source@provider@mode@as_of`, blocks `code@subject`; a blocked section
  is one row with null values). `synthetic.basket_xray` / `synthetic.lookthrough_xray` untouched.
- Journey `web/scenario_journey.py` reuses `journey.synthetic_stack` unchanged (refusing counted seams): outcome
  `succeeded`, 3 stages, 2 artifacts (table + job record) sha-matched, `provider_calls == {}`, egress refused 0.
- Group with no portfolio holding (e.g. a scenario that sells all energy): superseded by the fix-round lead
  decision; Brinson-Fachler `w_p = 0`, `r_p := r_b` with a non-blocking `zero_weight_group` note.

## Reverse verification (Testing Rules 7/11, 2026-11-28)

Each mutation applied to production code, the named test run, the file restored; all ten failed as required.

| Mutation | Guarding test | Result |
|---|---|---|
| Baseline what-if runs with the scenario trades | `test_comparisons_equal_hand_derived_fixture` | fails |
| `mismatched_as_of` not emitted | `test_gap_or_mismatch_…[mismatched_as_of]` | fails |
| Provider approval check removed | `…[yfinance_provider]` | fails |
| `nautilus` treated as qualified | `…[simulation_on_nautilus]` | fails |
| Group return as unweighted mean | `test_comparisons_equal_hand_derived_fixture` | fails |
| Missing benchmark not blocked | `…[missing_benchmark]` | fails |
| No WARNING on blocked run | `test_all_sections_blocked_is_blocked_and_loud` | fails |
| `upstream_blocked` not emitted | `…[missing_price]` | fails |
| Runner drops the `comparisons` table branch | `test_comparison_table_shows_blocked_sections_without_values` | fails |
| Runner synthetic inputs drift (tech benchmark 0.40 → 0.45) | `test_runner_inputs_equal_the_fixture_inputs` | fails |

Fix round (2026-11-28), same procedure, all twelve failed under the mutation and passed when restored:

| Mutation | Guarding test | Result |
|---|---|---|
| Zero-weight group r_p = 0 instead of r_b | `test_scenario_selling_a_whole_group_uses_zero_weight_convention` | fails |
| `zero_weight_group` notes dropped | `test_baseline_zero_weight_group_is_a_note_not_a_block` | fails |
| Empty scenario portfolio not blocked | `…[scenario_sells_everything]` | fails |
| Held group missing from benchmark not blocked | `…[held_group_not_in_benchmark]` | fails |
| Basket weights not validated | `…[basket_weights_not_one]` | fails |
| Weight check ignores duplicates | `…[duplicate_basket_symbol]`, `test_holdings_must_be_a_portfolio[duplicate_symbol]` | fails |
| Holdings weights not validated | `test_holdings_must_be_a_portfolio` | fails |
| Duplicate `symbol_returns` not blocked | `…[duplicate_symbol_return]` | fails |
| Duplicate benchmark groups not distinguished | `…[duplicate_benchmark_group]` | fails |
| Benchmark weight sum not validated | `…[benchmark_weights_not_one]` | fails |
| WARNING logs subjects again | `test_blocked_warning_logs_codes_and_counts_only` | fails |
| Analyst-basket baseline differs from what-if baseline | `test_whatif_and_analyst_basket_share_the_do_nothing_baseline` | fails |
