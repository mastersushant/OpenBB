# Intraday bars on the DST fall-back night (#1386)

Status: phase 1 shipped (detection + UTC key derivation). Phase 2 (runtime,
new-table DDL and migration script) built and tested offline on 2026-11-30;
not yet applied to any live database (needs owner approval after a dry run).

## Problem

`equity_intraday_historical` is keyed `UNIQUE (symbol, interval_type, ts)`, where
`ts` is a naive New York wall-clock bar start. On the November fall-back night
01:00-01:59 ET happens twice (EDT, then EST). FMP sends both hours as identical
naive strings, so the upsert's `ON DUPLICATE KEY UPDATE` writes one hour over the
other. Equities never trade at 01:00 ET; since #1304 crypto and forex do, so 24h
assets lose one hour per year per interval.

## Phase 1 (this change)

- `_utc_keys(stamps)` maps naive ET bar starts to naive UTC instants. The
  repeated hour is resolved by response order: in a time-ordered batch (either
  direction), the clock repeating or running backwards inside the ambiguous
  window marks the standard-time (fold=1) hour. Without an earlier repeat in the
  batch, a bar keeps the daylight-time reading (fold=0).
- `_upsert_intraday_rows` logs `DST fall-back: N bar(s) ... will be overwritten`
  when a batch holds such collisions. The write path and the public fetcher API
  are unchanged.

## Phase 2 (needs owner approval before it touches the live database)

New column `ts_utc DATETIME(0) NULL`, filled from `_utc_keys` on every write;
`ts` stays the naive ET value the API returns, so the output shape is unchanged.

Reads: sort by `COALESCE(ts_utc, <ts as fold=0 UTC>)` in Python; `_merge_tail`
and gap checks key on the UTC instant. Old rows (`ts_utc IS NULL`) are read as
fold=0, which is correct for every hour except the one already lost.

Migration script `scripts/fmp_cached_migrate_intraday_utc.py`, never run on
import, fetch or startup:

1. `--dry-run` (default): counts only: rows with `ts_utc IS NULL`, rows in an
   ambiguous hour, and collisions (two rows that would map to the same
   `ts_utc`, possible only for spring-forward non-existent times).
2. `--apply --database <name>`: pins the database with the
   `portfolio_utils/db_target.py` pattern (`_database_override` ContextVar, then
   verify `SELECT DATABASE()` or abort) and logs only the database name.
   Steps, each idempotent and resumable:
   a. `ALTER TABLE ... ADD COLUMN ts_utc` if missing.
   b. Backfill in primary-key batches `WHERE ts_utc IS NULL`, computing UTC in
      Python (MySQL time-zone tables may be absent).
   c. Abort if any collision exists. Otherwise swap the unique key to
      `(symbol, interval_type, ts_utc)`, make `ts_utc NOT NULL`, keep a
      non-unique `(symbol, interval_type, ts)` index for reads.
   No row is deleted at any step.
3. Fresh tables get the new DDL directly.

### As built

- `openbb_fmp_cached/utils/intraday_utc.py` holds the UTC mapping and reads
  the table's state from `information_schema.COLUMNS` on every call until it
  is migrated (then cached): `old` (no `ts_utc`), `mid` (nullable, unique key
  still on `ts`), `utc` (NOT NULL, unique key on `ts_utc`). The runtime never
  alters the table.
- Writes fill `ts_utc` in `mid` and `utc`. Reads select it when present and
  sort by `COALESCE(ts_utc, ts as fold=0)`. `_merge_tail` keys on the UTC
  instant. The 24h interior gap check measures UTC holes only in `utc`
  state; before that a lost fall-back hour cannot be stored, so it would
  refetch forever.
- New tables (`cache_schema`) are created in the final state: `ts_utc NOT
  NULL`, `UNIQUE (symbol, interval_type, ts_utc)`, plus the existing
  non-unique `idx_symbol_interval_ts`.
- The script aborts before any change when the dry-run survey finds
  potential collisions, and again before the key swap when any
  `(symbol, interval_type, ts_utc)` group has two rows. Key swap and
  NOT NULL are one `ALTER TABLE`.

## Operator runbook (phase 2)

Run from a checkout with this change, using the project venv. Nothing below
has been run against the live database.

1. Dry run (read-only, prints counts only):
   `python scripts/fmp_cached_migrate_intraday_utc.py --database openbb_fmp_cache_test`
2. Back up the table (the script only prints this reminder):
   `mysqldump --single-transaction openbb_fmp_cache_test equity_intraday_historical > equity_intraday_historical-pre-1386.sql`
3. Apply (owner approval required):
   `python scripts/fmp_cached_migrate_intraday_utc.py --apply --database openbb_fmp_cache_test --batch-size 5000`
   Exit 0 = migrated; exit 2 = aborted (database mismatch or collisions;
   the unique key is unchanged). A crash mid-backfill is safe: rerun the
   same command. A rerun after success does nothing.
4. Running fetchers pick up each state on their next call; no restart.

## Lost hours

Rows already overwritten cannot be recovered from the cache: the survivor holds
whichever occurrence was written last, and is labelled fold=0 by the backfill.
After phase 2 the gap check for 24h assets sees the missing fold=1 hour and
refetches it from FMP, which rewrites both hours with correct keys. No manual
recovery is needed.

## Rollback

Phase 1: revert the commit. Phase 2: restore the old unique key
`(symbol, interval_type, ts)` only after resolving fall-back pairs (they would
violate it); dropping `ts_utc` is then safe. Take a `mysqldump` of the table
before applying.
