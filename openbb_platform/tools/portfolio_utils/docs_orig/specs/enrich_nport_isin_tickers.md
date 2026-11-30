# enrich_nport_isin_tickers.py -- Spec

| | |
|---|---|
| **Category** | DB loader (enrichment) |
| **Path** | `portfolio_utils/enrich_nport_isin_tickers.py` |
| **Writes** | `sec_nport_holdings.ticker` |
| **Issue** | #66 (N-PORT ISIN -> ticker enrichment); sibling of `enrich_cusip_figi.py` |

## Behaviour

- Source: distinct `isin` of `sec_nport_holdings` rows with `ticker IS NULL AND cusip IS NULL`
  (CUSIP rows belong to `enrich_cusip_figi`), biggest `value_usd` first.
- Maps via `openbb_sec.utils.openfigi.map_isins` (OpenFIGI `ID_ISIN`), picks one match with
  `select_match` (R3 ladder), batches by the rate-limit policy (10 keyless / 100 keyed).
- Writes `UPDATE ... SET ticker = %s WHERE isin = %s AND ticker IS NULL AND cusip IS NULL`,
  one transaction per batch (rollback on error, loop continues). R6: a non-null ticker is
  never overwritten, in the WHERE clause. Nothing is deleted.
- No match / ambiguous / error / ticker longer than 16 chars: left NULL; the OpenFIGI cache
  makes reruns cheap. Source tag `openfigi_nport_isin` is logged only (the table has no
  source column).
- CLI: `--dry-run --limit --max-batches --sleep --refresh --api-key --database -v`.
- Depends on `sec_nport_holdings` being populated by the N-PORT ingest (#69); with the table
  missing the CLI logs an error and exits 1.
