# 2026-11-30 - N-PORT chain run evidence (#65 / #13)

Evidence for the N-PORT chain delivered by #1420 (#68) and #1433 (#67, #12, #66, #69).

## Status

- **Offline test evidence: present** (below).
- **Live-run evidence: PENDING.** A bounded `--limit 10` ingest and an XLK `holdings_for_fund`
  check require an owner-approved live run (#13). No live output exists yet and none is claimed here.

## Offline test evidence

Counts are the `def test` functions in each file (parametrized cases not expanded).

| Area | File | Tests |
|---|---|---|
| Bulk + incremental ingest (#69) | `openbb_platform/tools/portfolio_utils/tests/test_ingest_sec_nport.py` | 32 |
| ISIN -> ticker enrichment (#66) | `openbb_platform/tools/portfolio_utils/tests/test_enrich_nport_isin_tickers.py` | 16 |
| N-PORT index + read helpers (#68) | `openbb_platform/providers/sec/tests/test_nport_index.py` | 29 |
| OpenFIGI mapping incl. ISIN/SEDOL (#67) | `openbb_platform/providers/sec/tests/test_openfigi.py` | 30 |

Key behaviours covered by name in `test_ingest_sec_nport.py`: bulk fails loudly on unexpected headers,
bulk resume after cursor, crash-then-rerun without duplicates, completed run clears the cursor,
incremental idempotency, `--dry-run` writes nothing, `--database` is authoritative.

## Known limitations

- Bulk TSV headers are unverified against a real SEC data set; a missing required column raises
  `RuntimeError` naming it and nothing is written.
- Bulk mode has no per-filing error isolation yet: #1432.

## Pending live checks (#13)

1. `python -m portfolio_utils.ingest_sec_nport --mode incremental --cik <CIK> --limit 10`
   against an owner-approved database. Record row counts for `sec_nport_filings` / `sec_nport_holdings`.
2. `holdings_for_fund("XLK")` returns the latest filing's holdings with `report_date`.
3. Re-run step 1 and confirm no new rows (idempotency).

Output of these steps will be added here once the run is approved.
