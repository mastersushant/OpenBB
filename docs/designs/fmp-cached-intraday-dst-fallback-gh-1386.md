# Intraday bars on the DST fall-back night (#1386)

Status: phase 1 shipped (detection + UTC key derivation); phase 2 (key change and
migration) designed here, not yet implemented.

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
