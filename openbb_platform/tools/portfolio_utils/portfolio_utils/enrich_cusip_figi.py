r"""Tools/enrich_cusip_figi.py -- broad ticker->CUSIP coverage via OpenFIGI (#93).

Walks the un-tickered CUSIPs in ``sec_13f_holdings`` (left-anti-joined against
``sec_13f_cusip_map``), batches them through OpenFIGI /v3/mapping, picks the
US-composite match via ``select_match()`` (R3), and upserts the result into
``sec_13f_cusip_map`` with ``source='openfigi'`` (or ``'openfigi_ambiguous'``
on skip per R4).

Read the design at docs/designs/quant_trading/93-openfigi-ticker-cusip-resolver.md
for the locked decisions (L1-L8, R1-R9).

Usage
=====

    .venv_win\\Scripts\\python.exe Tools/enrich_cusip_figi.py --dry-run
    .venv_win\\Scripts\\python.exe Tools/enrich_cusip_figi.py --limit 100
    .venv_win\\Scripts\\python.exe Tools/enrich_cusip_figi.py --refresh --limit 50
    .venv_win\\Scripts\\python.exe Tools/enrich_cusip_figi.py --audit-disagreements --limit 25

Flags mirror Tools/populate_cusip_map.py plus the five #93-specific ones
(--max-batches --since --reresolve-flagged --audit-disagreements --refresh).
"""

from __future__ import annotations

import argparse
import logging
import math
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Make stdout + stderr UTF-8 on Windows (cp1252 default raises UnicodeEncodeError
# on non-ASCII WARN/ERROR log records). Mirrors Tools/populate_cusip_map.py's
# guard verbatim -- the `errors="replace"` is what keeps a single odd byte from
# aborting a long enrichment loop.
if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Load .env from repo root so OPEN_FIGI_API_KEY (and other dev creds) reach
# os.environ before resolve_credentials() runs its R2 ladder. Mirrors
# Tools/populate_cusip_map.py:77-79. Soft-import: if python-dotenv is not
# installed we silently continue (creds may still come from the OS env or
# user_settings).
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
try:
    from dotenv import load_dotenv  # noqa: PLC0415

    load_dotenv(_PROJECT_ROOT / ".env", override=True)
except ImportError:  # pragma: no cover -- dotenv is in dev deps but not required
    pass

# Add SEC + fmp_cached provider source dirs to sys.path so this script runs as a
# bare ``python Tools/enrich_cusip_figi.py`` without requiring an editable install
# of every provider (mirrors populate_cusip_map.py's sys.path mutations).
_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "openbb_platform" / "providers" / "sec"))
sys.path.insert(0, str(_REPO_ROOT / "openbb_platform" / "providers" / "fmp_cached"))

logger = logging.getLogger("enrich_cusip_figi")

SOURCE_OPENFIGI = "openfigi"
SOURCE_AMBIGUOUS = "openfigi_ambiguous"


# ---------------------------------------------------------------------------
# R5 source query -- distinct un-mapped CUSIPs ranked by latest-period held USD
# ---------------------------------------------------------------------------

# The fmp_cached `execute_query` helper checks the FIRST WORD of the query to
# decide whether to return rows (`fetchall`) or a rowcount (`int`). It only
# treats statements starting with "SELECT" as queries -- a leading "WITH" CTE
# silently returns 0. So we express the latest-period-per-filer join inline as
# subqueries rather than a CTE chain.
SELECT_UNMAPPED_CUSIPS_SQL = """
SELECT r.cusip
FROM (
    SELECT lr.cusip, SUM(lr.value_usd) AS held_usd
    FROM (
        SELECT h.cusip, h.value_usd
        FROM sec_13f_holdings h
        JOIN (
            SELECT filer_cik, MAX(period) AS max_period
            FROM sec_13f_holdings
            GROUP BY filer_cik
        ) lp
          ON lp.filer_cik = h.filer_cik AND lp.max_period = h.period
        WHERE h.put_call IS NULL
          AND CHAR_LENGTH(h.cusip) = 9
    ) lr
    GROUP BY lr.cusip
) r
LEFT JOIN sec_13f_cusip_map m ON m.cusip = r.cusip
WHERE (m.cusip IS NULL)
   OR (m.ticker IS NULL
       AND (m.source IS NULL
            OR m.source NOT IN ('seed','fmp_profile','openfigi','openfigi_ambiguous')))
ORDER BY r.held_usd DESC
"""

SELECT_FLAGGED_CUSIPS_SQL = """
SELECT cusip
FROM sec_13f_cusip_map
WHERE source = 'openfigi_ambiguous'
ORDER BY updated_at ASC
"""


def _db():
    """Lazy import of the fmp_cached database module (same pattern as openfigi._db)."""
    from openbb_fmp_cached.utils import database as _database  # noqa: PLC0415

    return _database


# SQL string is duplicated from openbb_sec.utils.thirteen_f_index.upsert_cusip_map
# verbatim. We can't reuse the helper directly because it runs through
# fmp_cached.execute_many which uses autocommit=True -- partial-write under
# executemany failure would silently violate R5. The helper here opens its own
# connection, flips autocommit off, and uses BEGIN/COMMIT/ROLLBACK so a failed
# batch leaves zero rows behind (R5 "drop in-flight batch on uncaught error,
# never partial-upsert").
_UPSERT_CUSIP_MAP_SQL = """
INSERT INTO sec_13f_cusip_map
    (cusip, issuer_name, ticker, title_class, figi, source, updated_at)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
    issuer_name = VALUES(issuer_name),
    ticker      = COALESCE(VALUES(ticker), ticker),
    title_class = COALESCE(VALUES(title_class), title_class),
    figi        = COALESCE(VALUES(figi), figi),
    source      = VALUES(source),
    updated_at  = VALUES(updated_at)
"""


def transactional_upsert_cusip_map(rows: list[tuple], sql: str | None = None) -> int:
    """Upsert into sec_13f_cusip_map inside an explicit transaction.

    Unlike openbb_sec.utils.thirteen_f_index.upsert_cusip_map (which goes
    through fmp_cached.execute_many with autocommit=True), this helper opens
    its own pymysql connection, sets autocommit off, executes the upsert
    inside a transaction, and commits only on full success. Any exception
    triggers a rollback so the batch is all-or-nothing -- honoring R5's
    "drop in-flight batch on uncaught error, never partial".

    ``sql`` overrides the statement (default: the upsert above); #12's
    ``refresh_stale_figis`` passes ``_REFRESH_UPDATE_SQL``.

    Returns cursor.rowcount on commit; raises whatever pymysql raised on
    failure (caller's outer try/except logs and continues to the next batch).
    """
    if not rows:
        return 0
    pool = _db().get_connection_pool()
    with pool.get_connection() as conn:
        # The fmp_cached pool always hands out autocommit=True connections;
        # flip it off for the duration of this batch's executemany.
        conn.autocommit(False)
        try:
            with conn.cursor() as cursor:
                cursor.executemany(sql or _UPSERT_CUSIP_MAP_SQL, rows)
                rowcount = cursor.rowcount
            conn.commit()
            return rowcount
        except Exception:
            conn.rollback()
            raise
        finally:
            # Restore autocommit so the next caller of the pool sees the
            # connection in its normal mode (the pool reuses connections).
            conn.autocommit(True)


def select_target_cusips(
    *, since: str | None, reresolve_flagged: bool, limit: int | None
) -> list[str]:
    """R5 source query. Returns up to ``limit`` distinct CUSIPs ordered by held USD."""
    if reresolve_flagged:
        rows = _db().execute_query(SELECT_FLAGGED_CUSIPS_SQL)
    elif since:
        sql = SELECT_UNMAPPED_CUSIPS_SQL.replace(
            "WHERE h.put_call IS NULL",
            "WHERE h.put_call IS NULL AND h.updated_at >= %s",
            1,
        )
        rows = _db().execute_query(sql, (since,))
    else:
        rows = _db().execute_query(SELECT_UNMAPPED_CUSIPS_SQL)

    cusips = [r["cusip"] for r in (rows or []) if r.get("cusip")]
    if limit is not None:
        cusips = cusips[:limit]
    return cusips


# ---------------------------------------------------------------------------
# Enrichment loop -- map -> select -> upsert (per-batch transactional, R5)
# ---------------------------------------------------------------------------


def _row_for_upsert(
    cusip: str,
    match,
    issuer_hint: str | None = None,
    *,
    source: str = SOURCE_OPENFIGI,
) -> tuple:
    """Build a sec_13f_cusip_map upsert tuple from a select_match() result.

    The schema's 7-tuple is ``(cusip, issuer_name, ticker, title_class, figi,
    source, updated_at)`` (see thirteen_f_index.py:240-261). For ambiguous /
    no-match rows we persist NULL ticker + ``source='openfigi_ambiguous'`` (R4).
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if match is None:
        return (cusip, issuer_hint or "", None, None, None, source, now)
    return (
        cusip,
        match.get("name") or issuer_hint or "",
        match.get("ticker"),
        # 'Common Stock' / 'Preferred Stock' -> title_class (R3, the picked
        # security type is persisted so downstream consumers can filter).
        match.get("securityType2"),
        match.get("figi"),
        source,
        now,
    )


def _existing_row(cusip: str) -> dict | None:
    rows = _db().execute_query(
        "SELECT ticker, source FROM sec_13f_cusip_map WHERE cusip=%s",
        (cusip,),
    )
    return rows[0] if rows else None


def enrich(
    cusips: list[str],
    *,
    api_key: str | None,
    refresh: bool,
    dry_run: bool,
    audit_disagreements: bool,
    max_batches: int | None,
    extra_sleep: float = 0.0,
) -> dict:
    """Map -> select -> upsert. Returns a stats dict and emits a final summary log.

    Per-batch transactional upsert (R5 "drop in-flight batch on uncaught error,
    never partial"): both the map step AND the upsert step are guarded; if
    either raises mid-batch, ``transactional_upsert_cusip_map`` rolls back and
    nothing from that batch is persisted. The outer try/except logs the failure
    and the loop continues with the next batch.

    ``extra_sleep`` adds a fixed delay between batches, layered on top of the
    ``RateLimitPolicy``'s per-minute pacing (honors --sleep CLI flag).
    """
    from openbb_sec.utils.openfigi import (  # noqa: PLC0415
        RateLimitPolicy,
        map_cusips,
        select_match,
    )

    policy = RateLimitPolicy.keyed() if api_key else RateLimitPolicy.keyless()
    stats = {
        "requested": len(cusips),
        "mapped_ok": 0,
        "ambiguous": 0,
        "no_match": 0,
        "errors": 0,
        "disagreements": 0,
        "written": 0,
    }

    # Window the work into ``policy.batch_size`` chunks to keep the per-batch
    # transactional upsert window bounded and predictable.
    total_chunks = math.ceil(len(cusips) / max(1, policy.batch_size))
    if max_batches is not None:
        total_chunks = min(total_chunks, max_batches)
        cusips = cusips[: total_chunks * policy.batch_size]

    for batch_idx in range(total_chunks):
        chunk = cusips[batch_idx * policy.batch_size : (batch_idx + 1) * policy.batch_size]
        if not chunk:
            break
        logger.info("batch %d/%d: %d cusips", batch_idx + 1, total_chunks, len(chunk))
        try:
            results = map_cusips(chunk, api_key=api_key, policy=policy, refresh=refresh)
        except Exception as exc:  # noqa: BLE001 -- drop the in-flight batch, never partial-upsert
            logger.error("batch %d dropped (map failure): %s", batch_idx + 1, exc)
            stats["errors"] += len(chunk)
            if extra_sleep > 0 and batch_idx + 1 < total_chunks:
                time.sleep(extra_sleep)
            continue

        rows_to_upsert: list[tuple] = []
        for cusip in chunk:
            job = results.get(cusip)
            if job is None or "error" in (job or {}):
                stats["errors"] += 1
                continue
            match = select_match(job)
            if match is None:
                # No match OR ambiguous -- both persist as a flagged row (R4)
                # so future runs anti-join past them.
                if not (job.get("data") or []):
                    stats["no_match"] += 1
                else:
                    stats["ambiguous"] += 1
                if not (dry_run or audit_disagreements):
                    rows_to_upsert.append(
                        _row_for_upsert(cusip, None, source=SOURCE_AMBIGUOUS)
                    )
                continue

            stats["mapped_ok"] += 1
            if audit_disagreements:
                existing = _existing_row(cusip)
                if (
                    existing
                    and existing.get("ticker")
                    and existing["ticker"] != match.get("ticker")
                ):
                    stats["disagreements"] += 1
                    logger.warning(
                        "OpenFIGI disagreement: cusip=%s existing=%s (%s) openfigi=%s",
                        cusip,
                        existing["ticker"],
                        existing.get("source"),
                        match.get("ticker"),
                    )
                continue  # audit mode never writes

            if dry_run:
                continue
            rows_to_upsert.append(_row_for_upsert(cusip, match))

        if rows_to_upsert:
            try:
                written = transactional_upsert_cusip_map(rows_to_upsert)
            except Exception as exc:  # noqa: BLE001 -- batch rolled back; loop continues
                logger.error(
                    "batch %d upsert rolled back (%d rows lost): %s",
                    batch_idx + 1, len(rows_to_upsert), exc,
                )
                stats["errors"] += len(rows_to_upsert)
            else:
                stats["written"] += written

        # --sleep -- extra throttling layered on top of RateLimitPolicy's per-
        # minute pacing inside map_cusips. Skip after the last batch.
        if extra_sleep > 0 and batch_idx + 1 < total_chunks:
            time.sleep(extra_sleep)

    logger.info(
        "enrich complete: requested=%d mapped_ok=%d ambiguous=%d no_match=%d "
        "errors=%d disagreements=%d written=%d",
        stats["requested"], stats["mapped_ok"], stats["ambiguous"],
        stats["no_match"], stats["errors"], stats["disagreements"], stats["written"],
    )
    return stats


# ---------------------------------------------------------------------------
# #12 -- age-based FIGI refresh (--refresh-stale)
# ---------------------------------------------------------------------------

# FIGIs can change on corporate actions, so rows older than ~18 months are
# re-queried. Only provenances that carry a FIGI worth re-checking qualify;
# ``openfigi_ambiguous`` rows are handled by --reresolve-flagged instead.
DEFAULT_STALENESS_DAYS = 540
REFRESHABLE_SOURCES = (SOURCE_OPENFIGI, "seed", "fmp_profile")

SELECT_STALE_ROWS_SQL = """
SELECT cusip, ticker, figi, source
FROM sec_13f_cusip_map
WHERE source IN ('openfigi', 'seed', 'fmp_profile')
  AND updated_at < %s
ORDER BY updated_at ASC
"""

# In-place update; NULL parameters mean "keep the stored value", so history
# (figi / ticker / name) is never deleted. Param order:
# (figi, ticker, issuer_name, title_class, source, updated_at, cusip)
_REFRESH_UPDATE_SQL = """
UPDATE sec_13f_cusip_map
SET figi        = COALESCE(%s, figi),
    ticker      = COALESCE(%s, ticker),
    issuer_name = COALESCE(%s, issuer_name),
    title_class = COALESCE(%s, title_class),
    source      = %s,
    updated_at  = %s
WHERE cusip = %s
"""


def select_stale_rows(*, staleness_days: int, limit: int | None) -> list[dict]:
    """Rows of ``sec_13f_cusip_map`` older than ``staleness_days`` (oldest first).

    Each dict has ``cusip``, ``ticker``, ``figi``, ``source``. Only
    ``REFRESHABLE_SOURCES`` qualify. A just-refreshed row has a new
    ``updated_at`` so a second run does not re-select it (idempotent).
    """
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=staleness_days)
    rows = _db().execute_query(SELECT_STALE_ROWS_SQL, (cutoff,)) or []
    rows = [r for r in rows if r.get("cusip")]
    return rows[:limit] if limit is not None else rows


def _refresh_update_for(row: dict, job: dict, now: datetime) -> tuple[tuple, str]:
    """Decide the in-place update for one stale row.

    Returns ``(params_for__REFRESH_UPDATE_SQL, outcome)`` with outcome in
    ``unchanged`` / ``changed`` / ``ambiguous``. R6: ticker and issuer name
    only move for ``source='openfigi'`` rows; seed / fmp_profile rows get at
    most a new FIGI.
    """
    from openbb_sec.utils.openfigi import select_match  # noqa: PLC0415

    cusip, source = row["cusip"], row.get("source") or SOURCE_OPENFIGI
    match = select_match(job)
    if match is None:
        # Gone or now ambiguous. openfigi rows are flagged so they stop being
        # served (R4); seed / fmp_profile provenance is kept. Stored values
        # are never deleted. The timestamp bump keeps the run idempotent.
        flagged = SOURCE_AMBIGUOUS if source == SOURCE_OPENFIGI else source
        return (None, None, None, None, flagged, now, cusip), "ambiguous"

    new_figi = match.get("figi")
    if new_figi and new_figi != row.get("figi"):
        logger.warning(
            "OpenFIGI figi changed: cusip=%s ticker=%s source=%s old_figi=%s new_figi=%s",
            cusip, row.get("ticker"), source, row.get("figi"), new_figi,
        )
        if source == SOURCE_OPENFIGI:
            params = (
                new_figi, match.get("ticker"), match.get("name"),
                match.get("securityType2"), source, now, cusip,
            )
        else:
            params = (new_figi, None, None, None, source, now, cusip)
        return params, "changed"
    return (None, None, None, None, source, now, cusip), "unchanged"


def refresh_stale_figis(
    rows: list[dict],
    *,
    api_key: str | None,
    dry_run: bool,
    extra_sleep: float = 0.0,
    max_batches: int | None = None,
) -> dict:
    """Re-query stale rows via ``map_cusips(refresh=True)`` and update in place.

    Per batch: unchanged FIGI -> bump ``updated_at``; changed FIGI -> WARN-log
    old/new and update (ticker only for ``source='openfigi'``); not found /
    ambiguous -> ``openfigi_ambiguous`` for openfigi rows. API errors are
    skipped (the row stays stale and is retried next run). ``dry_run`` makes
    no OpenFIGI calls and no writes. Returns a stats dict.
    """
    from openbb_sec.utils.openfigi import RateLimitPolicy, map_cusips  # noqa: PLC0415

    policy = RateLimitPolicy.keyed() if api_key else RateLimitPolicy.keyless()
    stats = {
        "requested": len(rows), "unchanged": 0, "changed": 0,
        "ambiguous": 0, "errors": 0, "written": 0,
    }
    if dry_run:
        for r in rows:
            logger.info(
                "stale: cusip=%s ticker=%s figi=%s source=%s",
                r["cusip"], r.get("ticker"), r.get("figi"), r.get("source"),
            )
        return stats

    total_chunks = math.ceil(len(rows) / max(1, policy.batch_size))
    if max_batches is not None:
        total_chunks = min(total_chunks, max_batches)
    for idx in range(total_chunks):
        chunk = rows[idx * policy.batch_size : (idx + 1) * policy.batch_size]
        by_cusip = {r["cusip"]: r for r in chunk}
        try:
            results = map_cusips(list(by_cusip), api_key=api_key, policy=policy, refresh=True)
        except Exception as exc:  # noqa: BLE001 -- drop the in-flight batch
            logger.error("refresh batch %d dropped (map failure): %s", idx + 1, exc)
            stats["errors"] += len(chunk)
            continue
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        updates: list[tuple] = []
        for cusip, row in by_cusip.items():
            job = results.get(cusip)
            if job is None or "error" in job:
                stats["errors"] += 1
                continue
            params, outcome = _refresh_update_for(row, job, now)
            stats[outcome] += 1
            updates.append(params)
        if updates:
            try:
                stats["written"] += transactional_upsert_cusip_map(
                    updates, sql=_REFRESH_UPDATE_SQL
                )
            except Exception as exc:  # noqa: BLE001 -- batch rolled back
                logger.error("refresh batch %d rolled back (%d rows): %s", idx + 1, len(updates), exc)
                stats["errors"] += len(updates)
        if extra_sleep > 0 and idx + 1 < total_chunks:
            time.sleep(extra_sleep)

    logger.info(
        "refresh complete: requested=%d unchanged=%d changed=%d ambiguous=%d errors=%d written=%d",
        stats["requested"], stats["unchanged"], stats["changed"],
        stats["ambiguous"], stats["errors"], stats["written"],
    )
    return stats


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns the process exit code."""
    parser = argparse.ArgumentParser(description="Enrich sec_13f_cusip_map via OpenFIGI (#93).")
    parser.add_argument(
        "--database", default=None,
        help="Target MySQL database (default: from DatabaseConfig)",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Cap distinct CUSIPs to enrich this run",
    )
    parser.add_argument(
        "--sleep", type=float, default=0.0,
        help="Extra sleep between batches (sec), atop RateLimitPolicy",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Plan only -- no DB writes (still does cache reads + API calls)",
    )
    parser.add_argument(
        "--api-key", default=None,
        help="Override OpenFIGI key (else env OPEN_FIGI_API_KEY -> user_settings -> keyless)",
    )
    parser.add_argument(
        "--max-batches", type=int, default=None,
        help="Stop after N batches (CI safety; R2 reviewer note 4)",
    )
    parser.add_argument(
        "--since", default=None,
        help="YYYY-MM-DD: only consider CUSIPs whose holdings updated_at >= since",
    )
    parser.add_argument(
        "--reresolve-flagged", action="store_true",
        help="Re-attempt CUSIPs previously flagged as openfigi_ambiguous",
    )
    parser.add_argument(
        "--audit-disagreements", action="store_true",
        help="Map but do not write; WARN-log OpenFIGI <-> existing ticker diffs",
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="Bypass openfigi_map_cache reads and overwrite the row (R9 CLI bypass)",
    )
    parser.add_argument(
        "--refresh-stale", action="store_true",
        help="#12: re-query rows older than --staleness-days and update FIGIs in place",
    )
    parser.add_argument(
        "--staleness-days", type=int, default=DEFAULT_STALENESS_DAYS,
        help=f"Age threshold for --refresh-stale (default {DEFAULT_STALENESS_DAYS} ~ 18 months)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    _setup_logging(args.verbose)

    # --database: override DB_NAME so DatabaseConfig (and therefore _db() +
    # transactional_upsert_cusip_map + select_target_cusips) target the chosen
    # database. Must be set BEFORE the first _db() call below. Mirrors how
    # populate_cusip_map.py threads args.database through get_connection.
    if args.database:
        import os  # noqa: PLC0415 -- localized to keep top-of-module import list lean
        os.environ["DB_NAME"] = args.database

    from openbb_sec.utils.openfigi import (  # noqa: PLC0415
        init_openfigi_cache,
        resolve_credentials,
    )

    api_key, source = resolve_credentials(args.api_key)
    policy_label = "keyed" if api_key else "keyless"
    batch_size = 100 if api_key else 10
    init_openfigi_cache()

    if args.refresh_stale:
        stale = select_stale_rows(staleness_days=args.staleness_days, limit=args.limit)
        print(f"  Stale rows (> {args.staleness_days}d): {len(stale)}")  # noqa: T201
        rstats = refresh_stale_figis(
            stale,
            api_key=api_key,
            dry_run=args.dry_run,
            extra_sleep=args.sleep,
            max_batches=args.max_batches,
        )
        for name, value in rstats.items():
            print(f"  {name:<10}: {value}")  # noqa: T201
        return 0

    cusips = select_target_cusips(
        since=args.since,
        reresolve_flagged=args.reresolve_flagged,
        limit=args.limit,
    )
    total = len(cusips)
    batches_est = math.ceil(total / batch_size) if total else 0
    if args.max_batches is not None:
        batches_est = min(batches_est, args.max_batches)

    print("=" * 70)  # noqa: T201
    print("  ENRICH sec_13f_cusip_map via OpenFIGI (#93)")  # noqa: T201
    print("=" * 70)  # noqa: T201
    print(f"  Distinct un-mapped: {total}")  # noqa: T201
    print(f"  To enrich this run: {total}")  # noqa: T201
    print(  # noqa: T201
        f"  Estimated batches : {batches_est}  "
        f"(size {batch_size}, mode {policy_label}, source {source})"
    )
    if args.database:
        print(f"  Database (override): {args.database}")  # noqa: T201
    if args.sleep > 0:
        print(f"  Extra sleep/batch : {args.sleep}s")  # noqa: T201
    if args.dry_run:
        print("\n  DRY RUN -- no DB writes (cache reads + OpenFIGI calls still happen).")  # noqa: T201

    started = time.monotonic()
    stats = enrich(
        cusips,
        api_key=api_key,
        refresh=args.refresh,
        dry_run=args.dry_run,
        audit_disagreements=args.audit_disagreements,
        max_batches=args.max_batches,
        extra_sleep=args.sleep,
    )
    elapsed = time.monotonic() - started

    print(f"\n{'=' * 70}")  # noqa: T201
    print("  RESULTS")  # noqa: T201
    print(f"{'=' * 70}")  # noqa: T201
    print(f"  Requested     : {stats['requested']}")  # noqa: T201
    print(  # noqa: T201
        f"  Mapped OK     : {stats['mapped_ok']}"
    )
    print(  # noqa: T201
        f"  Ambiguous     : {stats['ambiguous']}  (persisted as source='openfigi_ambiguous')"
    )
    print(f"  No match      : {stats['no_match']}")  # noqa: T201
    print(f"  Errors        : {stats['errors']}")  # noqa: T201
    if args.audit_disagreements:
        print(  # noqa: T201
            f"  Disagreements : {stats['disagreements']}  (WARN-logged; not written)"
        )
    print(f"  Rows written  : {stats['written']}")  # noqa: T201
    print(f"  Elapsed       : {elapsed:.1f}s")  # noqa: T201
    print("=" * 70)  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
