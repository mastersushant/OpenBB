# masterslab Docker stack

Runs the OpenBB portfolio services, the pinned OpenBB Workspace and a local
CI runner on masterslab (Ubuntu 24.04, Docker 29, Compose v5), a shared
host on the LAN. Plan and owner decisions: the 2026-12-01 masterslab
proposal (local file, not in the repo).

Everything here is named `openbb-*` (compose project `openbb`). Nothing
in these scripts stops, prunes or removes Docker objects that are not
ours. Never run `docker system|volume|network prune` on masterslab.

## Services

| Service | Container | LAN port | Needs | Health |
|---|---|---|---|---|
| OpenBB REST API | `openbb-api` | 6900 | - | `GET /widgets.json` |
| Portfolio API | `openbb-portfolio-api` | 6902 | DB, LLM | `GET /widgets.json` + DB login + LiteLLM `/v1/models` |
| Portfolio Intelligence UX | `openbb-portfolio-intel-ux` | 6120 | DB | `GET /health` + DB login |
| Jobs worker | `openbb-jobs-worker` | - | DB | worker process + DB login |
| MCP server (streamable HTTP) | `openbb-mcp-server` | 8001 (`/mcp`) | DB | `/mcp` answers + DB login |
| Workspace frontend | `openbb-workspace` | 1420 | - | nginx `/health` |
| Workspace backend | `openbb-workspace-backend` | 1421 | - | `GET /health` |
| Workspace RQ worker | `openbb-workspace-worker` | - | - | worker process |
| Workspace Redis | `openbb-workspace-redis` | - (internal) | - | `redis-cli ping` |
| Local CI runner (profile `ci`) | `openbb-ci-runner` | - | - | git, uv, `/ci` writable |

All ports bind `0.0.0.0` on masterslab (LAN-visible). Every service has
`restart: unless-stopped` and a healthcheck.

A service whose DB or LLM is not reachable yet keeps running and reports
**unhealthy** with a `WAITING ...` reason (secrets not filled in, host
unreachable, or login refused). Docker only restarts on exit, so this does
not crash-loop. `status.sh` shows these as `waiting`.

SitePing (1425) is not deployed: see "Not deployed" below.

## Layout on masterslab

| Path | Disk | Contents |
|---|---|---|
| `~/openbb-env/src/<sha>/` | SSD | extracted releases (last 3 + previous) |
| `~/openbb-env/current` | SSD | symlink to the running release |
| `~/openbb-env/secrets.env` | SSD | owner secrets, mode 600 (template until filled in) |
| `~/openbb-env/generated.env`, `workspace/` | SSD | generated stack secrets, mode 600 |
| Docker volumes `openbb-data`, `openbb-workspace-data`, `openbb-workspace-redis` | SSD | `jobs.db`, `user_settings.json` (`/data/.openbb_platform`), Workspace SQLite DB and saved state |
| `/mnt/data1/openbb-releases/` | data1 | release tarballs (last 10) |
| `/mnt/data1/openbb-backups/` | data1 | `nightly-*` (last 7) and `pre-deploy-*` (last 10) volume snapshots |
| `/mnt/data1/openbb-ci/` | data1 | CI trees, work repos, caches, logs |

## Secrets

`~/openbb-env/secrets.env` is created as a template with `CHANGE_ME`
placeholders. The owner fills it in **on masterslab** (never copy it
anywhere, never commit it):

- `FMP_API_KEY`, `FMP_CACHED_API_KEY`
- `DB_HOST=10.0.0.4`, `DB_PORT=3306`, `DB_USER=fmp_user`, `DB_PASSWORD`,
  `DB_NAME=openbb_fmp_cache_test`
- `LITELLM_BASE_URL=http://10.0.0.4:4000`, `LITELLM_API_KEY` (master key),
  and the same values as `COPILOT_PROXY_BASE_URL` (with `/v1`) and
  `COPILOT_PROXY_API_KEY`

Then apply them:

```bash
ssh masterslab ~/openbb-env/current/deploy/docker/remote.sh up
```

`init_secrets.py` also generates, once, the widget backend token
(`generated.env`) and the Workspace backend secrets and admin login
(`workspace/`). They survive redeploys. The Workspace admin login is in
`~/openbb-env/workspace/admin-credentials.json` on masterslab.

## Deploy (from Git Bash on the owner's PC)

```bash
deploy/docker/deploy.sh            # HEAD
deploy/docker/deploy.sh portfolio  # or any branch, tag or sha
```

It runs `git archive` on the commit (tracked files only) and on the pinned
`third_party/workspace` commit (the local submodule, or the fork's tarball
when it is not checked out), copies both with `scp`, then `remote.sh
install` on masterslab:

1. extracts to `~/openbb-env/src/<sha>` and archives the tarballs to
   `/mnt/data1/openbb-releases/` (last 10);
2. snapshots the volumes to `/mnt/data1/openbb-backups/pre-deploy-<sha>-*`;
3. creates missing secrets files; flips `current`;
4. builds the images (`openbb-*:<sha>`) and runs `compose up -d`;
5. initializes the Workspace admin and entity; installs the nightly
   backup cron entry;
6. waits up to 10 minutes for health, prints the status table and the
   rollback command.

## Operate

```bash
ssh masterslab ~/openbb-env/current/deploy/docker/status.sh             # health, images, disk
ssh masterslab ~/openbb-env/current/deploy/docker/compose.sh ps
ssh masterslab ~/openbb-env/current/deploy/docker/compose.sh logs -f portfolio-api
ssh masterslab ~/openbb-env/current/deploy/docker/remote.sh rollback <sha>
```

Health from the PC: `curl http://masterslab.lan:6900/widgets.json`,
`curl http://masterslab.lan:6120/health`, `http://masterslab.lan:1420`.

## Backups

`backup.sh nightly` runs from the user crontab at 03:17 (entry tagged
`# openbb-backup`) and keeps 7. Each snapshot directory holds one
`tar.gz` per volume plus `stack-generated-secrets.tar.gz` (never
`secrets.env`). To restore a volume, stop the stack
(`compose.sh stop`), then:

```bash
docker run --rm -v openbb-data:/v -v /mnt/data1/openbb-backups/<snapshot>:/b:ro \
  python:3.12-slim sh -c 'cd /v && tar -xzf /b/openbb-data.tar.gz'
```

## Local CI

```bash
deploy/docker/ci.sh HEAD -- --jobs general-linting:code-linting
```

Copies the head tree and its merge-base with `origin/portfolio` to
`/mnt/data1/openbb-ci/trees/`, starts `openbb-ci-runner` (profile `ci`),
and runs `scripts/local_ci.py` in a synthetic two-commit repo
(`origin/portfolio` = base, your branch = head). Jobs needing `pwsh` or
Docker-in-Docker report NOT-REPRODUCIBLE there.

## Owner checklist (the PC at 10.0.0.4)

1. MySQL: add the LAN address to `bind-address` (keep loopback), restart
   MySQL in a maintenance window, and grant `fmp_user` from masterslab
   only: `CREATE USER 'fmp_user'@'10.0.0.83' IDENTIFIED BY '...';`
   `GRANT <same privileges as fmp_user@localhost> ON openbb_fmp_cache_test.* TO 'fmp_user'@'10.0.0.83';`
2. Firewall: inbound TCP 3306 and 4000 allowed from 10.0.0.83 only.
3. LiteLLM: bind to 10.0.0.4 (plus loopback), require the master key,
   restart the proxy. Update the workspace `CLAUDE.md` loopback-only rule.
4. Fill in `~/openbb-env/secrets.env` on masterslab, then `remote.sh up`.
5. Before the first write-enabled start, back up `openbb_fmp_cache_test`.

## Notes and known gaps

- Package set: the full local closure found in #1311 (core, platform_api,
  backtest, fmp, fmp_cached, techtrade, portfolio, portfolio_intel,
  mcp_server, equity, etf, index, news, regulators, technical,
  portfolio_utils), installed non-editable.
- Assets: non-editable `openbb_portfolio` resolves `assets/` under
  site-packages (#1311 defect 4, fix not merged). The image symlinks
  `site-packages/assets` to the release's `extensions/portfolio/assets`.
- Data root: `HOME=/data` (volume `openbb-data`), so `jobs.db` and
  `user_settings.json` persist outside the image.
- The MCP server runs the default `platform-standard` profile. Portfolio
  profiles over HTTP require `OPENBB_MCP_SERVER_AUTH` (add it to
  `secrets.env` if needed).
- The Workspace frontend is the upstream `build:runtime` bundle served by
  nginx; `WORKSPACE_BACKEND_URL` is written to `config.js` at start.

### Not deployed

- **SitePing (1425).** The OpenBB integration exists only as uncommitted
  files in a local SitePing checkout; it hard-codes loopback origins,
  keeps its access key under Windows `%LOCALAPPDATA%`, and is documented
  as "not a multi-user or remotely exposed deployment". Exposing it on the
  LAN needs an owner decision on origins and access control, and its
  source needs to be pushed first.
