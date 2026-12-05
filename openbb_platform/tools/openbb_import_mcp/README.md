# openbb-import-mcp

Stdio MCP server for the document import wizard (#1520, part of #1487). It
lets agents such as Claude Code drive imports without a browser. Every tool
calls `openbb_import_client.ImportClient` (#1519), so the CLI and the MCP
server share one code path.

Built on the `mcp` Python SDK (FastMCP), already pinned in the repo by
`openbb-fmp-cached-mcp` (`mcp>=1.30.0,<2`).

## Install

```bash
pip install -e openbb_platform/tools/openbb_import_client
pip install -e openbb_platform/tools/openbb_import_mcp
```

## Configure

| Environment | Meaning |
|---|---|
| `OPENBB_IMPORT_URL` | Gateway base URL, e.g. `https://<gateway-host>/import` (same rules as the CLI) |
| `OPENBB_IMPORT_TOKEN_FILE` | Path to the file holding the bearer token |
| `OPENBB_IMPORT_CA_BUNDLE` | Optional CA bundle for the self-signed gateway CA |
| `OPENBB_IMPORT_ALLOWED_DIRS` | Folders `import_upload` may read, separated by the OS path separator (`;` on Windows, `:` elsewhere) |

The token is read from the file on each call. It is never returned in a tool
result, logged, or included in an error.

## Tools

| Tool | Changes state | Returns |
|---|---|---|
| `import_sources` | no | supported `source` values |
| `import_upload(path, source)` | uploads a file for validation (nothing is published) | upload summary |
| `import_status(upload_id?)` | no | one summary, or every upload (masked accounts) |
| `import_preview_summary(upload_id)` | no | counts, file SHA-256, reasons, masked labels, `ready_to_accept` |
| `import_accept(upload_id)` | **yes**: the only state-changing tool | upload id, SHA-256, `state: accepted` |
| `import_templates` | no | template kinds, labels and file names |
| `import_receipts` | no | accepted-upload receipts (counts and hash prefixes) |

`import_accept` refuses an upload unless `import_preview_summary` was run for
it in this server session and reported `ready_to_accept: true`, and the file
hash has not changed since. The gateway then checks the upload state again.

## Privacy

- Results are built from an explicit field whitelist: counts, hashes,
  statuses, validation and quarantine reasons, and masked labels. Any other
  field the gateway sends (row records, previews, raw text) is dropped.
  Account labels with more than 4 digits become `Account (****NNNN)`.
- Tools never return row contents, raw values or file text, so raw brokerage
  exports never enter model context.
- `import_upload` accepts only absolute paths to files under
  `OPENBB_IMPORT_ALLOWED_DIRS`. Any `..` component is refused. The path is
  resolved (symlinks and junctions followed) and the real path must stay
  inside an allowed folder. With no allowed folders configured, every upload
  is refused.
- Errors carry the client's cleaned message only, never paths, the token or
  a traceback.

## Register with Claude Code

Project-scoped `.mcp.json` (keep the token in a file readable by you only):

```json
{
  "mcpServers": {
    "openbb-import": {
      "type": "stdio",
      "command": "openbb-import-mcp",
      "args": [],
      "env": {
        "OPENBB_IMPORT_URL": "https://<gateway-host>/import",
        "OPENBB_IMPORT_TOKEN_FILE": "<home>/.openbb/import_token",
        "OPENBB_IMPORT_CA_BUNDLE": "<home>/.openbb/gateway-ca.pem",
        "OPENBB_IMPORT_ALLOWED_DIRS": "<exports-folder>"
      }
    }
  }
}
```

Or: `claude mcp add openbb-import -- openbb-import-mcp` with the same
variables set in the environment. `python -m openbb_import_mcp` also starts
the server.

## Tests

```bash
pytest openbb_platform/tools/openbb_import_mcp/tests
```

They start the server as a subprocess and drive every tool over stdio with the
MCP client against a local stub gateway. The stub plants synthetic row values
in the uploaded file and in extra response fields, and the tests assert none
appears in any tool result or in the server's stderr. Path tests cover the
allowlist, `..` traversal, prefix look-alike folders, and symlinks and NTFS
junctions that point out of the allowlist.
