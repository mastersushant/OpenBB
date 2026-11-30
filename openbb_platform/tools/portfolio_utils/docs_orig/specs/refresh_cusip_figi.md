# refresh_cusip_figi.py -- Spec

| | |
|---|---|
| **Category** | DB loader (maintenance) |
| **Path** | `portfolio_utils/refresh_cusip_figi.py` (thin wrapper; was `Tools/refresh_cusip_figi.py` before the gh-1628 rehome) |
| **Writes** | `sec_13f_cusip_map` (update in place, never delete), reads/writes `openfigi_map_cache` |
| **Issue** | #12 (refresh stale FIGI values) |

## Purpose

FIGIs can change after corporate actions, so `sec_13f_cusip_map.figi` ages.
This entry point re-queries old rows. It adds no logic of its own: it calls
`enrich_cusip_figi.main` with `--refresh-stale` forced on.

## CLI

```
python -m portfolio_utils.refresh_cusip_figi --dry-run
python -m portfolio_utils.refresh_cusip_figi --limit 100
python -m portfolio_utils.refresh_cusip_figi --staleness-days 540 --limit 50
```

Flags are those of `enrich_cusip_figi.py` (`--database --sleep --api-key
--max-batches --dry-run --limit --staleness-days -v`).

## Behaviour

`--refresh-stale [--staleness-days N] [--limit K] [--dry-run]` re-queries rows of
`sec_13f_cusip_map` with `source IN ('openfigi','seed','fmp_profile')` and
`updated_at` older than N days (default 540, ~18 months), oldest first, via
`map_cusips(refresh=True)`, and updates them in place (no deletes):

- FIGI unchanged: bump `updated_at` only (so a rerun does not re-query it).
- FIGI changed: WARN-log cusip, ticker, old and new FIGI; update `figi`
  (`ticker`/name/title_class too, but only for `source='openfigi'`; seed and
  fmp_profile tickers are never touched, R6).
- Not found / now ambiguous: `openfigi` rows become `openfigi_ambiguous` (R4);
  seed / fmp_profile keep their source. Stored values are kept.
- API error: row skipped, retried next run. `--dry-run` lists rows only (no API
  calls, no writes).

API: `select_stale_rows(staleness_days=, limit=)`, `refresh_stale_figis(rows, api_key=, dry_run=)`.
