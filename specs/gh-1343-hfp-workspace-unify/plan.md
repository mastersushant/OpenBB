# Plan: HFP-P06 unify Workspace conversation and private metric display (#1343)

Base `origin/portfolio` @ `09fcf283a`. Branch `feat/hfp-workspace-unify-gh-1343`. Parent #1325 (HFP-F03). PF-16
(primary), PF-18, PF-25. Sources: `docs/Specs/gh-1312-hermes-financial-planning/spec.md` §6 (Workspace `/query`,
metric references), `plan.md` §3.1 (Workspace `/query` cutover) and §4 (output separation, `PrivateMetricRef`);
`specs/gh-1342-hfp-web-vertical-slice/plan.md` (sidecar, guard, cards, `live_story_principal`); `projection.py`
(#1339: `HFP_PROJECTION_ID_KEY`, `opaque_id`, `METRIC_NAMES`, `scan_text`). Synthetic data only.

## Lead decisions (final, 2026-11-28)

- First commit `specs/gh-1343-hfp-workspace-unify/plan.md` with a "Lead decisions" section copying these bullets; then
  implement T01–T03.
- T01: the Workspace production query contract is NOT proxied to Hermes in this PBI. Explicitly disable unqualified
  query delegation: the endpoint fails closed with a clear closed-vocabulary code (e.g. `query_delegation_disabled`)
  and records why; design (in the plan) the future proxy-to-Hermes path behind a qualification flag that is reviewed
  configuration, not env/agent-settable. No silent fallback to any other LLM/copilot.
- T02: metric tokens bind principal + run_id + artifact_id + field (closed field vocabulary) with HMAC (reuse the
  existing projection key mechanism, no new secret source), short expiry, and single-principal scope; the browser
  hydrates exact private values through an authorized UI request (loopback, same origin/CSRF/token rules as the #1342
  sidecar — reuse its security layer rather than writing a new one). Deny arbitrary paths, unknown fields, other
  principals' runs, expired/forged tokens, and any request from an external copilot path. Both UIs (Hermes WebUI
  cards and Workspace) refer to the same run id.
- T03: prove hydrated values never re-enter chat memory, telemetry, logs, or external widget context: tests that
  capture logs/telemetry/MCP tool results/agent-visible payloads and assert the exact values (synthetic sentinels)
  never appear; the agent only ever sees tokens/ids/codes.
- Synthetic data only (sentinel values). No real holdings, no live DBs, no private files. Live Workspace browser
  acceptance is an owner LIVE step: write exact steps in the plan; implement any automatable local browser test only
  if it runs fully on loopback with synthetic data (reuse the #1342 browser-tier fixtures/pattern; `HFP_WEBUI_DIR` =
  the multi-lora `external/hermes-webui` checkout, read-only). If the Workspace frontend lives in a submodule, do NOT
  modify the submodule; keep changes to this repo's backend and document what the frontend needs.
- Reverse-verify each load-bearing test (CLAUDE.md Testing Rules 7/11) and report evidence.
- Fix round (lead, 2026-11-28): F1 `web/journey.py` reports only agent modules newly imported during the run
  (`sys.modules` snapshot diff), so a shared pytest process that already holds `openai` stays green.
- F2: `hfp.js` hydrates only when a card's metric handle set changed since its last render; unchanged sets keep
  the shown values and never re-post `/metrics/hydrate`.
- F3: whole-request hydrate codes (`metric_store_unconfigured`, `metric_store_unavailable`,
  `projection_key_unconfigured`, `projection_key_in_repo`) are in the JS `KNOWN` set.
- F4: portfolio tests get an autouse fixture clearing `OPENBB_WORKSPACE_QUERY_PROFILE`; the #1343 delegation tests set it.
- F5: `owned_artifacts` raises `metric_store_unavailable` on `sqlite3.Error` (per-handle denial) instead of an empty
  set that read as `artifact_missing`; still fails closed.
- L1 (security): preflight `webui_profile` reports `query_profile_env=hfp`, what it verified, and no longer claims
  delegation is disabled in the backend, which it cannot see.

Answers to the plan's open questions (lead, 2026-11-28, final):

1. `OPENBB_WORKSPACE_QUERY_PROFILE` may select the profile (it can only make things stricter), and the HFP launch
   path enforces it: the finance-web `webui_profile` preflight check reports `workspace_query_profile_not_hfp`
   (CONFIG, fail closed) unless the env sets `hfp`. Preflight sees only its own env; the Workspace backend is launched
   outside its view, so the owner launches the backend from the same env (§6 step 1). No new launcher.
2. "Both UIs refer to the same run id" is met at the backend/id level in this PBI. Workspace widget rendering of exact
   values needs frontend work in the separate Workspace repo (§5, §6); the Workspace submodule/sibling is not changed.
3. `HFP_PRIVATE_METRIC_STORE` is accepted: default under a user-local dir outside the repo; the resolved path must be
   outside the repo root (fail closed otherwise, same pattern as `Config._validate_outside_repo`); errors name only
   the file name/code, never the full path.
4. Kept: `HERMES_DELEGATION_QUALIFIED = False` reviewed constant with AST guard; `/query` 503
   `query_delegation_disabled` before reading the body or building any model client; no fallback model; token
   `mt1.<run>.<art>.<field>.<exp>.<mac>` with a subkey from `load_projection_key()`, 300 s default / 900 s cap;
   `POST /metrics/hydrate` behind `SidecarGuard`; exact values only in `hfp_private_metrics`; `hfp.js` writes only
   into `[data-hfp-private]` via `textContent`; T03 sentinel tests with hydrate as the positive control.

## 1. Findings (verified, read-only)

| Asset | Where | Consequence |
|---|---|---|
| Workspace production query contract | `openbb_portfolio/copilot.py` `GET /agents.json`, `POST /query` (agents-for-openbb SSE contract via `openbb_ai`); mounted by `portfolio/launch.py` and `portfolio_intel/widget_backend/main.py` | Streams to the external `copilot-api` model (`COPILOT_PROXY_*`, :4141) with selected widget data. This is the "independent external-provider copilot loop" spec §6 forbids in the HFP profile |
| Private metric refs | `projection.py` emits `[[metric:run_<hmac>:art_<hmac>:<field>]]`, `field` ∈ `METRIC_NAMES`; nothing resolves them yet | T02 adds the resolver |
| Artifacts | `story_artifact_read` (MCP, Hermes-activatable) returns an artifact's text | Exact values must **not** live in a story artifact: the model could read them. They live in a separate machine-private metric table no MCP route reads |
| Sidecar | `web/security.py` `SidecarGuard` (host, no Origin/Referer, Sec-Fetch-Site, token-v1, JSON POST, body cap), `web/sidecar.py` routes, `web/backend.py` `StoryBackend` | T02 adds routes behind the same guard; no new security layer |
| Workspace frontend | Hosted Workspace / `workspace` submodule | Not modified (§5 lists what it needs) |

## 2. T01 — Workspace `/query`: explicit disable in the HFP profile

New `openbb_portfolio/query_delegation.py`:

- `OPENBB_WORKSPACE_QUERY_PROFILE` selects the profile: unset or `legacy` → existing external-copilot behaviour,
  unchanged (spec: unrelated profiles are not changed); `hfp` → HFP production profile; anything else → fail closed
  (`profile_unknown`). The env var can only select a profile; it can never enable delegation.
- `HERMES_DELEGATION_QUALIFIED: Final = False` is the qualification flag. It is a reviewed code constant (changes only
  by a reviewed PR that also lands the adapter and its qualification evidence). No env var, settings file, request
  field or agent tool reads or writes it (AST-guarded test).
- `decide(env) -> QueryDecision(profile, enabled, code, reason)`; codes from a closed vocabulary:
  `query_delegation_disabled` with reason `hermes_adapter_unqualified` | `profile_unknown`.
- `copilot.py`: when disabled, `/agents.json` returns `{}` (Workspace lists no agent, dashboards unaffected) and
  `/query` returns HTTP 503 `{"error": "query_delegation_disabled", "reason": ..., "profile": ...}` **before reading
  the body** and before any model client is built; one WARNING log records code/reason/profile (no request content).
  There is no fallback to `copilot-api` or any other model.

**Future proxy-to-Hermes path (design only, not implemented):** a `HermesQueryAdapter` in `openbb_agents` that maps a
Workspace `QueryRequest` to a Hermes run on the same native coordinator (same principal as `live_story_principal`,
same local-inference policy and scoped LiteLLM key), streams only model-safe text/ids/codes back as SSE, and never
forwards widget data classified private/unknown (`AGENT_DENIED_WIDGETS` successor, server-side). Enabling it needs:
(1) the adapter + tests (no second agent loop; denied widgets refused server-side even for handcrafted queries),
(2) qualification evidence (live L-step with local model, sentinel scan of the SSE stream and Hermes session store),
(3) a reviewed PR flipping `HERMES_DELEGATION_QUALIFIED` and pinning the adapter version in the finance runtime
profile; preflight reports `query_delegation=qualified|disabled`. Env vars and agents cannot flip it.

## 3. T02 — principal/run/artifact/field metric tokens and hydration

- **Machine-private values**: `web/private_metrics.py` `PrivateMetricStore` (SQLite table `hfp_private_metrics`,
  PK `(principal, run_id, artifact_id, field)`, value bounded printable text ≤64 chars). Written only by
  deterministic local services (`put`); read only by the sidecar (`web/metric_hydration.py`). No MCP route reads it
  (guard test). Path: `HFP_PRIVATE_METRIC_STORE` (absolute) or the per-user default
  `~/.openbb_platform/hfp_private_metrics.sqlite`; inside the repo or any git work tree → `metric_store_in_repo`
  (fail closed; codes never carry the path).
- **Token** (`web/metric_tokens.py`): `mt1.<run_id>.<artifact_id>.<field>.<exp>.<mac>`; run/artifact are the 32-hex
  server IDs, `field` ∈ `projection.METRIC_NAMES`, `exp` unix seconds, TTL 300 s (max 900 s), `mac` =
  HMAC-SHA256(subkey, principal ∥ run ∥ artifact ∥ field ∥ exp) with subkey = HMAC(`load_projection_key()`,
  `"hfp-metric-token-v1"`) — the projection key file, domain-separated, no new secret source. The principal is bound
  by the MAC, never carried in the token. Verify order: grammar → field vocabulary → MAC (`compare_digest`) → expiry
  → TTL bound. Denial codes: `token_malformed`, `field_not_allowlisted`, `token_invalid` (forged or another
  principal), `token_expired`, then at hydration `run_not_found` (not this principal's run), `artifact_missing`,
  `metric_unavailable`.
- **Sidecar** (same `SidecarGuard`): `GET /runs/<id>` adds `metrics`: `[{artifact_id, field, ref, handle}]` (ref = the
  projection's `[[metric:run_…:art_…:field]]` for the same run, so a model reference maps to a handle; `handle` is the
  metric token — named so because `scan_text` flags any `token: <value>` pair as secret-shaped; no values) or a
  `metrics_state` code (`projection_key_unconfigured`, `metric_store_unconfigured`). `POST /metrics/hydrate`
  `{"handles": [...1..32, each ≤200 chars]}` (closed schema, 422 otherwise) → per-handle `{status: ok, run_id, artifact_id, field, value}` or
  `{status: denied, code}`. No path parameter exists; IDs are grammar-checked and resolved only through the stores
  for the configured principal. External copilot paths are denied by the guard (any `Origin`, cross-site fetch
  metadata, missing token) and the HFP `/query` is disabled (T01).
- **Browser** (`hfp.js`): the run card hydrates its tokens through the WebUI proxy (CSRF + session + consent +
  token-v1) and writes values with `textContent` into `[data-hfp-private]` cells of the card only — never into the
  composer, message text, `storage`, `hermesExt.events` or console.
- **Same run id**: the Hermes run card, the tokens and the projection refs all derive from the one 32-hex `run_id`;
  Workspace drill-through uses that id (§5).

## 4. T03 — proof that hydrated values stay in the browser

`tests/hermes_integration/web/test_metric_privacy.py` seeds a run, an artifact and a private metric whose value is
the synthetic sentinel `projection.SENTINELS["amount"]`, then captures: every log record (root + uvicorn, DEBUG),
the run card, the MCP tool results Hermes can call for that run (`story_run_outcome`, `story_artifact_list`,
`story_artifact_read`), the evidence projection, the tokens (also base64/hex-decoded) and the Workspace `/query` and
`/agents.json` responses in the HFP profile; `scan_text` must report nothing for each, while the hydrate response
(positive control) contains the sentinel. JS test: hydration never calls storage/composer/events.

## 5. Workspace frontend needs (not changed here)

Lead decision 2: "both UIs refer to the same run id" is met at the backend/id level here — the run card, its metric
handles (`mt1.<run_id>.…`) and the projection refs (`run_<hmac(run_id)>`) all derive from the one 32-hex `run_id`
(T03 asserts the card ref equals the projection ref). Rendering exact values inside Workspace widgets is frontend work
in the separate Workspace repo/submodule, which this PBI does not modify:

A "Runs & Evidence" Workspace widget keyed by `run_id` that shows ids/codes only, plus a loopback hydration call to
the sidecar (or a link to the Hermes run card). Hosted Workspace cannot reach the WebUI proxy same-origin, so until a
Workspace-side authenticated loopback hydration path exists, exact values render only in the Hermes WebUI card.

## 6. Owner LIVE steps (not automated)

1. Export `OPENBB_WORKSPACE_QUERY_PROFILE=hfp` in the shell that runs HFP preflight AND launches the Workspace
   backend (`portfolio/launch.py` or the widget backend; preflight cannot see the backend process, so this is the
   owner's check). Preflight `webui_profile` must read `…query_profile_env=hfp`; without the variable it reports
   `workspace_query_profile_not_hfp`. Preflight verifies only its own env. Start the Workspace backend from that shell; in Workspace confirm the agent list no
   longer shows "Portfolio Copilot (local proxy)" and dashboards still load; send a handcrafted `POST /query`
   (curl, loopback) → 503 `query_delegation_disabled` and no `copilot-api` traffic.
2. Start WebUI + sidecar per #1342 §3.3 with `HFP_PROJECTION_ID_KEY` and `HFP_PRIVATE_METRIC_STORE` set; seed a
   synthetic metric for a synthetic run (`PrivateMetricStore.from_env().put(<principal>, <run_id>, <artifact_id>,
   "total_value", projection.SENTINELS["amount"])` in the venv; never a real value); open the run card → value renders in the card; the Hermes conversation,
   `<webui-state>` session files and LiteLLM logs scanned with `projection --scan-stdin` → `hits=0`.
3. Replay a captured hydrate handle after 5 min → `token_expired`; edit one character → `token_invalid`; call the
   sidecar port directly from a page on another origin → `origin_rejected`.
4. Confirm the Workspace backend was launched from an env with `OPENBB_WORKSPACE_QUERY_PROFILE=hfp`: `GET /agents.json`
   returns `{}` and `POST /query` returns 503 `query_delegation_disabled` (preflight cannot attest this).
5. In the Hermes WebUI fork, confirm copy, export, edit and regenerate of a message never carry hydrated private
   values into message text (security review H3); only the `[[metric:...]]` ref may appear.

## 7. Tests and gates

`pytest openbb_platform/extensions/portfolio/tests -k "copilot or query_delegation"`, the hermes_integration suite,
`node --test` on `hfp_cards.test.cjs`; lint per CLAUDE.md on changed non-test files.

## 8. Handoff (2026-11-28, session 2)

Implemented T01–T03 (commits on this branch). T01: `openbb_portfolio/query_delegation.py` + `copilot.py` gate,
preflight `workspace_query_profile_not_hfp`. T02: `web/{private_metrics.py, metric_tokens.py, metric_hydration.py}`,
`backend.owned_artifacts`, sidecar `metrics` on the run card and `POST /metrics/hydrate`, `hfp.js` hydration into
`[data-hfp-private]`. T03: `tests/hermes_integration/web/test_metric_privacy.py` (shared synthetic stack in
`metric_stack.py`), JS no-storage/composer/events tests in `hfp_cards.test.cjs`. Remaining: owner LIVE steps (§6),
Workspace frontend (§5, separate repo), and a producer that writes real metrics via `PrivateMetricStore.put`
(future PBI; nothing writes the table in production yet).
