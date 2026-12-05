# openbb-import

Command-line client for the document import wizard (#1519, part of #1487).
It runs the same server pipeline as the Workspace wizard: hash and dedupe,
quarantine, deterministic extract, preview, and accept with an immutable
receipt. The CLI is a thin layer over `openbb_import_client.ImportClient`,
which the MCP server (#1520) reuses.

Standard library only (no third-party dependencies).

## Install

```bash
pip install -e openbb_platform/tools/openbb_import_client
```

## Configure

| Setting | Flag | Environment |
|---|---|---|
| Gateway base URL, e.g. `https://<gateway-host>/import` | `--url` | `OPENBB_IMPORT_URL` |
| Bearer token: path to a file holding it | (none) | `OPENBB_IMPORT_TOKEN_FILE` |
| CA bundle for the self-signed gateway CA | `--ca-bundle` | `OPENBB_IMPORT_CA_BUNDLE` |

- The token is read **only** from the file named by `OPENBB_IMPORT_TOKEN_FILE`.
  There is no `--token` flag and no plain token variable. Keep the file
  readable by you only.
- `https` is required. Plain `http` is accepted only for a loopback host (for
  a local service on port 6140, or an SSH tunnel).
- URLs carrying credentials, a query or a fragment are refused. Redirects are
  never followed, so the token is never sent to another host.

```powershell
$env:OPENBB_IMPORT_URL = "https://<gateway-host>/import"
$env:OPENBB_IMPORT_TOKEN_FILE = "$HOME\.openbb\import_token"
$env:OPENBB_IMPORT_CA_BUNDLE = "$HOME\.openbb\gateway-ca.pem"
```

## Commands

Every command accepts `--json`, `--url`, `--ca-bundle`, `--timeout` and `-v`
(which logs request paths and status codes only).

```bash
# Upload and wait for validation; prints the summary.
openbb-import upload positions.csv --source fidelity-positions
openbb-import upload history.csv --source fidelity-history --account-label "Brokerage 1234"
openbb-import upload register.csv --source template:account_register_csv

# All uploads (masked accounts), or one upload's summary.
openbb-import status
openbb-import status <upload_id>

# Counts, file hash, validation reasons and masked labels only.
openbb-import preview <upload_id>

# Accept a previewed upload that passed validation (awaiting review).
openbb-import accept <upload_id>

# List templates, or download blank copies (no overwrite without --force).
openbb-import templates
openbb-import templates --download ./blank --kind holding_map_csv

# Accepted-upload receipts (counts and hash prefixes).
openbb-import receipts --json
```

Sources: `fidelity-positions`, `fidelity-lots`, `fidelity-history`
(activity), `bofa-checking`, `bofa-card`, `template:<kind>` (owner inputs,
see `openbb-import templates`), or any explicit `institution:doc_type` the
wizard supports (e.g. `bofa:savings`, `fidelity:realized_gains`).

`accept` re-reads the upload's summary first. It refuses (exit 2) while the
upload is queued or running, once it is quarantined or rejected, and when it
is already accepted.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok |
| 2 | bad input, validation failure, quarantine, unknown upload |
| 3 | token file missing or token rejected |
| 4 | gateway, service or evidence store unavailable |

## Privacy

- Output never contains raw rows. Previews show counts, the file SHA-256,
  aggregated reasons (numbers collapsed to `N`) and masked labels.
- Account labels with more than 4 digits in total (separators ignored) are
  shown as `Account (****NNNN)`, the shared rule from
  `portfolio_utils/import_wizard/masking.py`.
- The token never appears in argv, logs or error messages. Errors name the
  request path, never the full URL.

## Server routes used

All behind the gateway's `/import` prefix and the wizard's bearer-token gate:
`POST /upload`, `GET /w/queue`, `POST /decide`, `GET /w/history`, plus three
JSON routes added for this client in `import_wizard/cli_api.py`:
`GET /api/uploads/{upload_id}/summary`, `GET /api/templates` and
`GET /api/templates/{kind}`.

## Tests

```bash
pytest openbb_platform/tools/openbb_import_client/tests
```

They run against a local stub HTTP server (every command, auth failure,
unavailable and unreachable paths, token hygiene, redirect refusal).
