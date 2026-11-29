r"""Tools/enrich_nport_isin_tickers.py -- ISIN -> ticker for sec_nport_holdings (#66).

Sibling of ``enrich_cusip_figi.py``. N-PORT holdings that carry an ISIN but no
ticker and no CUSIP are batched through OpenFIGI ``ID_ISIN`` mapping
(``openbb_sec.utils.openfigi.map_isins``); the R3 ladder picks one match and the
ticker is written back to ``sec_nport_holdings``.

Rules
=====
* R6 -- a non-null ``ticker`` is never overwritten; rows with a CUSIP belong to
  ``enrich_cusip_figi`` and are never touched. Both are enforced in the UPDATE's
  WHERE clause, not just in the SELECT.
* Nothing is deleted. No-match / ambiguous / error ISINs leave ``ticker`` NULL
  (the OpenFIGI response cache keeps reruns cheap).
* Writes are per-batch transactions (all-or-nothing); a failed batch is dropped
  and the loop continues.

Provenance: ``sec_nport_holdings`` has no source column, so the tag
``SOURCE_TAG`` (== ``nport_index.SOURCE_OPENFIGI_NPORT_ISIN``) is reported in
the run log rather than stored.

Usage
=====

    python -m portfolio_utils.enrich_nport_isin_tickers --dry-run
    python -m portfolio_utils.enrich_nport_isin_tickers --limit 100
"""

from __future__ import annotations

import argparse
import logging
import math
import sys
import time

try:  # flat script (module dir on sys.path), the pattern the other tools use
    import db_target as _db_target
    import enrich_cusip_figi as _base
except ImportError:  # run as ``python -m portfolio_utils.enrich_nport_isin_tickers``
    from portfolio_utils import (
        db_target as _db_target,
        enrich_cusip_figi as _base,
    )

logger = logging.getLogger("enrich_nport_isin_tickers")

SOURCE_TAG = "openfigi_nport_isin"
MAX_TICKER_LEN = 16  # sec_nport_holdings.ticker is VARCHAR(16)

# Distinct un-tickered, un-CUSIPed ISINs, biggest positions first.
SELECT_TARGET_ISINS_SQL = """
SELECT isin, SUM(COALESCE(value_usd, 0)) AS held_usd
FROM sec_nport_holdings
WHERE isin IS NOT NULL
  AND ticker IS NULL
  AND cusip IS NULL
GROUP BY isin
ORDER BY held_usd DESC, isin ASC
"""

# R6 is enforced here: only NULL tickers on CUSIP-less rows are ever written.
UPDATE_TICKER_SQL = """
UPDATE sec_nport_holdings
SET ticker = %s
WHERE isin = %s
  AND ticker IS NULL
  AND cusip IS NULL
"""

# Alias: the base helper is generic (explicit transaction, rollback on error).
transactional_execute = _base.transactional_upsert_cusip_map


def select_target_isins(*, limit: int | None) -> list[str]:
    """Return distinct ISINs still needing a ticker (up to ``limit``)."""
    rows = _base._db().execute_query(SELECT_TARGET_ISINS_SQL)  # noqa: SLF001
    isins = [r["isin"] for r in (rows or []) if r.get("isin")]
    return isins[:limit] if limit is not None else isins


def enrich(
    isins: list[str],
    *,
    api_key: str | None,
    refresh: bool = False,
    dry_run: bool = False,
    max_batches: int | None = None,
    extra_sleep: float = 0.0,
) -> dict:
    """Map ISINs via OpenFIGI and write tickers. Returns a stats dict."""
    from openbb_sec.utils import openfigi  # noqa: PLC0415

    policy = (
        openfigi.RateLimitPolicy.keyed()
        if api_key
        else openfigi.RateLimitPolicy.keyless()
    )
    stats = {
        "requested": len(isins),
        "mapped_ok": 0,
        "ambiguous": 0,
        "no_match": 0,
        "errors": 0,
        "written": 0,
    }
    total_chunks = math.ceil(len(isins) / max(1, policy.batch_size))
    if max_batches is not None:
        total_chunks = min(total_chunks, max_batches)

    for idx in range(total_chunks):
        chunk = isins[idx * policy.batch_size : (idx + 1) * policy.batch_size]
        if not chunk:
            break
        logger.info("batch %d/%d: %d isins", idx + 1, total_chunks, len(chunk))
        try:
            results = openfigi.map_isins(
                chunk, api_key=api_key, policy=policy, refresh=refresh
            )
        except Exception as exc:  # noqa: BLE001 -- drop the batch, never partial
            logger.error("batch %d dropped (map failure): %s", idx + 1, exc)
            stats["errors"] += len(chunk)
            if extra_sleep > 0 and idx + 1 < total_chunks:
                time.sleep(extra_sleep)
            continue

        updates: list[tuple] = []
        for isin in chunk:
            job = results.get(isin)
            if job is None or "error" in job:
                stats["errors"] += 1
                continue
            match = openfigi.select_match(job)
            if match is None:
                stats["ambiguous" if (job.get("data") or []) else "no_match"] += 1
                continue
            ticker = match.get("ticker")
            if not ticker or len(ticker) > MAX_TICKER_LEN:
                stats["no_match"] += 1
                continue
            stats["mapped_ok"] += 1
            if not dry_run:
                updates.append((ticker, isin))

        if updates:
            try:
                stats["written"] += transactional_execute(
                    updates, sql=UPDATE_TICKER_SQL
                )
            except Exception as exc:  # noqa: BLE001 -- rolled back; keep going
                logger.error(
                    "batch %d update rolled back (%d isins lost): %s",
                    idx + 1,
                    len(updates),
                    exc,
                )
                stats["errors"] += len(updates)

        if extra_sleep > 0 and idx + 1 < total_chunks:
            time.sleep(extra_sleep)

    logger.info(
        "enrich complete (source=%s): %s",
        SOURCE_TAG,
        ", ".join(f"{k}={v}" for k, v in stats.items()),
    )
    return stats


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns the process exit code."""
    parser = argparse.ArgumentParser(
        description="Enrich sec_nport_holdings tickers from ISIN via OpenFIGI (#66)."
    )
    parser.add_argument("--database", default=None, help="Target MySQL database")
    parser.add_argument(
        "--limit", type=int, default=None, help="Cap distinct ISINs this run"
    )
    parser.add_argument(
        "--sleep", type=float, default=0.0, help="Extra sleep between batches (s)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="No DB writes (still does cache reads + API calls)",
    )
    parser.add_argument("--api-key", default=None, help="Override OpenFIGI key")
    parser.add_argument(
        "--max-batches", type=int, default=None, help="Stop after N batches"
    )
    parser.add_argument(
        "--refresh", action="store_true", help="Bypass openfigi_map_cache reads"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    _base._setup_logging(args.verbose)  # noqa: SLF001
    try:
        # --database is authoritative; logs the resolved name before any write.
        _db_target.pin_database(args.database, _base._db())  # noqa: SLF001
    except _db_target.DatabaseTargetMismatch as exc:
        logger.error("%s", exc)
        return 2

    from openbb_sec.utils.openfigi import (  # noqa: PLC0415
        init_openfigi_cache,
        resolve_credentials,
    )

    api_key, source = resolve_credentials(args.api_key)
    init_openfigi_cache()

    try:
        isins = select_target_isins(limit=args.limit)
    except Exception as exc:  # noqa: BLE001 -- e.g. sec_nport_holdings not created yet
        logger.error(
            "could not select ISINs (is sec_nport_holdings populated?): %s", exc
        )
        return 1
    mode = "keyed" if api_key else "keyless"
    summary = f"  ISINs to enrich: {len(isins)} (mode {mode}, source {source})"
    print(summary)  # noqa: T201
    if args.dry_run:
        print("  DRY RUN -- no DB writes.")  # noqa: T201
    stats = enrich(
        isins,
        api_key=api_key,
        refresh=args.refresh,
        dry_run=args.dry_run,
        max_batches=args.max_batches,
        extra_sleep=args.sleep,
    )
    for name, value in stats.items():
        print(f"  {name:<10}: {value}")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
