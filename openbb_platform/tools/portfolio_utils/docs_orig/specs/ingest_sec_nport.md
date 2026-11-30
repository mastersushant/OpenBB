# ingest_sec_nport.py -- Spec

| | |
|---|---|
| **Category** | DB loader (ingest) |
| **Path** | `portfolio_utils/ingest_sec_nport.py` |
| **Writes** | `sec_nport_filings`, `sec_nport_holdings`, `sec_nport_ingest_runs` |
| **Issue** | #69 (ingest_sec_nport CLI); part of #13 (N-PORT bulk + incremental ingest) |
| **Design** | `docs/designs/etf_holdings/99-sec-nport-bulk-and-incremental-ingest.md` |

## CLI

`python -m portfolio_utils.ingest_sec_nport --mode {bulk,incremental} [--quarter 2026Q1] [--cik CIK ...]
[--etf-only] [--limit N] [--sleep S] [--dry-run] [--database DB] [--with-raw] [--max-runtime S] [-v]`

Exit codes: 0 ok (including a `--max-runtime` stop), 1 aborted (SEC User-Agent not configured, bulk
discovery empty, quarter not published, DB/write error in bulk), 2 usage error.

## Behaviour

- Every SEC request goes through `openbb_sec.utils.sec_http.get` (User-Agent from `user_settings.json` /
  `SEC_USER_AGENT`; missing config is a hard error). No contact details are hardcoded.
- Schema and upsert SQL are owned by `openbb_sec.utils.nport_index` (`UPSERT_FILING_SQL`,
  `UPSERT_HOLDINGS_SQL`); the tool creates tables with `init_nport_index()` unless `--dry-run`.
- Nothing is deleted. Every write is `INSERT ... ON DUPLICATE KEY UPDATE`; a filing and its holdings are
  written in one transaction (rollback on error).
- `--etf-only` restricts to `(cik, series_id)` pairs in `sec_nport_fund_map` with `is_etf=1, is_uit=0`.
- `--with-raw` stores the raw envelope on the filing; otherwise only `raw_xml_sha256` + URL (G2).

### incremental

1. CIKs from `--cik` (repeatable) or, with `--etf-only`, from the fund map.
2. Submissions API -> NPORT-P / NPORT-P/A accessions not yet in `sec_nport_filings`.
3. `--dry-run` stops here (counts only). Otherwise each new accession is fetched from the archive
   (`--sleep` between requests), parsed by `nport_parser`, upserted with source `sec_nport_archive`.
4. A failed fetch/write is logged and skipped (stats `errors`); filings with no holdings / series /
   period are skipped with a warning so they are retried next run. `--limit` caps accessions per run.

### bulk

1. `discover_quarter_zips()` (raises `BulkDiscoveryEmpty` on an empty page); unknown quarter -> exit 1.
   `--dry-run` prints the ZIP URL and exits.
2. Download to a temp file (G6), join `SUBMISSION` + `REGISTRANT` + `FUND_REPORTED_INFO` (+ optional
   `IDENTIFIERS` for ISIN), stream `FUND_REPORTED_HOLDING`, group by accession, flush in batches of
   `BULK_BATCH_ROWS` (2000) rows **on accession boundaries**, source `sec_nport_bulk`.
3. After each committed batch, `record_resume_cursor(quarter, member, last_accession)`. On restart the
   cursor accession and everything before it (file order) are skipped; a cursor that is never found is an
   error (exit 1, nothing written). A completed run appends a `bulk` row to `sec_nport_ingest_runs`, which
   clears the cursor. `--max-runtime` and `--limit` stop early and keep the cursor.
4. **Headers unverified against a real SEC data set** (names written from memory; no local authoritative
   source). Each TSV is checked for its required columns (`REQUIRED_COLUMNS`); a missing one raises
   `RuntimeError` naming it, nothing is written. Error isolation for bulk mode (one bad filing should not abort the quarter) is tracked in #1432.
5. Assumption: the holdings TSV is grouped by accession. Bulk tickers are not populated
   (see `enrich_nport_isin_tickers`, #66).

## Tests

`tests/test_ingest_sec_nport.py` (offline: SEC HTTP mocked at `sec_http.get`, SQLite store fake, recorded
N-PORT envelope fixture, in-memory ZIP). Mutation-checked: resume skip, cursor save, known-accession skip,
run-completion record.
