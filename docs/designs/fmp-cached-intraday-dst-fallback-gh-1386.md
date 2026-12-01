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
has been run against the live database except a read-only dry run.

### Preconditions (all required before `--apply`)

1. **Stop every fmp_cached writer and deploy the new code first**: fetchers,
   the fmp_cached MCP server, notebooks/agents using `fmp_cached`, and cache
   refresh jobs such as `fetch_position_history.py`. An old-code process
   writes rows without `ts_utc`. After the swap `ts_utc` is `NOT NULL` with
   no default, so under strict mode such an INSERT fails (error 1364); on a
   non-strict server it would store `0000-00-00` and `ON DUPLICATE KEY`
   would overwrite another bar.
2. **Strict sql_mode**: the server's global `sql_mode` contains
   `STRICT_TRANS_TABLES` or `STRICT_ALL_TABLES`. The script checks
   `@@GLOBAL.sql_mode` and refuses `--apply` (exit 2, nothing changed)
   otherwise.
3. **Backup**:
   `mysqldump --single-transaction openbb_fmp_cache_test equity_intraday_historical > equity_intraday_historical-pre-1386.sql`
4. **Dry run shows 0 potential collisions**:
   `python scripts/fmp_cached_migrate_intraday_utc.py --database openbb_fmp_cache_test`
5. **No long transactions open**: the dry run prints the count of
   `information_schema.innodb_trx` rows (read-only). Check
   `SELECT trx_id, trx_started, trx_mysql_thread_id FROM information_schema.innodb_trx`
   and let any long one finish before applying. The application user usually
   lacks the PROCESS privilege (MySQL error 1227); the script then prints
   `open InnoDB transactions: unknown` and `--apply` refuses. As an admin run
   `SELECT COUNT(*) FROM information_schema.innodb_trx`; if it is 0, rerun
   `--apply` with `--confirm-no-open-transactions` (records that you checked).
   A known count above 0 always refuses.

### Apply (owner approval required)

`python scripts/fmp_cached_migrate_intraday_utc.py --apply --database openbb_fmp_cache_test --batch-size 5000`

Exit 0 = migrated; exit 2 = aborted (database mismatch, non-strict
sql_mode, NULLs or collisions; the unique key is unchanged). A crash
mid-backfill is safe: rerun the same command. A rerun after success does
nothing. Fetchers on the new code pick up each state on their next call; no
restart. If the schema check itself fails, the new code refuses to write
(fails closed) rather than writing in old mode.

### DDL clauses and metadata locks

- Step 1 `ADD COLUMN ... ALGORITHM=INPLACE, LOCK=NONE`: online, reads and
  writes continue.
- Step 4 is one `ALTER` (add the new unique key, drop the old one, make
  `ts_utc NOT NULL`) with `ALGORITHM=INPLACE, LOCK=SHARED`. `LOCK=NONE` is
  technically valid here, but `SHARED` blocks writes for the short build so
  nothing can insert a NULL or a duplicate after the re-check; reads
  continue. `INPLACE` fails rather than silently falling back to a table
  copy. If a NULL or duplicate did appear, the whole `ALTER` fails and the
  old key stays.
- `--apply` runs steps 1-4 on **one dedicated connection** taken from
  fmp_cached's pool (same config and pinned `--database`, re-verified with
  `SELECT DATABASE()` on that connection) and closed at the end. A session
  variable binds only the connection it is set on, so the script first runs
  `SET SESSION lock_wait_timeout = 30` there, then the `ADD COLUMN`, the
  backfill batches, the re-check of NULLs and collisions immediately before
  step 4, and step 4 itself, all on that same connection; it aborts if the
  re-check finds anything. The dry run stays read-only and opens no such
  session. (`SET STATEMENT ... FOR` is MariaDB-only, so it is not used.)
- Every `ALTER` needs an exclusive metadata lock briefly at its start and
  end. It waits for open transactions that touched the table, and while it
  waits, new queries on the table queue behind it. The 30 s timeout turns
  an indefinite stall into error 1205 (`Lock wait timeout exceeded`); the
  table is unchanged, so finish or kill the blocking transaction and rerun.

## Lost hours

Rows already overwritten cannot be recovered from the cache: the survivor holds
whichever occurrence was written last, and is labelled fold=0 by the backfill.
After phase 2 the gap check for 24h assets sees the missing fold=1 hour and
refetches it from FMP, which rewrites both hours with correct keys. No manual
recovery is needed.

## Rollback

Phase 1: revert the commit. Phase 2: restore the old unique key only while no
fall-back duplicates have been written since the migration (two rows with the
same `(symbol, interval_type, ts)` would violate it). Check first; it must
return no rows:

```sql
SELECT symbol, interval_type, ts, COUNT(*) FROM equity_intraday_historical
GROUP BY symbol, interval_type, ts HAVING COUNT(*) > 1;
```

Stop the writers, deploy the old code, then:

```sql
ALTER TABLE equity_intraday_historical
  ADD UNIQUE KEY unique_symbol_interval_ts (symbol, interval_type, ts),
  DROP INDEX unique_symbol_interval_ts_utc,
  MODIFY COLUMN ts_utc DATETIME(0) NULL;
```

Making `ts_utc` nullable again lets old-code INSERTs (which omit it) succeed;
dropping the column is then optional. If duplicates exist, restore from the
pre-migration `mysqldump` instead.
