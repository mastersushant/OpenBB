# Plan: HFP-P10 core look-through, risk attribution and catalysts (#1348)

Base `origin/portfolio` @ `09fcf283a`. Branch `feat/hfp-lookthrough-xray-gh-1348`. Parent #1327 (HFP-F05).
Requirements PF-06 (primary), PF-03. Sources: `docs/Specs/gh-1312-hermes-financial-planning/spec.md` PF-06 and W1,
`research.md` §3 (notebooks `portfolio/03` x-ray and risk, `portfolio/05` attribution), plans of #1340, #1341, #1342.
Synthetic data only. No live DB, no live FMP call in tests, no notebook.

## Lead decisions (final, 2026-11-28)

- First commit `specs/gh-1348-hfp-lookthrough-xray/plan.md` with a "Lead decisions" section copying these bullets; then implement T01–T03.
- Do NOT reimplement financial engines: map the existing look-through, concentration, risk-attribution and catalyst engines/adapters to notebook-free workflow inputs. Extend the existing `synthetic.basket_xray` workflow (or add one sibling workflow manifest through the same catalog/admission path) rather than building a parallel runner.
- T01: independent fixtures — expected concentration/attribution values hand-computed from a small synthetic basket (round numbers, synthetic tickers like `SYN-*`), recorded once as JSON with the derivation explained; never derive expected values by running the code under test.
- T02: normalize as-of dates and coverage metadata across attribution and catalyst evidence: every artifact carries as-of per source, coverage ratio, and an explicit closed-vocabulary limitation list (missing constituents, mismatched dates, absent provider data). Missing data must surface as a visible limitation — never filled with invented values, zero, or forward-filled silently (loud empties per Testing Rule 3).
- T03: exercise the combined x-ray through the Hermes workflow path (the in-process journey/probe pattern from #1342, synthetic data, provider seams refused or fixture-backed, `provider_calls` asserted) — no notebooks, no live FMP calls, no live DBs (`openbb_fmp_cache_test`/`openbb_fmp_cache` are off-limits). Rendering in the real UI is an owner LIVE step: write exact steps in the plan; extend the existing run-card/artifact display only if needed and only through the #1342 closed-vocabulary card builder.
- Catalyst data: if an engine needs provider data, use fixture-backed seams in tests; real-path checks use fmp_cached only; if an endpoint is missing in fmp_cached, follow the CLAUDE.md fallback rule but do NOT file a new issue yourself — report it to the lead.
- Reverse-verify each load-bearing test (Testing Rules 7/11) and report evidence.
- Q1 (lead, final): Brinson attribution stays with HFP-P12 (#1351); not in this PBI.
- Q2 (lead, final): if adding the N-PORT filing period to `story_basket_effective_positions` output is purely
  additive (new optional field; existing fields unchanged) and only requires updating its contract schema pin, do it
  here so look-through as-of is known; otherwise keep `as_of_unknown` and record the follow-up. Never change existing
  field meanings.
- Q3 (lead, final): defer limitation codes on the run card; the evidence table view is enough unless the owner's
  LIVE step shows otherwise.
- Keep: no reimplemented engines; the three tools in `story_adapters/xray_evidence.py`; sibling workflow
  `synthetic.lookthrough_xray` through the existing registry/admission (`synthetic.basket_xray` and its #1342 tests
  untouched); policy-asset edits as listed in §1; closed six-code vocabulary; excluded names visible with null
  contribution; no forward-fill; loud-empty warning; fixture-backed counted seams, zero egress; expected values only
  from the hand derivations.

## 1. Engine to workflow mapping (T01)

| PF-06 part | Existing engine (unchanged) | MCP tool | Status |
|---|---|---|---|
| Look-through | `openbb_portfolio_intel.analytics.basket_lookthrough.effective_positions` | `story_basket_effective_positions` (`story_adapters/analytics.py`) | exists; N-PORT via seam `_nport_rows` |
| Concentration | `basket_lookthrough.concentration` | `story_concentration` | exists, pure |
| Risk attribution | `openbb_portfolio_intel.analytics.risk` `portfolio_volatility`, `marginal_var`, `component_var` (Euler split, same parametric z as `risk_router.metrics`) | **new** `story_risk_contribution` | pure over caller-supplied return series (the `risk_router.metrics` "pre-computed returns_source" contract) |
| Catalysts | `analytics.events_smartmoney.merge_event_calendars` + `routers.events_router._row_to_event` / `_fetch_calendar` (`obb.equity.calendar.*`, `provider="fmp_cached"`) | **new** `story_catalyst_calendar` | provider read through one seam `_calendar_rows(kind, start, end)`; explicit `as_of` replaces `date.today()` so runs are reproducible |
| Coverage / as-of (T02) | none (metadata only, no financial math) | **new** `story_xray_evidence` | pure merge of the four stage outputs |
| Brinson attribution | `analytics.brinson.oracle` | `story_brinson_attribution` (exists) | not wired here: needs a benchmark; belongs to the `portfolio/05` what-if/attribution workflow (HFP-P12). Open question Q1. |

fmp_cached covers `CalendarEarnings`, `CalendarDividend`, `CalendarSplits` (`providers/fmp_cached/openbb_fmp_cached/__init__.py`
lines 425-427): **no fmp_cached gap**.

New tools live in one module `story_adapters/xray_evidence.py` (`build_router()`), included by the existing
`compose_story_analytics_app` (same `/api/v1/story/analytics` prefix), so `app.py` and `capability_inventory.py`
need no new wiring. Policy: add the three POST paths to rule `story-basket-analytics` (`provider_read`,
portfolio-read/ops), three rows to `capability_policy_operations.csv` (and its sha in `capability_policy.json`), three
members to `platform-story-analytics`, and their schema pins to `tests/story_adapters/contract_schema_pins.json`.

Sibling workflow `hermes_integration/workflows/synthetic.lookthrough_xray.workflow.json` (same registry glob, same
`admit_workflow`; `synthetic.basket_xray` and its #1342 tests stay untouched). Stages: `effective` →
`concentration`; `risk`; `catalysts`; `xray` (needs all four); one `story_artifact_table` per analysis stage
(`effective_table`, `concentration_table`, `risk_table`, `catalysts_table`, `xray_table`); `checkpoint`.
Runner: `synthetic_inputs("synthetic.lookthrough_xray")`, `_ARGUMENTS` builders for the three new tools,
`_PURE_TOOLS` += `story_risk_contribution`, `story_xray_evidence` (`story_catalyst_calendar` is a provider read and
is not recomputed on resume; it is reused from its checkpoint like a side-effecting stage), `evidence_table`
branches for `contributions`, `events` and `sections` lists.

## 2. Independent fixture (T01) — `tests/story_adapters/fixtures/lookthrough_xray_expected.json`

Inputs (all synthetic, as-of `2026-11-27`):

| Holding | Class | Weight | N-PORT seam | Daily return series (8 obs) | Series as-of |
|---|---|---|---|---|---|
| SYN-ETF | equity fund | 0.40 | Syn Alpha Inc 0.50, Syn Beta Corp 0.30, Syn Gamma Ltd 0.20 | 0.010 × r1 | 2026-11-27 |
| SYN-A | single name | 0.25 | — | 0.016 × r2 | 2026-11-27 |
| SYN-B | single name | 0.05 | — | 0.060 × r3 | 2026-11-27 |
| SYN-GLD | commodity trust | 0.15 | — (opaque by design) | 0.020 × r4 | 2026-11-27 |
| SYN-NOFILE | equity fund | 0.15 | raises `NportUnavailable` | 0.010 × r1 | **2026-11-20** |

r1..r4 = rows 2-5 of the Sylvester Hadamard H8 (`+-+-+-+-`, `++--++--`, `+--++--+`, `++++----`): zero mean,
mutually orthogonal, so the sample covariance (ddof=1) is diagonal with variance `8 s² / 7`.

Derivations (by hand):

- Effective positions: SYN-ETF 0.40 × (0.50, 0.30, 0.20) = Alpha 0.20, Beta 0.12, Gamma 0.08; others at face weight.
  Ranked: SYN-A 0.25, Syn Alpha Inc 0.20, SYN-GLD 0.15, SYN-NOFILE 0.15, Syn Beta Corp 0.12, Syn Gamma Ltd 0.08,
  SYN-B 0.05; sum 1.00. `non_nport` = [SYN-NOFILE]; `opaque` = SYN-GLD (commodity trust), SYN-NOFILE.
- Concentration: HHI = 0.0625 + 0.04 + 0.0225 + 0.0225 + 0.0144 + 0.0064 + 0.0025 = **0.1708**; effective-N =
  1/0.1708; top1 **0.25** (SYN-A), top5 = 0.25+0.20+0.15+0.15+0.12 = **0.87**, top10 **1.00**; kill-shot (20 %) =
  0.25 × 0.20 = **0.05**.
- Look-through coverage = 1 − weight of funds with unknown constituents = 1 − 0.15 = **0.85**.
- Risk attribution: SYN-NOFILE is excluded (series as-of 2026-11-20 ≠ 2026-11-27; never forward-filled). Covered
  weight **0.85**. With a diagonal covariance, component share_i = w_i² s_i² / Σ w_j² s_j². w·s: ETF 0.004, A 0.004,
  B 0.003, GLD 0.003 → squares ×1e-6: 16, 16, 9, 9 (Σ 50). Shares **0.32, 0.32, 0.18, 0.18**. Covered σ_p² = (8/7) ×
  50e-6 → σ_p = 0.02/√7; covered VaR95 = z × σ_p with z = 1.6448536269514722 (standard-normal table, 95 %). Component
  VaR_i = share_i × VaR95 (Euler identity).
- Catalysts (window 2026-11-27 .. 2026-12-27): earnings feed rows SYN-B 2026-12-03, SYN-A 2026-12-10, SYN-ZZZ
  2026-12-05 (not held → dropped by the engine); dividend feed raises (absent provider data); splits feed empty.
  Timeline: [SYN-B earnings 2026-12-03, SYN-A earnings 2026-12-10]. Coverage = feeds read / requested = 2/3.
- Expected limitations (closed vocabulary): `missing_constituents` SYN-NOFILE (look-through),
  `opaque_position` SYN-GLD (look-through), `mismatched_as_of` N-PORT SYN-ETF (look-through: after Q2 the fixture's
  N-PORT rows carry period 2026-09-30, which differs from the x-ray as-of 2026-11-27; a fund with no period still
  reads `as_of_unknown`, covered by its own test), `mismatched_as_of` SYN-NOFILE (risk), `provider_data_absent`
  dividend (catalysts). Overall status `partial`; `coverage_min` = 2/3 (catalysts).

## 3. Coverage / as-of schema (T02) — `story_xray_evidence` output

```
{"as_of": "YYYY-MM-DD", "status": "complete" | "partial", "coverage_min": float,
 "sections": [{"section": "lookthrough" | "concentration" | "risk_attribution" | "catalysts",
               "sources": [{"source": str, "as_of": "YYYY-MM-DD" | null}],
               "coverage": float, "limitations": [Limitation]}],
 "limitations": [Limitation]}          # flat union, same objects
Limitation = {"code": LimitationCode, "section": str, "subject": str}
LimitationCode = missing_constituents | opaque_position | mismatched_as_of | as_of_unknown
                 | provider_data_absent | missing_returns
```

Rules: a source whose as-of differs from the x-ray as-of adds `mismatched_as_of`; a source with no as-of adds
`as_of_unknown`; `status` is `complete` only with zero limitations; a section with non-empty input and an empty
result logs a WARNING (Testing Rule 3). No value is filled, zeroed or forward-filled; excluded names appear as rows
with `null` contribution.

## 4. Tasks and tests

- **T01**: fixture JSON above; `test_xray_evidence.py` (adapter tests through FastAPI `TestClient` + the real
  engines): effective/concentration/risk/catalyst values equal the fixture; `missing_returns` (symbol absent) and
  mismatched as-of excluded, never filled; seam contract test (`_calendar_rows` rows carry `symbol`, `date`).
- **T02**: `story_xray_evidence` schema/vocabulary tests (unknown code rejected; complete vs partial; caplog
  loud-empty assertion).
- **T03**: `web/xray_journey.py` `run_xray_journey()` reusing `journey.synthetic_stack` with fixture-backed seams
  (counted) instead of refused ones; preview → approve → start → worker → run card; asserts outcome `succeeded`,
  11 stages, artifacts sha-matched, `provider_calls` == {`_nport_rows`: 2, `_calendar_rows`: 3}, egress refused 0,
  and the x-ray artifact's limitations equal the fixture. Admission test with live pins.
- Reverse verification (each load-bearing test): forward-fill SYN-NOFILE's series → risk test fails; drop the
  `mismatched_as_of` emission → evidence test fails; swallow the dividend failure as an empty feed → catalyst test
  fails; renormalize covered weights → share test fails.

## 5. Owner LIVE steps (real UI)

1. After merge, in the #1342 qualification home: start the WebUI, the HFP sidecar, `openbb-mcp` portfolio-ops and the
   jobs worker exactly as in #1342 L6a/L6b.
2. `& $py -m openbb_agents.hermes_integration.web.web_journey --stack live --webui http://127.0.0.1:<port> --workflow synthetic.lookthrough_xray`
   (Edge). Select `synthetic.lookthrough_xray` → Preview (Send) → Approve → Start (Send).
3. Expect: run card `succeeded`, five evidence tables listed with sha256; open the `xray_table` artifact: one row per
   section with as-of, coverage and limitation codes. Live seams make real SEC/fmp_cached calls for synthetic
   tickers, so N-PORT `SYN-ETF` is expected to read `missing_constituents` and the calendar to be empty with
   coverage 1.0: the point of the live step is rendering, not the values. Record exit code and any mismatch.

## 6. Open questions

- Q1: Brinson attribution (`story_brinson_attribution`) needs a benchmark; recommend it stays with HFP-P12 (`portfolio/05`).
- Q2: N-PORT filing period is not returned by `story_basket_effective_positions`, so look-through as-of is
  `as_of_unknown`. Adding it changes that tool's pinned schema (`synthetic.basket_xray`, capability catalog,
  contract pins); recommend a follow-up.
- Q3: Should the run card show limitation codes (via the #1342 `_code` card builder, read from the `xray` artifact)?
  Recommended only if the LIVE step shows the table view is not enough.

## Implementation notes (2026-11-28)

- **Q2 done, purely additive.** `_nport_rows` rows gain `period_ending` (from the SEC result's
  `results_metadata.period_ending`); the engine ignores the extra key. `EffectivePositionsResponse` gains
  `nport_as_of: [{symbol, period_ending}]` (default `[]`). Input schema and every existing pin unchanged
  (`story_basket_effective_positions` stays `b52c70ae…`); `synthetic.basket_xray` untouched.
- **Deviation: `story_catalyst_calendar` is in `_PURE_TOOLS`.** Plan-started runs go through the runner's resume
  path, and a reused-but-not-recomputed catalyst stage would leave the `xray` stage without its input. With the
  explicit `as_of` the read is reproducible; a changed calendar fails resume (`resume_output_mismatch`), the same
  guard `story_basket_effective_positions` (also a provider read) already has.
- `_calendar_rows` maps each provider model's date field (`report_date`, `ex_dividend_date`, `date`) to `date`
  and coerces datetimes to dates. Finding for the lead: `routers/events_router._row_to_event` reads `row.date`, which
  the standard earnings and dividend models do not have (they use `report_date` / `ex_dividend_date`), so
  `obb.portfolio_intel.events.timeline` silently drops all earnings and dividend rows. Not fixed here (no engine
  change); the seam contract test guards the new path.
- Concentration section: source `effective_positions` at the x-ray as-of, coverage = look-through coverage; it
  inherits (does not duplicate) the look-through limitations. Risk sources are `returns:<symbol>`, catalysts
  `calendar:<kind>`, look-through `nport:<fund>`; limitations are deduplicated per (code, subject) within a section.
- Journey: 6 artifacts per run (5 evidence tables + the job's own `story.workflow_run-*` record, which is where the
  11 stage results are read from).

## Handoff (2026-11-28, context budget)

Status (update): T01-T03 implemented and committed on this branch (see git log); Q2 done additively; Q3 deferred.
Remaining: owner LIVE steps §5; lead-side review gates. Original status: plan and design complete; implementation
**not started** (the context budget of this session was spent on discovery). Next agent: implement T01-T03 exactly as above, starting from `story_adapters/xray_evidence.py`, the
fixture JSON in §2 and the policy/pin updates in §1. Verified facts to reuse: the live portfolio-ops profile has 464
tools; `synthetic.basket_xray` schema pins come from `workflow_admit.live_tool_hashes()`; traceability
(`notebook_guide/traceability.py` `WORKFLOW_STORY_MAP`) is optional and can map `effective`/`concentration` to
`portfolio/03` later.
