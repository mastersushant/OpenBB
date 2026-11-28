# Plan: cut over qualified simulation and paper consumers (#1358, HFP-P18)

Status: T01 + T02 implemented on `feat/hfp-consumer-cutover-gh-1358` (base `origin/portfolio` @ `58a9f8ce6`); T03 deferred.
Parent #1330 (HFP-F08). Dependencies: HFP-P17 (#1357, merged), HFP-P04 (#1341, merged). Requirements BT-03, PF-08, PF-17.
Design sources: `docs/Specs/gh-1312-hermes-financial-planning/spec.md` §9.1 (BT-03), `plan.md` §3.3 gates 5–6;
predecessor plans `specs/gh-1355-*`, `specs/gh-1356-*` (D1: the default flips at P18), `specs/gh-1357-*` (D6), `specs/gh-1341-*`.
Synthetic data only. No brokerage capability, no broker credentials, no network order path.

## Lead decisions (2026-11-28, final)

- Scope of THIS dispatch: write `specs/gh-1358-hfp-consumer-cutover/plan.md` (with a "Lead decisions" section copying these bullets) and implement T01 and T02. T03 (retiring redundant simulator paths) is DEFERRED: the Nautilus runtime is not yet live-qualified (#1355 T01-L, #1356 T03-L, #1357 T03-L pending), so remove NO simulator code paths now; T03 in the plan should list the retirement candidates and the evidence gate that unlocks each.
- T01: inventory every consumer of simulation/backtest results (REST/MCP routes, techtrade validate/tune/plan, portfolio_intel paper/replay, notebooks only as references) with their semantics (fills, costs, settlement, paper ledger, op ids). Qualify the TechTrade case alongside the independent portfolio cases using the existing synthetic/independent fixtures — agreement with the legacy engine is diagnostic, not an oracle.
- T02: capability-by-capability backend selection (per consumer + capability), with an operator-controlled rollback switch that uses existing configuration/approval mechanisms (no new approval surface, no env flags the agent can set). Default for every consumer stays the LEGACY backend until that capability is marked qualified by recorded evidence; Nautilus is opt-in per capability. Every result records the chosen backend. No silent fallback: an unavailable/unqualified Nautilus capability fails closed with a clear code, never silently uses legacy, and a rollback never replays or duplicates paper effects. Paper ledgers and operation IDs stay distinct per backend; existing paper approvals are preserved and re-checked; no brokerage capability, no broker credentials, no network order paths.
- Tests: consumer cutover/replay matrix with approval mismatch, duplicate delivery and rollback fixtures (synthetic data only). Reverse-verify each load-bearing test (CLAUDE.md Testing Rules 7/11) and report evidence.
- Fix round 1 - F1: `rollback=true` is valid together with `default: nautilus`; the validator clause was dropped (it made one rollback invalidate the whole file). `default: nautilus` still needs `qualified` + evidence + `opt_in`.
- F2: `_tearsheet_nautilus(..., *, selection)` is keyword-only (pylint R0917).
- H1: policy read errors report only the file name, `strerror` and errno; never the absolute path.
- H2: the pin and policy-validation tests moved to `test_cutover_policy.py` (no worker skip); worker-dependent tests stay in `test_cutover.py`.
- H3: the policy cache is keyed by `(st_mtime_ns, st_size)`; a rollback edit applies without a restart (section 2.5).
- H4: an AST scan test asserts no techtrade/portfolio_intel/story paper module imports the nautilus adapter, cutover or worker.
- CI: `techtrade/validation/backtest_bridge.py` ruff findings (I001, 6x UP037) fixed.

## 1. T01 — consumer inventory and semantics

Paths relative to `openbb_platform/extensions/`. "Selection point" = where a backend choice can be made today.

| Consumer id (policy key) | Entry | Capability | Engine / fills / costs / settlement | Paper ledger / op ids | Nautilus today |
|---|---|---|---|---|---|
| `backtest.run` | `backtest/.../routers/run_router.py::run` → `execute_run` (REST `/api/v1/backtest/run`, MCP analytics tool, golden CLI) | `run` | legacy: vectorized (target weight × equity, fractional) or event (`_run_ledger`, next-bar open, no settlement, Decimal via float `_round_money`); nautilus: reviewed `buy_and_hold`/`target_weight_rebalance`, whole shares, T+1/T+2 settled cash, sell-first staging, zero / taker-bps fees | none (pure compute); result `provenance` | opt-in (`backend` param or `config.backend`), fake runtime only; native LIVE pending |
| `backtest.sweep` | `run_router.py::sweep` | `sweep` | legacy vectorized grid (no trial ids); nautilus `experiment.run_sweep` with trial ledger under `runs_root` | experiment ledger (nautilus only), keyed by dataset-independent spec | opt-in (`config.backend`) |
| `backtest.validate` | `validate_router.py::validate` | `validate` | legacy F1–F6 statistics (#1357 D6, unchanged); nautilus selection-aware DSR/PBO, PBO `None` when undefined | experiment ledger (nautilus only) | opt-in |
| `backtest.tearsheet` | `validate_router.py::tearsheet` | `tearsheet` | legacy engine run + `build_tearsheet`; nautilus `execute_run` + same builder | none | opt-in |
| `backtest.reconcile` | `run_router.py::reconcile` | `reconcile` | legacy event (reference) vs vectorized; nautilus reference vs legacy event, `diagnostic_only`, `strict=True` rejected | none | opt-in (diagnostic) |
| `story.backtest` | `mcp_server/.../story_job_kinds.py::run_backtest` → `run_router.run` | `run` | as `backtest.run`; payload `BacktestPayload` (`extra="forbid"`, backend only via `config.backend`) | `SubmissionLedger` PK `(principal, operation_id)` + `payload_digest`; `JobService` dedupe; `max_attempts=1` | opt-in via `config.backend` |
| `techtrade.validate_plan` | `techtrade/.../validation/backtest_bridge.py::validate_plan` (`obb.techtrade.validate`, `story.validate`, snapshot adapters) → `validate_router.validate` | `validate` | legacy event engine with entry-point plugin `techtrade_confluence` (entry / stop / target) | `TradePlan.validation` attached in memory | **unavailable**: `techtrade_confluence` is unreviewed (#1356 D7) |
| `techtrade.tune` | `techtrade/.../tuning/tune_router.py` → tuneta (100 trials) → `validate_plan` | `validate` | as above; tuneta trials never reach DSR (#1357 F6) | none | **unavailable** |
| `story.paper.techtrade` | `mcp_server/.../story_adapters/paper.py` (`submit_batch`/`record_fill`/`cancel_order`) → techtrade `PaperEngine` | `paper_fill` | no simulation: operator-recorded fills, FIFO realized P&L, cash debit/credit | per-sandbox `techtrade.sqlite`; `story_paper_requests UNIQUE(principal, operation_id)`; HMAC `SIGNED_FIELDS` v1; LOK replay (#1341) | **unavailable** (no Nautilus paper capability; needs separate scope, spec §9.1) |
| `story.paper.portfolio` | `paper.py` + `paper_portfolio.py::submit_order` → portfolio_intel `paper/fills.py` | `paper_fill` | market/limit at the approved quote, 5 bps slippage, account `commission_model`, quote-age checks | per-sandbox SQLite account / lots / append-only ledger; same request ledger and approvals | **unavailable** |
| (not routed) `techtrade.simulate` | `techtrade/.../engine/plan_router.py::simulate` → `execution/broker.py::PaperBroker` | `paper_fill` (plan simulation) | market at bar open, stop/limit intrabar touch, adverse 5 bps slippage, per-share commission | none | no selection point; T03 candidate |
| (not routed) portfolio paper REST | `portfolio_intel/.../paper/{fills,ledger,accounts}.py`, `execution/simple_fill.py` (backtest `Broker` protocol, market only) | `paper_fill` | as `story.paper.portfolio` | portfolio_intel stores | no selection point |
| (not routed) order sink | `techtrade/.../execution/order_sink.py` (`PaperOrderSink` CSV/XLSX file drop) | none (no fills) | n/a | batch files | out of scope: not a simulator, no network path |
| references | notebooks `portfolio{,_yfinance}/06,07,08`, `techtrade/01,04,05` | — | keyword calls to `run`/`sweep`/`validate`/`tearsheet` | — | unchanged; consume `backtest.*` |

### 1.1 Qualification matrix (TechTrade case alongside the independent portfolio cases)

Evidence = independent hand-computed literals (`backtest/tests/unit/nautilus/fixtures/cash_cases.json`, `"source":"hand-computed"`,
no regeneration path) on a **qualified** runtime. Legacy agreement is recorded as diagnostic only (`reconcile` with `diagnostic_only=true`).

| Case | Reviewed strategy | Fixture | Fake runtime (CODE) | Native runtime (LIVE) | Status |
|---|---|---|---|---|---|
| buy-and-hold (C1 next_open, same_close, booking ties, taker fee) | `buy_and_hold@1.0.0` | `cash_cases.json` | pass (`test_cash_cases_facade.py`) — unqualified by construction | pending #1355 T01-L / #1356 T03-L | not qualified |
| periodic target-weight rebalance (C2 T+1, C3 T+2) | `target_weight_rebalance@1.0.0` | `cash_cases.json` | pass — unqualified | pending | not qualified |
| TechTrade entry / stop / target | none (`techtrade_confluence` unreviewed, D7) | none independent; legacy-only behaviour pinned by techtrade suites | n/a | n/a | **blocked**: needs a reviewed strategy + hand-computed case (follow-up PBI) |
| sweeps / validate folds | as above | `tests/unit/validation/` reference matrices (#1357 T02) | pass — unqualified | #1357 T03-L | not qualified |

Consequence: **no capability is qualified today**, so every policy entry keeps `default: legacy` and `qualified: false`. The policy
loader refuses `default: nautilus` without `qualified: true` and non-empty evidence (§2).

## 2. T02 — capability-by-capability selection and rollback

### 2.1 Policy (the operator control)
`backtest/openbb_backtest/cutover_policy.json` — a checked-in, reviewed configuration file (the existing approval mechanism is
the reviewed commit + local CI gate; no new approval surface). Its canonical sha256 is pinned in
`tests/unit/test_cutover.py::POLICY_SHA256`, so any change (cutover or rollback) fails CI until a reviewer updates the pin.
Entries are keyed by `(consumer, capability)`:

| Field | Values | Rule |
|---|---|---|
| `nautilus` | `opt_in` \| `unavailable` | `unavailable` ⇒ an explicit nautilus request fails closed `capability_unavailable` |
| `default` | `legacy` \| `nautilus` | `nautilus` requires `qualified: true`, non-empty `evidence`, `nautilus: opt_in` (`rollback` may be set alongside it) |
| `qualified` | bool | `true` requires non-empty `evidence` |
| `evidence` | list of references (issue / commit / artifact sha) | recorded, never inferred |
| `rollback` | bool | operator switch: the capability runs legacy by default and an explicit nautilus request fails closed `capability_rolled_back` (never silently legacy) |

`paper_fill` entries can never be `opt_in` (no Nautilus paper capability without separately approved scope). An unknown
consumer or capability fails closed `unknown_consumer`. A malformed policy fails closed `policy_invalid` on every selection.

### 2.2 Selection
`router_helpers.select_backend(backend, config, capability)` replaces the five `resolve_backend` call sites:
requested = param, then `config.backend`; consumer = the innermost-unset `cutover.consumer_scope(...)` context
(outermost scope wins; default `backtest.<capability>`); then `cutover.decide(...)`:
- requested `nautilus`: allowed only when the entry is `opt_in` and not rolled back; else `CutoverPolicyError(reason=...)`.
- requested `legacy`: always allowed (legacy is the default authority until cutover).
- nothing requested: the entry's `default` (policy-sourced, `source="default"`).
- `OPENBB_BACKTEST_DEFAULT_BACKEND` (the old env-driven setting) may only equal `legacy`; any other value fails closed
  `unreviewed_default_override`, so no environment variable can flip a default.
The consumer is set in code (`contextvars`), never from a request body, so a caller cannot pick a more permissive consumer.
Scopes: `story.backtest` (story_job_kinds.run_backtest), `techtrade.validate_plan` (backtest_bridge), `techtrade.tune` (tune_router).

### 2.3 Recording
New `BackendSelection{backend, source, consumer, capability, policy_sha256, rollback}`; `RunProvenance.selection` and an
optional `backend_selection` on `SweepResult`, `ValidationReport`, `ReconciliationReport`, `TearSheet` (all default `None`,
additive). Every routed result records the selection.

### 2.4 Paper effects, operation ids and approvals
- Paper consumers are legacy-only and `unavailable` for Nautilus; paper input schemas (`SandboxCreate`, `Prepare`, action models)
  stay byte-identical and have no backend input, so `SIGNED_FIELDS` v1 and every existing approval are unchanged and still
  re-checked at apply (signature, arguments, expiry, manifest, sandbox).
- A future Nautilus paper book must be a distinct sandbox (`engine` value) with its own SQLite ledger; the sandbox id is signed,
  so a request is bound to one backend's ledger. Operation ids are per principal: reuse against another sandbox/payload is 409.
- Story jobs: an explicit backend is part of `payload_digest`, so the same operation id with another backend is a 409. A
  re-delivered operation id after a rollback returns the first job and its recorded backend (no re-run, no legacy replay); a new
  operation under a rolled-back capability fails closed.

### 2.5 Operator rollback
To roll a cut-over capability back, set only `"rollback": true` on its entry (leave `default`, `qualified` and `evidence`
as they are) and update the `POLICY_SHA256` pin in the same reviewed commit. That entry alone then runs legacy by default and
refuses an explicit nautilus request (`capability_rolled_back`); every other consumer is unaffected. No process restart is
needed: the policy cache is keyed by the file's `(st_mtime_ns, st_size)`, so an edited file is re-read on the next decision, and
the `policy_sha256` recorded on a result is that of the file actually loaded. A malformed edit fails closed (`policy_invalid`)
for every consumer until fixed.

## 3. T03 — retirement candidates (DEFERRED; remove nothing now)

| Candidate | Unlock gate (all required) |
|---|---|
| `engine/event_driven.py::_run_ledger` broker/fill path for reviewed strategies | #1355 T01-L + #1356 T03-L native golden pass; policy entries `backtest.run`/`story.backtest` qualified with evidence and default `nautilus` for ≥1 release with no rollback; historical replay of recorded legacy results kept (versioned) |
| legacy `sweep` grid path | #1357 T03-L bench; `backtest.sweep` qualified; vectorized kept only if benchmarks justify it as labelled screening (revalidated on Nautilus) |
| legacy validate statistics F1–F6 | #1357 D6 `type-bug` filed (owner confirmation pending); `backtest.validate` + `techtrade.validate_plan` qualified; tune passes `external_trials` |
| `techtrade_confluence` on legacy event engine | reviewed TechTrade entry/stop/target strategy + independent hand-computed case + native pass |
| techtrade `PaperBroker` (`obb.techtrade.simulate`) | a reviewed Nautilus plan-simulation capability with intrabar-ambiguity policy; separate PBI |
| paper fill engines (techtrade `PaperEngine`, portfolio `paper/fills.py`) | separate approved paper scope (spec §9.1); never retired by this PBI |

## 4. Tests (synthetic only)
`backtest/tests/unit/test_cutover.py` (policy validation, selection matrix, rollback, env override, pin, recording),
router cases in the same file (spy: legacy never called on a fail-closed nautilus request), techtrade consumer scope test,
`mcp_server/tests/story_adapters/test_jobs_cutover.py` (duplicate delivery + rollback with a real `run_backtest`).

## 5. Open questions for the lead
- Q1: wiring the paper adapters to record `sim_backend` once a Nautilus paper capability exists (needs separate scope).
- Q2: who may edit `cutover_policy.json` (CODEOWNERS-style rule) — today the sha pin + review is the control.

## 6. Implementation evidence (this dispatch)
- Tests: `backtest/tests/unit/test_cutover.py` (31), `techtrade/tests/unit/test_cutover_consumers.py` (4),
  `mcp_server/tests/story_adapters/test_jobs_cutover.py` (4); backtest unit + worker suites, techtrade unit, mcp_server
  unit green except failures that also fail on `origin/portfolio` code (env: fmp_cached registrations, `openbb_agents` absent,
  techtrade bear golden x4, mysql snapshot x2).
- Reverse verification: 14 production mutations (rollback refusal, unavailable refusal, env override, evidence/qualified/paper
  validators, consumer scope ignored, silent legacy fallback, selection not recorded, innermost scope, bridge/tune/story scopes
  removed, nautilus selection dropped) each made its guarding tests fail; all restored.
- The story duplicate-delivery test characterises the existing `SubmissionLedger` (#1341); it is not mutation-guarded here.
