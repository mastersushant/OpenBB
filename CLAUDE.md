# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Retired Pine scope (2026-11-28)

Pine Script and PyneCore work is abandoned. Do not install Pine packages, create
Pine issues, or resume archived Pine plans. `openbb_pine_support` is reference
history only; `program:pine-runtime` and `area:pine*` labels are retired.
Nautilus is the strategy/backtesting target. A future Pine-to-Python/Nautilus
converter would be new work requiring separate owner approval. Never delete a
Pine branch, repository, worktree or virtual environment without owner approval.

## Fork independence (since 2026-11-02)

`rashmijain02/OpenBB` is owned by Rashmi Jain and developed **independently**.
Work is pushed, reviewed and merged only inside `rashmijain02/*`. Never push,
open a PR, or merge to a repository under any other owner (including
`openbq-org/*` and `OpenBB-finance/*`).

- Remote `upstream` is **fetch-only** (its push URL is
  `DISABLED_never_push_upstream`). Run `gh repo set-default rashmijain02/OpenBB`
  once per clone so `gh pr` / `gh issue` never default to a parent repo.
- Issue and PR numbers in older docs, commit messages and `gh-NNNN` branch
  names use the **legacy numbering** from before the fork.
  `docs/migration/legacy-issue-map.md` maps each legacy issue to its new
  number; legacy PRs were not recreated.
- The tracking board is
  [Portfolio Intelligence Engine](https://github.com/users/rashmijain02/projects/1/views/1)
  (Project 1, owner `rashmijain02`). It is the single source of truth for status.

## Development strategy and model policy

Development follows **Dev Strategy v4** (`docs/dev-strategy.md`, approved by the owner on
2026-11-20). Plan and ship in GitHub Copilot CLI with Spec Kit (`openbb-spec`, `openbb-issues`,
`openbb-ship`); execute in Claude Code with Superpowers (`openbb-execute`). Specs live in
`specs/gh-<NN>-<slug>/`; principles in `.specify/memory/constitution.md`. Small fixes and tricky
bugs have shorter routes; `openbb-dev-cycle` (`.claude/skills/openbb-dev-cycle/SKILL.md`, canonical)
routes to the right one.

**Roles (D9).** The **owner** is Rashmi Jain (`rashmijain02`). The owner approves specs (gate
G1), merges PRs (or delegates merges into `portfolio` to a lead, D15), and alone requests
promotion PRs. Reviewers are named by function: code reviewer,
security reviewer, privacy reviewer.

**Model policy by role (D1).** Use the best available model for the task (complexity, ambiguity,
risk) and name it explicitly on every dispatch that accepts one. If no suitable model is
available, stop and report the blocker; never silently degrade or pin a model family. Canonical
wording: `docs/dev-strategy.md` D1.

| Where | Phases |
|---|---|
| GitHub Copilot CLI | Phase 1 (specify, plan, issues), Phase 3 (ship), small-fix route |
| Claude Code | Phase 2 (execute), tricky-bug / refactor route |

This policy governs execution agents only, not models the product deploys, trains, evaluates or
documents.

**Git authority (D6).** Without asking: read, test, verify, claim/heartbeat/release with
`pi_claim.py`, set board fields, commit on your own feature branch, create up to 3 issues. Ask
each time before: `git push`, `gh pr create`, `gh pr merge`, closing issues by hand, or creating
more than 3 issues. Never merge locally into `portfolio`, `portfolio_validations` or `develop`.
This is the default, owner-interactive profile; the lead-delegated profile (D15) and the
lead/subagent operating model (D14, `docs/dev-cycle/STATE.md`) are applied by the canonical
`.claude/skills/openbb-dev-cycle/SKILL.md`, which also holds routes, gates and environment traps.
D1 is model-agnostic and overrides model clauses in any skill copy (D13).

## Workspace override — Portfolio Validation checkout

These rules apply whenever the repository is opened from
`H:\masterswork\git\OpenBB-Portfolio-Validation` and override the generic
Portfolio Intelligence branch targets below.

1. **Integration branch:** `portfolio_validations` is this workspace's
   long-lived integration branch. The similarly named singular branch
   `portfolio_validation` does not exist.
2. **Side branches only:** never commit directly to `portfolio_validations`.
   Create a tracked side branch from `portfolio_validations` (or from the tip
   of an active stack rooted there).
3. **Dev Strategy v4 first:** every side branch goes through the small-fix route
   (`portfolio-validation`) or the full relay (`docs/dev-strategy.md`), then merges
   through a fork-internal PR whose eventual target is `portfolio_validations`.
4. **Drain stacks before promotion:** merge stacked side-branch PRs into
   `portfolio_validations` in dependency order and confirm the integration
   branch is clean and synchronized before proposing any promotion.
5. **Promotion requires an explicit PR request:** the only promotion path is a
   fork-internal PR from `portfolio_validations` → `portfolio`. Create and
   merge that PR only when the owner explicitly requests that exact promotion PR.
   Generic instructions to merge, push, clean up branches, or create
   side-branch PRs do not authorize promotion. Never merge or push
   `portfolio_validations` directly into `portfolio`, and never target
   `portfolio`, `develop`, or another fork directly from a validation side
   branch.
6. **Fork-internal only:** every PR uses `--repo rashmijain02/OpenBB`; cross-fork
   PRs remain prohibited.

## Project ↔ Repo Mapping (do not lose this)

Portfolio work is tracked in a single GitHub Project bound to a single repo,
against a single long-lived integration branch. Recorded here so it survives
session context loss.

- **GitHub Project:** [Portfolio Intelligence Engine (Project 1)](https://github.com/users/rashmijain02/projects/1/views/1) — private, owned by `rashmijain02` (Rashmi Jain), all items are Issues in `rashmijain02/OpenBB`
- **Repo (only one):** [`rashmijain02/OpenBB`](https://github.com/rashmijain02/OpenBB) — fork of `OpenBB-finance/OpenBB` (upstream)
- **Long-lived integration branch:** [`portfolio`](https://github.com/rashmijain02/OpenBB/tree/portfolio) — published on origin, this is where all portfolio-intel work converges
- **Base of `portfolio`:** `develop` (origin/HEAD)
- **Absorb-from-develop branches:** `chore/absorb-develop-plain`, `chore/absorb-develop-into-portfolio` — used to periodically bring `develop` INTO `portfolio` (one-way, see workflow below)
- **Feature branches:** `feat/pi-*` (e.g. `feat/pi-app/paper-migration`, `feat/pi-widgets/playwright-harness`) — cut FROM `portfolio`, PR back INTO `portfolio`
- **Program epic:** #242 (Portfolio Intelligence Engine epic), closed. New programs attach their own epic on Project 1.
- **Local workspace path:** `H:\masterswork\git\OpenBB-Portfolio\OpenBB` (distinct from `H:\masterswork\git\OpenBB` which tracks `develop` for non-portfolio work)

### Workflow rules — Portfolio Intelligence Engine

1. **One-way absorb only.** Merges/rebases flow **`develop` → `portfolio`** to
   keep portfolio current. Do **NOT** open a PR from `portfolio` → `develop`
   without an explicit, loud sign-off from the owner (Rashmi Jain). Silence is not
   consent. Until that sign-off arrives, `portfolio` accumulates work
   locally-to-the-fork and never proposes back to base.
2. **Side branches only.** Never commit directly to `portfolio`. All work
   happens on side branches cut from `portfolio` (typically `feat/pi-*`),
   which PR **into `portfolio`**. `portfolio` is a merge target, not a
   worktop.
3. **Every unit of work is a tracked GitHub Issue in `rashmijain02/OpenBB`.**
   Every such issue is added to Project 1 (Portfolio Intelligence Engine).
   No issue → no work. Commits/PRs cite the issue per the "Communication
   Conventions" and "Coordination — GitHub Issues only"
   sections below.
4. **Upstream promotion is owner-initiated AND fork-internal only.** When
   the owner explicitly says "open a PR from portfolio to develop" (or
   equivalent unambiguous instruction), only then create the PR from
   `portfolio` → `develop` — **inside `rashmijain02/OpenBB` only**
   (`--repo rashmijain02/OpenBB`). Never propose to
   `OpenBB-finance/OpenBB:develop`. See rule 5.
5. **NEVER open cross-fork PRs.** Hard rule, no exceptions, no sign-off
   overrides. Every PR in this repo MUST target a branch inside
   `rashmijain02/OpenBB`. Never target `OpenBB-finance/OpenBB` (or any other
   fork). Every `gh pr create` MUST include `--repo rashmijain02/OpenBB` so
   the PR lands inside the fork. The default `gh pr create` behavior —
   which targets the upstream repo the fork was cloned from — is a known
   trap that has caused wrong-repo PRs in the past; always pass
   `--repo rashmijain02/OpenBB` even when you think the default is right.
   If a PR is accidentally opened cross-fork, close it immediately and
   re-open inside `rashmijain02/OpenBB`. This rule applies to EVERY branch in
   this repo.

### Cross-check commands

```bash
gh project view 1 --owner rashmijain02
gh project item-list 1 --owner rashmijain02 --format json | jq '.items | group_by(.repository) | map({repo:.[0].repository,count:length})'
git -C H:/masterswork/git/OpenBB-Portfolio/OpenBB remote -v
git ls-remote origin refs/heads/portfolio            # confirms origin/portfolio exists
git -C H:/masterswork/git/OpenBB-Portfolio/OpenBB log origin/portfolio -5 --oneline
```

## Communication Conventions

**Always pair an issue number with its title/description — never cite a bare number.**
When referencing any GitHub Issue (`#NN`) in a question, status update, summary,
commit message, or PR body, write it as `#NN (short description)` so it is
understandable without a lookup.

- Good: `#65 (Scaffold techtrade extension + entry point + green build)`
- Bad: `#65`

If you don't already know the title, look it up first (`gh issue view NN`)
before mentioning it.

## Coordination — GitHub Issues only

**GitHub Issues are the sole source of truth for all work tracking in this
repository, across every branch.** The prior beads (`bd`) system has been
retired. Do NOT use `bd` commands, do NOT create `.beads/` state, and do NOT
cite `bd-XX` identifiers in new work.

**Workflow:**

1. Every unit of work has a GitHub Issue. Find work with `gh issue list`.
2. Claim by self-assigning **AND** setting the Project 1 Status to
   `In Progress`:

   ```bash
   gh issue edit <NN> --add-assignee @me
   python scripts/pi_claim.py <NN> in-progress    # sets Project 1 Status
   ```

   The Project Status update is **mandatory, not optional**. Without it,
   the board's "In Progress" column stays empty and there is no way to
   see at a glance which agent has claimed what. `pi_claim.py` is a
   one-line wrapper around the GraphQL mutation — no excuse to skip it.
3. **Heartbeat every ≤10 minutes** while the task is claimed:

   ```bash
   python scripts/pi_claim.py <NN> heartbeat   # updates last-touch timestamp
   ```

   Any agent working on a claimed issue MUST run a heartbeat at least
   once every 10 minutes. If a claimed issue's last heartbeat is older
   than **2 hours**, the task is considered abandoned (agent crashed,
   session died, or context was lost) — another agent may forcibly
   reclaim it with `pi_claim.py <NN> reclaim`, which resets the
   heartbeat and posts an audit comment on the issue naming the old
   owner and the reclaim reason.
   - Run heartbeats at natural pause points (after a test run, after a
     commit, before/after a review round). Set a `ScheduleWakeup` or
     `CronCreate` reminder if the work runs for a stretch without
     natural pauses.
   - Anti-pattern: fire-and-forget heartbeats every 10 min with no work
     between them. If you're not making progress, don't fake it — post
     a comment on the issue explaining why you're blocked, then release
     with `pi_claim.py <NN> release` (moves back to `Todo`).
4. Branch names embed the issue number: `feat/topic-gh-<NN>`,
   `fix/topic-gh-<NN>`, `docs/topic-gh-<NN>`.
5. Every commit body cites its issue: `Refs #NN` (or `Closes #NN` on the
   final commit / PR body for auto-close on merge).
6. PR title cites the issue: `<type>(<scope>): <what> (#NN)`.
7. **PR body `Closes` clause grammar** — the CI check
   (`.github/scripts/closes-syntax-check.sh`) requires each `Closes|
   Fixes|Resolves` clause on **its own line**, with nothing after the
   issue number except an optional trailing period. Anything else on
   the same line is a validation failure. This session hit the trap
   twice (PRs #958 and #969) with `Closes #NN. Refs #MM.` inline —
   both had to be reopened.

   ```text
   ✅  Closes #NN.
       Refs #MM (parent tracker).

   ❌  Closes #NN. Refs #MM.       ← rejected: extra tokens on the line
   ❌  See #NN — Closes.            ← rejected: verb after issue number
   ❌  Closes #NN, #MM              ← accepted (comma-separated) but avoid — one per line reads better
   ```

   If the PR is a partial drain of a larger backlog and there's nothing
   to close permanently, file a small "closes-syntax tracker" issue for
   that batch (`[program] batch N — closes-syntax tracker`), `Closes
   #<tracker>` in the body, `Refs #<parent-backlog>` on a separate
   line. Auto-close then satisfies the check without prematurely
   closing the backlog.
8. When the PR merges, the auto-close workflow closes the issue AND the
   Project 1 Status auto-transitions to `Done` (via the "closes an
   issue" workflow rule). No manual Status update needed on completion —
   just at claim time.

**Stale-claim reclaim protocol** (when picking up work from a
crashed/idle agent):

```bash
# Check every In Progress item's last heartbeat:
python scripts/pi_claim.py --list-stale        # prints issues with heartbeat > 2h

# Reclaim a specific one (posts an audit comment on the issue):
python scripts/pi_claim.py <NN> reclaim
```

The reclaim comment names the previous owner (from `--add-assignee`),
the last-heartbeat timestamp, and the reclaiming agent. This is the
audit trail — never quietly steal a claim; always leave the comment.

**Cross-session memory:** durable knowledge lives in `docs/MEMORIES.md`
(a plain checked-in markdown file). Append new entries; do NOT create
scratch `MEMORY.md` files in random locations.

**Legacy references:** any `bd-XX` identifier in old commit history, old
comments, or old docs is historical only — treat it as a permanent
identifier of past work, but never file new `bd-XX` items.

**Retired Beads Git hooks (#2235):** checkouts set up with `bd hooks
install` still have `core.hooksPath` pointing at `.beads/hooks`, or Beads
sections inside `.git/hooks`, so every commit ran `bd` and rewrote
`.beads/issues.jsonl`. That setting also makes `pre-commit install`
refuse to install the supported hooks. The tracked `.beads/hooks/*` files
are now inert stubs that only print a warning. Run once per checkout
(worktrees share it):

```bash
python scripts/retire_beads_hooks.py --check   # exit 1 if Beads hooks remain
python scripts/retire_beads_hooks.py           # idempotent migration
pre-commit install                             # then install supported hooks
```

The migration keeps any non-Beads lines by moving them into the default
hooks directory. It never overwrites an existing hook there: on a
conflict it exits 2 and changes nothing.

**Prohibited tracking tools (hard rule, no exceptions without explicit
per-call user approval):**

- **`TaskCreate` / `TaskUpdate` / `TaskGet` / `TaskList`** — the local
  agent-task tool is PROHIBITED for any planning, code-work tracking,
  notebook-authoring tracking, review-cycle tracking, or ANY unit of
  work that belongs on Project 1. Default is `gh issue create` + add
  to Project 1. If an agent believes `TaskCreate` genuinely saves
  time on a specific, isolated purpose (e.g. tracking a five-step
  in-turn refactor that will never outlive the turn), the agent MUST
  ask the user for explicit approval BEFORE calling it and MUST cite
  the specific reason. Approval is per-call, not per-session — a prior
  "yes" does not extend to the next `TaskCreate`.
- **`TodoWrite`** — same prohibition, same escalation path.
- **Ad-hoc markdown TODO lists / scratch task files** — same.

**Exception (D3, Dev Strategy v4):** during a Phase 2 run of `openbb-execute` in Claude Code,
`TodoWrite` may mirror the committed `specs/gh-<NN>-<slug>/tasks.md` for that session only. It
never holds work that is not in `tasks.md` and never outlives the session; status still lives on
Project 1. `tasks.md` itself is a committed plan, not a tracker.

Rationale: local task tools have lower friction than `gh issue create`,
and low-friction wins over correct unless the correct path is a hard
reflex. Twice in this project I've reached for local tracking after
reciting this rule (skipping `pi_claim.py in-progress` on FMP drain
batches; filing 18 `TaskCreate` items for the notebook-series plan
2026-07-22). Both were the same failure mode — reading the doctrine
without letting it change the reflex. Prohibiting the tool by default
closes the gap structurally.

**PII / private-data leak prevention (hard rule):**

GitHub Issues on `rashmijain02/OpenBB` are public-repo-fork issues even
though the fork itself is under a private-facing project. Anything
posted to an issue body, issue comment, PR body, PR comment, or
commit message MUST NOT contain:

- **Brokerage-account data** — position sizes in dollars, real account
  balances, real tax lots, real cost bases, real order fills, buying
  power, margin balances. Sanitized synthetic examples (round numbers,
  a hand-crafted 10-position basket with no personal weights) are OK.
- **Real usernames, passwords, session cookies, API keys, TOTP
  secrets, security-question answers** — never, in any form. If a
  user pastes credentials in chat, do not echo them into any GH
  artifact; warn and instruct to rotate.
- **Local absolute filesystem paths that leak the operator's home
  directory or username** — `C:\Users\daaji\...` is a leak of the
  operator identity. Prefer repo-relative paths (`notebooks/portfolio/…`).
  If an absolute path is unavoidable in a bug report, replace the user
  portion with `~` or `$HOME` or `<user>`.
- **Personal identifiers in bug reports** — email addresses, phone
  numbers, real names beyond what's already in the GitHub profile,
  physical addresses, tax IDs, brokerage account numbers.
- **Screenshots that include any of the above** — inspect every image
  BEFORE attaching to a GH issue; the browser-tab title, the taskbar,
  the file explorer path, the stock ticker in a real portfolio, all
  count.

If in doubt, ask BEFORE posting. A leaked screenshot can't be
un-leaked from a public issue; a delayed post costs seconds.

## General agent development rules

These rules apply to **any** agent doing development work in this
repository, regardless of program (portfolio-intel, techtrade, upstream
sync, docs, ops, etc.). The heartbeat rules above describe the
mechanism for the Portfolio Intelligence Engine specifically; the
principles below generalize.

### 1. Heartbeat every ≤10 minutes on any claimed task

If you have taken ownership of a task (via `pi_claim.py in-progress`,
via an `--add-assignee`, or by simply working on a branch named after
an issue), you MUST leave a visible signal at least every 10 minutes
that you are still alive:

- Portfolio Intelligence Engine tasks: `python scripts/pi_claim.py <NN> heartbeat`
- Other programs (no equivalent tool): post a lightweight comment on
  the issue every ≤10 min with the marker
  `<!-- pi-claim: owner=<login> hb=<ISO8601Z> action=heartbeat -->`
  so the same reclaim logic can be added later without breaking
  history.

A heartbeat is not a status update — it's an "I'm still here" signal.
Post it after a natural pause (finished a test run, finished a commit,
finished a review round). Set a `ScheduleWakeup` or `CronCreate`
reminder if the work runs long without natural pauses.

### 2. 2-hour staleness = abandoned = reclaimable

Any claimed task with no heartbeat in the last **2 hours** is
considered abandoned (agent crashed, session died, context was lost,
machine went to sleep, etc.). Any other agent may forcibly reclaim it
by:

- Running `pi_claim.py <NN> reclaim` for Portfolio Intelligence Engine
- For other programs: post a `reclaim` marker comment naming the
  previous owner, then take the branch/PR over

The reclaim MUST leave an audit comment on the issue naming the old
owner and reason. Never silently steal a claim.

### 3. Faked heartbeats are worse than missed ones

If you can't make progress, do NOT keep pinging heartbeats to hide
that fact. Instead:

- Post a comment explaining what's blocked
- Release the claim: `pi_claim.py <NN> release` (moves back to Todo)
- File a follow-up issue if the blocker needs someone else's attention

An empty heartbeat every 10 min for 2 hours reads exactly like real
progress to every other agent — but wastes 2 hours before anyone else
can pick it up.

### 4. Check the board before claiming

Before running `pi_claim.py <NN> in-progress`, always check:

```bash
python scripts/pi_claim.py --status <NN>       # is anyone on it?
python scripts/pi_claim.py --list-stale        # any orphans to reclaim first?
```

If someone else has a fresh (<2h) claim, pick a different task or
coordinate directly on the issue. If they have a stale (≥2h) claim,
reclaim it with the audit comment.

### 5. Session-start protocol for agents

Every agent starting a new session should:

1. `python scripts/pi_claim.py --list-stale` — see what's abandoned
2. `gh issue list --assignee @me --state open` — see what you still
   own (from a previous session that maybe crashed)
3. For each thing you still own but aren't actively working on:
   `pi_claim.py <NN> release` — free it up

This 30-second protocol prevents the "40 open claims none of which are
active" state that stalls parallel autopilot.

---

## Sensitive data — brokerage exports & credentials

Rules for **any** brokerage-account data (Fidelity Positions/Balances/
Activity CSVs, Schwab/Vanguard/etc. exports, account statements, tax
lots, cost bases). These override any general "look at the data to
understand it" instinct.

### 1. Downloaded data NEVER lives on the repo path

- All exports MUST be written under `H:\masterswork\browser_exports\`
  (or any other path OUTSIDE `H:\masterswork\git\OpenBB-Portfolio\`).
- The `portfolio_export` config layer enforces this at every CLI
  invocation via `Config._validate_outside_repo()` — raises `ConfigError`
  if `download_dir`, `profile_dir`, or `user_recordings_dir` resolves
  inside the repo root. Do NOT weaken or bypass this check.
- `.gitignore` is defense-in-depth, not primary defense. The path
  boundary is primary.

### 2. Never read exported data directly

- Do NOT open portfolio exports with `read_file`, `Get-Content`, `cat`,
  `grep_search`, notebook cell previews, Excel-viewer tools, or any
  inline preview that surfaces row content to the model.
- OK: metadata-only checks — `Get-Item` (path/size/mtime),
  `Measure-Object -Line` (row count), header-row inspection to confirm
  schema shape.
- All row-level inspection, transformation, and aggregation happens
  through Python tools we build (loaders, validators, aggregators).
  The tool's OUTPUT (aggregates, validation reports, summary stats) is
  what the model sees — not the raw rows.
- If a Python tool prints raw row data to stdout in a way the model
  will read, that's a bug in the tool — fix it to print aggregates or
  redact identifiers.

### 3. Credentials never appear in code, recordings, or chat

- Recording scaffolds (`portfolio_export/record.py` template) MUST NOT
  contain literal usernames or passwords. Login is manual-in-browser
  via `require_login()` + persistent Chrome profile.
- If a user pastes credentials in chat: warn immediately, do not echo
  the literal string in responses (each echo re-writes it to the local
  VS Code transcript at `AppData\Roaming\Code\User\workspaceStorage\
  <ws-id>\GitHub.copilot-chat\transcripts\`), instruct to rotate.
- The persistent Chrome profile at
  `C:\Users\daaji\.portfolio_export\chrome_profile\` holds session
  cookies — do NOT commit, back up, or copy this directory anywhere
  under the repo path.

### 4. Where things live

| Purpose | Location | Enforced by |
|---|---|---|
| Recordings (Playwright scaffolds) | `H:\masterswork\browser_recordings\` | `config._validate_outside_repo` |
| Downloaded exports | `H:\masterswork\browser_exports\<YYYY-MM-DD>\` | `config._validate_outside_repo` |
| Chromium profile | `C:\Users\daaji\.portfolio_export\chrome_profile\` | `config._validate_outside_repo` |
| Env overrides | `OpenBB\openbb_platform\tools\portfolio_export\.env` (gitignored) | `.gitignore` |

## Notebook check-in hygiene (hard rule)

**Every `.ipynb` file committed to this repo MUST be stripped of workspace-local
state before the commit.** No exceptions. Notebook JSON is line-diffed by
GitHub / CodeRabbit / reviewers, and reviewer bandwidth is destroyed by
irrelevant state churn (execution-count renumbering, kernel version drift,
per-cell timing captured by nbclient, widget-state IDs).

### What "stripped" means

**MUST be removed / reset before every commit:**

- Every code cell's `execution_count` → `null`.
- Every code cell's `metadata.execution` (timing captured by nbclient).
- Top-level `metadata.language_info.version` (kernel-specific).
- Top-level `metadata.widgets` (leaks workspace-local IDs).

**MUST be preserved:**

- Every code cell's `outputs` list. Readers browsing on GitHub see real
  results without running anything; `openbb_platform/tests/test_notebooks_portfolio_smoke.py`
  enforces this via `test_code_cells_have_recorded_outputs`. Stripping
  outputs breaks the smoke test AND the reader value proposition.
- Markdown cells verbatim.
- `cell_type`, `source`, `id`, reader-visible metadata.

### Enforcement

Run before every `git commit` that touches a notebook:

```bash
# Strip state in place (writes changes to disk)
python scripts/reset_notebooks_for_checkin.py notebooks/portfolio/*.ipynb

# Or verify-only mode (exit 1 if any file needs stripping — pre-commit-friendly)
python scripts/reset_notebooks_for_checkin.py --check notebooks/portfolio/
```

The script preserves `outputs`, strips the fields above, and rewrites with
stable formatting so re-runs are idempotent.

### Also gitignored (never committed under any circumstance)

- `**/.notebook_state/` — cross-notebook pickle / JSON artifacts written by
  cell code (basket.json, xray.pkl, backtest_result.pkl, tearsheet.html,
  portfolio_report.html). These regenerate on any kernel-restart + Run All.
- `**/.ipynb_checkpoints/` — Jupyter autosaves.
- `**/.openbb_backtest/` — bundle caches created by `obb.backtest.bundle`.
- `_fill_*.py`, `_enrich_*.py`, `_verify_*.py` — helper scratchpads used by
  the notebook fill / enrich / verify cycles.

### Why this matters

Before this rule, single-notebook commits produced 500-line diffs where 490
lines were execution-count renumbering. Reviewers cannot distinguish
"author changed the narrative" from "author re-ran the kernel" in that
noise. The reset script removes the noise; the smoke test enforces that
real outputs stay.

## Notebook local sandbox (hard rule — PII defense-in-depth)

**All personal-data / kernel-restart / manual-validation notebook runs
happen in `notebooks_local/`, NEVER in the tracked `notebooks/` tree.**
`notebooks_local/` is gitignored — nothing under it can be committed,
even by accident. This is defense-in-depth against the class of leaks
that #1460 filed: the reset script preserves outputs by design, the PII
smoke test can only catch the specific patterns it's coded for, so the
strongest guard is "the sandbox and the tracked copy are literally
different directories on disk."

### The rule

1. **Never `Run All` in `notebooks/`** with a populated
   `~/.portfolio_importer/positions.db` or any live personal data.
   Do it in `notebooks_local/` instead.
2. **The sync is one-way, source-of-truth → sandbox.** Refresh the
   sandbox with:

   ```bash
   python scripts/sync_notebooks_local.py            # additive sync
   python scripts/sync_notebooks_local.py --dry-run  # report only
   ```

   Files newer in `notebooks_local/` are kept (that's the operator's
   live work); files only in `notebooks/` are copied in. `--overwrite`
   force-clobbers, only use it after verifying no local PII is being
   discarded.
3. **Reverse direction is manual, per-file, with explicit review.**
   When a change from a `notebooks_local/` run needs to land in
   `notebooks/`:
   - `cp notebooks_local/portfolio/NN-…ipynb notebooks/portfolio/`
   - `python scripts/reset_notebooks_for_checkin.py --check
     notebooks/portfolio/NN-…ipynb` — required.
   - `python scripts/linkify_notebook_issue_refs.py` — required if
     any `#NNN` refs were added.
   - Inspect the diff cell-by-cell for real symbols / CUSIPs /
     usernames / weights **before** `git add`. The PII smoke test
     is a final check, not the only check.
   No automated script pushes `notebooks_local/` → `notebooks/`. Ever.
4. **`notebooks_local/` is gitignored.** `.gitignore` has an explicit
   `notebooks_local/` entry so `git status` will not surface anything
   under it. If you see `notebooks_local/` files show up in
   `git status`, the `.gitignore` rule has regressed — restore it
   before doing anything else.
5. **The sandbox is per-machine, not per-branch.** `git checkout`
   between branches does NOT clear it. That's the point — the
   sandbox tracks *your* run history, not the branch's.

### Why not just trust the smoke test

`test_no_pii_in_notebook_outputs` in
`openbb_platform/tests/test_notebooks_portfolio_smoke.py` catches a
finite deny-list of known-leaked-username tokens (see #1460's audit
trail). It CANNOT catch:

- A new operator whose username isn't yet on the deny-list.
- A leaked customer name or company name that isn't a username.
- Real weights / dollar amounts printed as free text.
- Screenshots of the executed notebook viewer (metadata + rendered
  outputs both).

The sandbox rule is the structural guard: if the personal-data run
lives in an unrepo-able directory, none of those failure modes can
propagate to a commit even if the smoke test misses them.

### Related rules

- Broker CSVs live outside the repo entirely
  (`H:\masterswork\browser_exports\`) — see "Sensitive data" above.
- `~/.portfolio_importer/positions.db` is user-local, never in the
  repo — enforced by `config._validate_outside_repo` in the importer.
- `notebooks_local/` closes the last gap: the *executed* view of
  those data sources also stays local.

## Overview

OpenBB is an open-source financial data platform that provides the "connect once, consume everywhere" infrastructure for integrating financial data sources. The project consists of multiple components:

- **OpenBB Platform** (Python): Core data integration platform with 50+ data providers
- **OpenBB CLI**: Command-line interface for the platform
- **Desktop App**: Tauri-based desktop application with React frontend
- **API Server**: FastAPI REST API server for external integrations

## Architecture

### Core Structure

- `openbb_platform/core/`: Core platform functionality and OBB object
- `openbb_platform/extensions/`: Domain-specific extensions (equity, crypto, economy, etc.)
- `openbb_platform/providers/`: Data provider integrations (yfinance, FRED, FMP, etc.)
- `cli/`: Command-line interface implementation
- `desktop/`: Tauri + React desktop application

### Key Concepts

- **Extensions**: Domain-specific modules (equity, crypto, economy) that group related functionality
- **Providers**: Data source integrations that implement standardized interfaces
- **OBB Object**: Central `obb` object that provides access to all platform features
- **Standardized Data Models**: Common data structures across all providers

## Development Commands

### Environment Setup

**Portfolio work uses `.venv_portfolio`, NOT `.venv_win`.** The shared
`.venv_win` is used by parallel dev paths in sibling worktrees and gets
polluted / overstepped when multiple checkouts touch it. `.venv_portfolio`
is the isolated Python environment for portfolio-intel branch work.

```bash
# One-time setup (fresh venv, Python 3.12+)
python -m venv .venv_portfolio
.venv_portfolio/Scripts/python.exe -m pip install --upgrade pip

# Install the extensions portfolio-intel work depends on (editable).
# The `dev_install.py` path via poetry doesn't populate a fresh pip venv;
# use direct pip -e for the independent packages, then the guarded helper
# for the coupled portfolio-intel + techtrade pair.
.venv_portfolio/Scripts/python.exe -m pip install \
  -e openbb_platform/core \
  -e openbb_platform/extensions/backtest \
  -e openbb_platform/providers/fmp_cached \
  -e openbb_platform/providers/fmp \
  -e openbb_platform/providers/yfinance
.venv_portfolio/Scripts/python.exe scripts/pi_install.py
.venv_portfolio/Scripts/python.exe -m pip install pytest pytest-asyncio pytest-mock

# Smoke test — should print portfolio_intel + backtest in the extension list.
.venv_portfolio/Scripts/python.exe -c "from openbb import obb; print([a for a in dir(obb) if not a.startswith('_')])"

# Activate (PowerShell)
.\.venv_portfolio\Scripts\Activate.ps1
```

**Guarded paired editable install (#1973 (pip clobbers editable techtrade)).**
`portfolio_intel/pyproject.toml` declares `openbb-techtrade` as a Poetry
`{ path = "../techtrade", develop = true }` dependency. When
`portfolio_intel` is installed via **pip** (not Poetry), pip ignores
Poetry's `develop = true` and re-installs `openbb-techtrade` as a
non-editable copy into `site-packages`. Pip wheel metadata has no way to
mark a transitive dependency editable, so do not install portfolio-intel
alone. Use the guarded installer:

```bash
.venv_portfolio\Scripts\python.exe scripts/pi_install.py
```

It installs portfolio-intel first, restores techtrade as the final explicit
editable requirement, and fails unless both distributions' PEP 610 metadata
reports `editable: true`. Use `scripts/pi_install.py --dry-run` to preview the
two pip commands without changing the environment.

**Legacy `.venv_win` note:** older instructions and scripts (`openbb.sh`,
`start_desktop_dev.ps1`) still reference
`.venv_win`. Those paths remain valid for non-portfolio work, but portfolio
branch commits must be tested with `.venv_portfolio` to prove they work in
a clean environment. If a test passes on `.venv_win` but fails on
`.venv_portfolio`, treat it as an install-path bug (see #856-class issues).

### Using Helper Script

```bash
./openbb.sh test         # Test installation
./openbb.sh api          # Start REST API server (port 8000)
./openbb.sh shell        # Python shell with OpenBB imported
./openbb.sh build        # Rebuild platform after changes
./openbb.sh install      # Run development installation
./openbb.sh pytest       # Run unit tests (excludes integration)
```

### Testing

Portfolio work runs against `.venv_portfolio` (see Environment Setup).

```bash
# Run unit tests (excludes integration tests)
.venv_portfolio\Scripts\python.exe -m pytest openbb_platform -m "not integration"

# Run Analysis module unit tests (no live API needed)
.venv_portfolio\Scripts\python.exe -m pytest Analysis/tests/test_stock_analysis.py -m "not integration" -v

# Run Analysis integration tests (requires fmp_cached API key — reads from user_settings.json + .env)
.venv_portfolio\Scripts\python.exe -m pytest Analysis/tests/test_stock_analysis.py -m "integration" -v

# Test specific provider
.venv_portfolio\Scripts\python.exe -m pytest openbb_platform/providers/yfinance/tests/

# Run integration tests (requires API keys)
.venv_portfolio\Scripts\python.exe -m pytest openbb_platform -m "integration"

# Test installation
.venv_portfolio\Scripts\python.exe test_openbb.py
```

### API Server

```bash
# Start FastAPI server
cd openbb_platform
uvicorn openbb_core.api.rest_api:app --host 0.0.0.0 --port 8000 --reload

# Server will be available at http://127.0.0.1:8000
# API docs at http://127.0.0.1:8000/docs
```

### Desktop App

```bash
cd desktop/

# Install dependencies
npm install

# Development server
npm run dev          # Runs on port 1470

# Build application
npm run build

# Run Tauri desktop app
npm run tauri dev

# Lint frontend code
npm run lint
```

### CLI

```bash
cd cli/

# Install CLI in development mode
pip install -e .

# Run CLI
openbb-cli
```

## Platform Development

### Adding New Provider

1. Create new directory in `openbb_platform/providers/`
2. Implement provider following existing patterns (see `yfinance` provider)
3. Add to `pyproject.toml` dependencies
4. Run `python dev_install.py -e` to install

### Adding New Extension

1. Create new directory in `openbb_platform/extensions/`
2. Implement extension following existing patterns (see `equity` extension)
3. Add to `pyproject.toml` dependencies
4. Run `python dev_install.py -e` to install

### After Code Changes

```bash
# Rebuild platform to reflect changes (run with .venv_portfolio python)
.venv_portfolio\Scripts\python.exe -c "import openbb; openbb.build()"
```

## Code Quality

### Pre-commit Hooks

The repository uses extensive pre-commit hooks:

- **Black**: Code formatting
- **Ruff**: Linting and style checks
- **MyPy**: Type checking
- **PyLint**: Additional linting
- **PyDocStyle**: Docstring style checking
- **CodeSpell**: Spell checking
- **Detect-secrets**: Security scanning

### Running Quality Checks

```bash
# Install pre-commit hooks
pre-commit install

# Run all hooks manually
pre-commit run --all-files

# Run specific hook
pre-commit run black
pre-commit run ruff
```

### CI "General Code Linting" — traps that cost real debugging time

The `general-linting.yml` workflow (`General Code Linting` check) runs
**five** tools on the PR's changed `.py` files: `codespell`, `black
--check`, `mypy`, `pylint`, `ruff check` — in that order, aborting on the
first failure (`bash -e`). Non-obvious gotchas:

- **`ruff.toml` line-length is 122, but CI's Black uses the 88 default.**
  A line 89–122 chars long passes `ruff check` locally yet fails CI's
  `black --check`. **Always run `black --check <files>` locally before
  pushing** — green ruff is not enough.
- **`diff_files` excludes `tests`, `integration`, `openbb_platform/tools/`,
  and `.../core/openbb/package/`.** New test files are NOT CI-linted, so a
  long line in a `tests/` file won't fail CI (but keep them clean anyway).
- **`.pylintrc` `disable=` does NOT include `wrong-import-position`
  (C0413), `wrong-import-order` (C0411), or `import-outside-toplevel`
  (C0415).** Launcher scripts with intentional mid-file imports (e.g.
  `launch.py`, which must run `load_dotenv` before importing the app)
  need a documented module-level `# pylint: disable=wrong-import-position,
  wrong-import-order`. Lazy in-function imports need
  `import-outside-toplevel` handling — prefer a top-level `import openai`
  with a call-time `openai.AsyncOpenAI(...)` (still monkeypatchable)
  over `from openai import AsyncOpenAI` inside a function.
- **`.gitattributes` has `text eol=lf` but `core.autocrlf=true` on
  Windows.** Your working tree is CRLF, so local `pylint` spams
  `C0328 (unexpected-line-ending-format)` — but the committed git blob is
  LF (verify: `git show :<path> | Format-Hex | Select-String "0D 0A"`
  → 0), so **CI never sees C0328**. Ignore that specific local-only noise.

### Stacked PRs (portfolio-intel)

When a feature branch must be cut on top of another unmerged PR's branch
(e.g. needing the #1788 openapi fix to boot the backend), retarget the PR
base from `portfolio` to the **stacked branch** so the diff/lint surface
is only your files. GitHub auto-retargets to `portfolio` when the base PR
merges. Note: `portfolio-intel-base-guard.yml` only triggers on PRs
targeting `develop`/`main`, so a stacked-on-`feat/pi-*` base is not
blocked, but the `portfolio`-gated checks (closes-syntax, harness) don't
run until the auto-retarget happens.

## Configuration

### API Keys

Configure data provider API keys in `~/.openbb_platform/user_settings.json`:

```json
{
  "credentials": {
    "fmp_api_key": "YOUR_KEY",
    "fmp_cached_api_key": "YOUR_KEY",
    "fred_api_key": "YOUR_KEY"
  }
}
```

**Credentials** (configure once — never hardcode key values in source or docs):

- `fmp_api_key` and `fmp_cached_api_key`: set in `~/.openbb_platform/user_settings.json`
  (the platform resolves this per-user path automatically)
- Optionally also available as `FMP_API_KEY` in a `.env` file at the repo root
  (`<repo-root>/.env`)
- OpenBB reads `user_settings.json` automatically on import; `.env` is loaded via
  `python-dotenv` when needed
- Keep `.env` and `user_settings.json` gitignored — they must never be committed

**How to load `.env` in scripts or notebooks:**

```python
from dotenv import load_dotenv
import os
load_dotenv()   # run from the repo root so .env is found, or pass an explicit path
# openbb reads user_settings.json automatically — no manual credential setting needed
from openbb import obb
```

### Python Environment

- **Supported**: Python 3.10 - 3.13
- **Package Manager**: Poetry (for dependency management)
- **Virtual Environment**: Use the project venv for all Python execution in this repo.
  On Windows this checkout uses `.venv_portfolio`; on other platforms use your local
  `.venv` equivalent. Paths below are shown repo-relative — resolve them against
  your own repo root.

#### Project venv — the canonical development environment

```text
Python:    .venv_portfolio\Scripts\python.exe
pip:       .venv_portfolio\Scripts\pip.exe
pytest:    .venv_portfolio\Scripts\python.exe -m pytest
```

**IMPORTANT:** Never use the system/global Python interpreter for running OpenBB
code. It typically has a different (newer) set of extensions installed that does
not match the editable installs in the project venv. Always invoke the
project-venv interpreter (the repo-relative `.venv_portfolio\Scripts\python.exe` above,
or your platform's equivalent — referred to as `$PYTHON` elsewhere).

All `python`, `pip`, and `pytest` commands in this CLAUDE.md should be run with the
project-venv interpreter, e.g.:

```bash
# Activate (PowerShell)
.\.venv_portfolio\Scripts\Activate.ps1

# Or use the repo-relative path (always works without activation)
.venv_portfolio\Scripts\python.exe -m pytest Analysis/tests/ -m "not integration"
.venv_portfolio\Scripts\python.exe -m pytest Analysis/tests/ -m "integration"
```

## Important Notes

### File Structure

- Generated files in `openbb_platform/core/openbb/package/` should not be committed (except `__init__.py`)
- Use development installation (`dev_install.py`) for local development
- Use regular pip install for production deployments

### Testing Strategy

- Unit tests exclude integration marker by default
- Integration tests require external API access and keys
- Platform rebuild required after structural changes

### Testing Rules — Anti "mocks agree with themselves"

**Origin:** the `techtrade.movers` `Information Technology` bug — hand-crafted
mocks passed every assertion in the unit suite while the real code path
silently returned `movers: 0` in production. The suite was hermetic and
fast, but it was testing that the mocks agreed with themselves — not that
the code worked. Follow these six rules to prevent this class of mistake
from recurring anywhere in this repo.

1. **Realistic-shape fixtures, not hand-crafted mocks.**
   Record a real provider response once (VCR cassette or a JSON snapshot
   on disk) and feed it into a unit test that runs the true code path.
   A hand-crafted `Mock(return_value=...)` proves only that your mental
   model of the API is self-consistent — not that the real API returns
   what your model claims. Prefer:

   ```python
   # tests/fixtures/gainers_snapshot_2026-06-15.json  (recorded once)
   def test_build_mover_list_shape_matches_provider(fixture_gainers):
       result = build_mover_list(fetcher=lambda: fixture_gainers)
       assert len(result) > 0, "empty on realistic input = code path is broken"
   ```

2. **One "smoke" integration test per public entry point.**
   Mark it `@pytest.mark.integration`; it's skipped in CI without keys,
   but its *name* documents the gap. If you find yourself writing a
   `diag_*.py` script to reproduce a bug, that script *is* the missing
   integration test — promote it into the suite instead of leaving it
   as a scratch file.

3. **Loud empties. Empty results are not silent success.**
   In any function that reduces / filters / aggregates, an empty output
   from non-empty input is almost always a bug. Log it and (where
   appropriate) raise:

   ```python
   result = build_mover_list(universe)
   if len(universe) > 0 and len(result) == 0:
       logger.warning(
           "build_mover_list returned 0 movers from %d-symbol universe — "
           "likely shape mismatch between fetcher and consumer",
           len(universe),
       )
   ```

   The user sees the failure on run 1, not in a support ticket weeks later.

4. **Test the seams' assumptions, not their behavior.**
   When you inject a dependency (a `fetcher=`, `provider=`, `db=` seam),
   the seam's *contract* is what matters — its shape, its keys, its
   null-vs-missing semantics. Write a one-shot contract test:

   ```python
   def test_default_fetcher_output_shape_matches_universe_shape():
       """Fetcher output must be a superset of the columns the consumer reads."""
       sample = default_fetcher(limit=1)
       required = {"symbol", "market_cap", "sector", "price"}
       assert required.issubset(sample.columns), f"missing: {required - set(sample.columns)}"
   ```

   This is a schema check, not a ranking test — small, fast, and it
   fails the instant a provider changes its response shape.

5. **Prefer "narrow-then-fan-out" over "fan-out-then-filter".**
   `fetch(sector)` cannot silently return empty for a valid universe.
   `fetch(market) → filter(sector)` can — because the "market firehose"
   may not be a superset of your target sector. This is a design rule,
   not a test rule, but it eliminates a whole class of "silently zero"
   bugs at the architectural layer where tests can't reach.

6. **Write the real implementation before the mocks.**
   Injectable seams are a design tool, not a design shortcut. If you
   haven't called the real provider once during design, you don't yet
   know what shape it returns — you're building a mock of your
   assumption, and future mocks will inherit that assumption without
   ever being challenged. Walking-skeleton rule: **one honest live call
   first, mocks after.**

7. **Fixtures MUST produce different outputs under buggy vs. fixed code.**
   The strongest test of a regression test is: temporarily revert the
   production fix, run the test, and verify it FAILS. If the test still
   passes with the fix reverted, the fixture doesn't discriminate — the
   test is *ceremonial* even if the assertion is precise. Discovered
   the hard way across multiple review iterations of PR #331 (bd-0h2.9):
   3 of my first-draft regression tests passed under BOTH pre-fix and
   post-fix code because my fixtures had TARGET returns that dominated
   the perturbation the fix was meant to catch.

   **Discipline:** every load-bearing test gets a reverse-verification
   run at author-time. Mutate the production code the test claims to
   guard, observe the test fail, restore. If mutation doesn't fail the
   test, the fixture is wrong — reshape it (or convert to AST /
   `caplog` assertion, see R7.8 / R7.9).

8. **AST inspection beats `inspect.getsource` for wiring guards.**
   For "test that a specific kwarg is threaded through a constructor"
   or "test that this function is called with this argument," textual
   assertions on `inspect.getsource(fn)` are **defeatable by
   comment-poisoning**. Concrete failure caught in PR #331 iter-3:
   mutating `foo=foo,` → `foo=0.0,  # BUG: foo=foo disabled` passed a
   textual `"foo=foo" in src` check because the string still appeared
   inside the comment.

   ```python
   # WRONG — defeatable by comments
   assert "momentum_accel_63d=momentum_accel_63d" in inspect.getsource(fn)

   # RIGHT — walks the parsed AST, comments are stripped by the parser
   tree = ast.parse(inspect.getsource(fn))
   for node in ast.walk(tree):
       if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
           if node.func.id == "Phase6Result":
               for kw in node.keywords:
                   if kw.arg == "momentum_accel_63d":
                       assert isinstance(kw.value, ast.Name), "hardcoded literal!"
                       assert kw.value.id == "momentum_accel_63d"
   ```

   The AST is the code; the source text is the presentation. Any
   assertion at the presentation layer can be defeated by
   presentation-layer changes (comments, whitespace, formatting) that
   don't affect behavior.

9. **`caplog` assertions beat value assertions for R7.3 loud-empty branches.**
   When the load-bearing behavior is "the code emits a WARNING and
   returns 0.0," asserting on the value alone is **defeatable by
   coincidence** — the mutation may happen to produce 0.0 through a
   different code path. Assert on the WARNING substring instead:
   the warning fires only from the specific branch the mutation
   removes.

   ```python
   # WRONG — coincidence-defeatable
   assert accel == 0.0

   # RIGHT — the warning is the load-bearing signal
   with caplog.at_level(logging.WARNING, logger="my_module"):
       accel = my_function(degenerate_input)
   assert accel == 0.0
   warnings = [r for r in caplog.records if "peer set too thin" in r.getMessage()]
   assert len(warnings) == 1
   ```

   Verified via mutation testing in PR #331 iter-3: mutating
   `if len(x) < 3:` → `< 2:` correctly caused the caplog test to
   fail (0 warnings) while a naive `assert accel == 0.0` still passed.

10. **Test file module identity MUST match production module identity.**
    `caplog.at_level(logger="my_module")` targets a specific logger by
    name. If the test file imports the production module by one path
    and other code imports it by another, they resolve to DIFFERENT
    logger objects — and `caplog` captures nothing. Silent test skip.

    **Windows sys.path.insert gotcha (PR #331 iter-4):** the same file
    can be simultaneously importable as `stock_analysis` (via
    `sys.path.insert(0, ".../Analysis")`) AND `Analysis.stock_analysis`
    (via repo root). Both create distinct module identities with
    distinct loggers. Rule: within a test file, always import the
    production module by exactly one path, and use that same path in
    every `caplog.at_level(logger=...)` call.

11. **Ceremonial tests ship in EVERY iteration's first draft.**
    Empirically observed across 4 review iterations of PR #331: my
    first-draft regression tests were ceremonial in iter-1 (fixture
    dominance), iter-2 (fixture dominance), iter-3 (test duplicated
    the fixed arithmetic in the test body), and iter-4 (test used
    imported constant + wrong code path). The pattern is universal:
    if you don't reverse-verify, you ship ceremony.

    **Discipline:** the exit criterion for shipping a regression test
    is not "the test passes on the fix" — it's "the test *fails* on
    the reverted-fix and *passes* on the fix." Every load-bearing
    test needs both assertions, empirically observed.

### Applying these rules to `Analysis/` and `openbb_platform/extensions/techtrade/`

- **`Analysis/tests/`** — every new phase-level unit test that stubs a
  provider must have a matching integration test hitting `fmp_cached`
  live (they exist for P1-P7 already; keep the pattern for follow-ups).
- **`techtrade/tests/`** — for `signals`, `plan`, `scan`, `movers`,
  `segments`, `validate`, `tune`: each needs (a) a recorded-fixture
  unit test, (b) a `@pytest.mark.integration` smoke test, and
  (c) a loud-empty guard in the reducer/aggregator step.
- **`providers/fmp_cached/`** — contract tests here catch upstream API
  drift before it reaches consumers. Prefer one-per-endpoint schema
  assertions over full-fidelity response mocks.
- **Diagnostic scripts (`diag_*.py`, `investigate_*.py`)** — if you
  wrote one to root-cause a bug, it's a candidate for promotion into
  the test suite. Don't let them accumulate in `temp/` as tribal
  knowledge.

### Desktop Development

- Frontend: React + TypeScript + Tailwind CSS
- Backend: Rust with Tauri framework
- Build system: Vite for frontend, Cargo for Rust backend

---

## Analysis Module (`Analysis/`)

The `Analysis/` directory contains a standalone 7-phase single-stock investment analysis pipeline.

### Key files

| File | Purpose |
| --- | --- |
| `Analysis/stock_analysis.py` | Main module — 7 phase functions + helpers (2,100+ lines) |
| `Analysis/tests/test_stock_analysis.py` | pytest test suite — 118 tests (56 unit + 62 integration) |
| `Analysis/docs/PHASED_ANALYSIS_MASTER_PLAN.md` | Master planning document tying all phases together |
| `Analysis/docs/phases/PHASE_*.md` | Ground-truth spec for each of the 7 phases |
| `Analysis/docs/FINANCIAL_DOMAIN_GLOSSARY.md` | Beginner-friendly financial terminology reference |

### Quick start

```python
# Always use .venv_portfolio python — credentials auto-loaded from user_settings.json
from stock_analysis import AnalysisConfig, run_full_analysis

results = run_full_analysis(AnalysisConfig(symbol="MSFT"))
p7 = results["p7"]
print(p7.action_label, p7.composite_score)
```

### Provider rule

**`fmp_cached` preferred, `fmp` is fallback, never yfinance.**

**Scope update (2026-07-21):** Project #7 ("FMP Cache") has been merged into Project 1 ("Portfolio Intelligence Engine"); Project #7 is deleted. The prior "portfolio team does NOT PR to `providers/fmp_cached/`" rule is LIFTED — portfolio-team cycles now own the fmp_cached scope too. Rules 1-3 below still apply for the fallback-when-necessary path; rule 4 no longer applies.

- Always use `fmp_cached` when the endpoint exists there. `PRIMARY_PROVIDER = "fmp_cached"` remains the default constant in `stock_analysis.py`.
- Fall back to raw `fmp` **only** when `fmp_cached` genuinely does not cover the endpoint. In that case:
  1. Use `fmp` for the immediate work so the roadmap isn't blocked. Same escape valve applies to any future provider swap (e.g. if we start pulling FRED, EOD-HD, etc.): use whatever is available, keep moving.
  2. **File a GH issue** in `rashmijain02/OpenBB`, add it to Project 1, label `area:fmp-cached-gap`. Body must include: missing endpoint, calling context, what needs to be added to `providers/fmp_cached/`.
  3. Reference that issue from the code path with a `# TODO(gh-<NN>): migrate to fmp_cached once endpoint lands` comment so the debt is visible in every future diff.
  4. ~~**Do NOT implement the `fmp_cached` extension yourself.**~~ **LIFTED 2026-07-21.** Portfolio-team cycles may now add
     endpoints, fetchers, and fixtures directly to `providers/fmp_cached/` under the same PR-review discipline as the
     rest of the fork. The `area:fmp-cached-gap` label is still the right tracker for surfacing debt; but the fix can
     now land in the same session that surfaces the gap.
- **Reviewer discipline** (code-reviewer gate, owner veto): any PR introducing an `fmp` fallback that does *not* have a paired `area:fmp-cached-gap` GH issue is rejected. Codified rule, no judgment required.
- Rationale: `fmp_cached` gives reproducible tests, deterministic dev loops, and cost control. The fallback exists so a missing endpoint never blocks the roadmap — but every use of the fallback is tracked debt on Project 1.

### FMP subscription tier — mark tests when our key can't call an endpoint

**The rule.** When a fetcher is implemented against an FMP endpoint that our
current API key **cannot** successfully call (typically 402 Payment Required
because the endpoint is behind a higher FMP subscription tier), the
implementation ships but its live-call tests MUST carry a pytest marker
naming the FMP tier that would unlock it. This turns "silent skip" into
"documented gap" — future contributors and reviewers can trivially answer
*"why isn't this test running?"* without spelunking the fetcher's 402
history.

**Where the tier data lives.** `openbb_platform/providers/fmp_cached/openbb_fmp_cached/utils/plan_limited.py`
carries a structured registry `_PLAN_LIMITED[endpoint] = {"tier": str, "since": date, "notes": str}`
seeded from the #955 fixture drain. Values for `tier`: `"Starter"`, `"Premium"`,
`"Ultimate"`. The helper `is_plan_limited(endpoint)` returns `True` for any entry.

**Test-marker convention.**

1. **Recorded fixtures / unit tests**: not gated by our tier — they run
   against local snapshots. No marker needed.
2. **Integration / live-call tests** for a plan-limited endpoint:

   ```python
   @pytest.mark.integration
   @pytest.mark.plan_limited  # skipped without --run-plan-limited
   @pytest.mark.skipif(
       is_plan_limited("EndpointNameHere"),
       reason=(
           "FMP endpoint 'EndpointNameHere' requires Premium tier "
           "(see plan_limited.py). Our current key does not cover it; "
           "test authoring completed but live call gated. Run "
           "`pytest -m plan_limited --run-plan-limited` on a Premium "
           "key to exercise."
       ),
   )
   def test_endpointname_live_shape(...):
       ...
   ```

3. **Fetcher docstring**: include a one-line tier note near the top so a
   reader who lands on the fetcher via grep sees the gap without opening
   the registry:

   ```python
   class FMPCachedSomeThingFetcher(Fetcher[...]):
       """FMP some-thing fetcher (#NNNN).

       Tier: Premium. Our current key returns 402; the fetcher is
       shape-correct against the endpoint's documented schema, but
       live-call tests are skipped via `plan_limited` marker. See
       ``openbb_fmp_cached.utils.plan_limited``.
       """
   ```

**When to add the entry to `plan_limited.py`.** As soon as
`scripts/pi_fmp_record.py --endpoint <stem>` produces a 402 or
"Payment Required" — file the entry (tier, discovery date, brief note)
in the same PR that ships the fetcher. Reviewer gate: an implementation
PR that adds a fetcher against an FMP endpoint but does NOT either
(a) prove `is_plan_limited(endpoint) is False` with a green cassette
OR (b) add the registry entry + `plan_limited` test marker — must be
rejected.

**Why this rule exists.** Cassette-only coverage gives no signal on
whether a fetcher would work in the field. A `plan_limited` marker on
the live test makes "we implemented it but our key can't verify it" a
first-class state — searchable via `grep -rn plan_limited tests/`,
CI-visible, and trivially unblockable by upgrading the FMP subscription
and re-running with `--run-plan-limited`. No mystery skips.

### Running Analysis tests

```bash
# Unit tests (no API needed, ~1s)
.venv_portfolio\Scripts\python.exe -m pytest Analysis/tests/test_stock_analysis.py -m "not integration" -v

# Integration tests against MSFT + AAPL via fmp_cached (~19 min)
.venv_portfolio\Scripts\python.exe -m pytest Analysis/tests/test_stock_analysis.py -m "integration" -v
```

<!-- BEGIN ISSUE TRACKING -->
## Issue Tracking — GitHub Issues (bd retired)

This project uses **GitHub Issues** for ALL work tracking, across every
branch. The prior `bd (beads)` system has been retired repository-wide.

### Quick Reference

```bash
gh issue list --state open --assignee @me     # Your open work
gh issue list --state open --label ready      # Work available to claim
gh issue view <NN>                             # Details
gh issue edit <NN> --add-assignee @me          # Claim work
gh issue close <NN> --reason completed         # Mark complete
gh issue create --title "..." --body "..."     # New issue
```

### Rules

- Use `gh` (GitHub CLI) for ALL task tracking — do NOT use `bd`, TodoWrite,
  TaskCreate, or ad-hoc markdown TODO lists (one TodoWrite exception: D3 above).
- Do NOT run `bd` commands or create `.beads/` state in any branch.
- Cross-session memory belongs in `docs/MEMORIES.md` (checked-in file), not
  in `bd remember` or scratch `MEMORY.md` files.
- Historical `bd-XX` references in old commits/docs are read-only relics;
  do not create new ones.

## Session Completion

**When ending a work session**, complete ALL steps below. Work is NOT
complete until it is pushed and in a PR, and both need the user's yes each
time (D6 in `docs/dev-strategy.md`).

**MANDATORY WORKFLOW:**

1. **File follow-up issues** — for anything discovered but not fixed,
   `gh issue create` before closing the session.
2. **Run quality gates** (if code changed) — tests, linters, builds.
3. **Update issue status** — `gh issue close <NN>` for finished work;
   comment progress on any that remain in-flight.
4. **Handle git per D6**: commit on your feature branch; ask before
   `git push`. After a yes, push and confirm `git status` shows
   "up to date with origin".

5. **Hand off** — summarize changes, validation, issue status, and any
   blocked commit/push step.

**Critical rules:**

- Explicit user or orchestrator instructions override this block.
- Do not commit or push without clear authority from the active profile
  or the current user request.
- If a required push is blocked, stop and report the exact command + error.
<!-- END ISSUE TRACKING -->
