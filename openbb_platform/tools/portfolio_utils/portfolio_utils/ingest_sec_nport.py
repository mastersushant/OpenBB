r"""Tools/ingest_sec_nport.py -- SEC Form N-PORT-P ingest into the local N-PORT index (#69).

Fills ``sec_nport_filings`` / ``sec_nport_holdings`` (DDL and upsert SQL live in
``openbb_sec.utils.nport_index``; this tool carries no ``CREATE TABLE`` of its own)
so the ``fmp_cached`` ETF-holdings N-PORT fallback has data to read.

Modes
=====
``incremental``
    For each CIK: submissions API (``data.sec.gov``) discovers NPORT-P / NPORT-P/A
    accessions, accessions already in ``sec_nport_filings`` are skipped, every new
    one is fetched from the accession archive, parsed
    (``openbb_sec.utils.nport_parser``) and upserted (filing + holdings in one
    transaction).
``bulk``
    Discover the quarterly data-set ZIP (``bulk_url_discovery``; raises loudly on
    an empty page), download it to a temp file (G6: ``zipfile`` needs a seekable
    source), read the TSV members, group holdings by accession, flush in
    ~``BULK_BATCH_ROWS``-row batches on accession boundaries and persist a resume
    cursor (``record_resume_cursor``) after every committed batch. A re-run after
    a crash skips accessions up to and including the cursor; a completed run
    clears the cursor. Column names are unverified against a real SEC data set;
    a missing required column raises ``RuntimeError``. Assumes the holdings TSV is grouped by accession (the SEC
    layout); upserts are idempotent either way.

Error isolation and retry (#1432)
=================================
A single bad filing never aborts the run. Per-filing / per-CIK failures
(``discover_new_filings``, archive fetch, parser, DB write; in bulk mode a row
conversion or a batch write) are logged, the filing is skipped, and the run goes
on. At the end a summary lists every failed accession and the process exits 1.

* incremental: a failed filing is never written to ``sec_nport_filings``, so the
  next run's ``known_accessions`` check does not skip it -- it is rediscovered and
  retried automatically. A failed CIK (submissions error) is retried the same way.
* bulk: the resume cursor ALWAYS advances past a failed accession, so a
  bounded run (``--limit`` / ``--max-runtime``) makes forward progress even past
  a permanently bad filing. The failure is recorded first (a ``bulk-failed`` row
  in ``sec_nport_ingest_runs``, accession in ``last_accession_seen``; no new
  DDL). Each later run retries recorded accessions that sit behind the cursor
  (retries do not use up ``--limit``), clears the record on success, and gives
  up after ``MAX_FAILED_ATTEMPTS`` (3) failed attempts. A run with failures exits
  1 and does not record completion (so the cursor stays); structural ZIP errors
  (missing member or column) are not per-filing and still abort the run.
  Giving up is never silent: on the run where an accession is first abandoned it
  is recorded as a ``mode='bulk-abandoned'`` row, named in the final summary, and
  that run exits 1. Later runs list abandoned accessions in a WARNING summary but
  exit 0 (they are skipped, and the quarter may complete); ``get_cursor`` and
  every other reader ignore the ``bulk-failed`` / ``bulk-abandoned`` modes.
* ``--max-runtime`` bounds the bulk ZIP download too: the remaining time is passed
  as the request timeout and checked between chunks. A download that exceeds it
  is abandoned (temp file removed, nothing written) and the run stops like any
  other max-runtime stop (exit 0, nothing ingested; re-run to retry). A timeout
  counts as that stop ONLY when ``--max-runtime`` is set and the clock is at the
  deadline (within ``DEADLINE_SLACK``); a timeout without a deadline, or a connect
  timeout well before it, is a genuine error (exit 1).

Rules
=====
* Every SEC request goes through ``sec_http.get`` (User-Agent from
  ``user_settings.json`` / ``SEC_USER_AGENT``; missing config is a hard error).
* Nothing is ever deleted; every write is an upsert, one transaction per batch.
* ``--dry-run`` performs no download of filings/ZIP and no DB write.

Usage
=====

    python -m portfolio_utils.ingest_sec_nport --mode incremental --cik 0000884394
    python -m portfolio_utils.ingest_sec_nport --mode bulk --quarter 2026Q1 --etf-only
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import logging
import os
import sys
import tempfile
import time
import zipfile
from datetime import date, datetime, timezone

import requests
from urllib3.exceptions import ReadTimeoutError as Urllib3ReadTimeout

try:
    import db_target
except ImportError:  # pragma: no cover - package import
    from portfolio_utils import db_target

from openbb_sec.utils import nport_index, nport_parser, sec_http
from openbb_sec.utils.bulk_url_discovery import (
    BulkDiscoveryEmpty,
    discover_quarter_zips,
)

logger = logging.getLogger("ingest_sec_nport")

BULK_BATCH_ROWS = 2000
MAX_FAILED_ATTEMPTS = 3  # bulk: attempts per accession before it is given up on
FAILED_MODE = "bulk-failed"  # sec_nport_ingest_runs.mode; no new DDL
ABANDONED_MODE = "bulk-abandoned"  # one row per accession given up on; no new DDL
DEADLINE_SLACK = 1.0  # seconds: a timeout this close to the deadline is the deadline
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{nodash}/{accn}.txt"
NPORT_FORMS = ("NPORT-P", "NPORT-P/A")
_EMPTY_TOKENS = {"", "N/A", "NA", "NONE", "NULL"}

csv.field_size_limit(1 << 24)


# ----------------------------------------------------------------------- helpers
def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def archive_url(cik: str, accession: str) -> str:
    """Accession-archive URL for a filing (``cik`` without zero padding)."""
    return ARCHIVE_URL.format(
        cik=int(cik), nodash=accession.replace("-", ""), accn=accession
    )


def parse_bulk_date(text: str | None) -> date | None:
    """Parse ``31-DEC-2025`` or ISO dates; ``None`` for blank/unparseable."""
    text = (text or "").strip()
    for fmt in ("%d-%b-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _clean(text: str | None, *, zeros: bool = False) -> str | None:
    value = (text or "").strip()
    if value.upper() in _EMPTY_TOKENS or (zeros and set(value) == {"0"}):
        return None
    return value


def _num(text: str | None) -> float | None:
    try:
        return float((text or "").strip().replace(",", ""))
    except ValueError:
        return None


def bulk_row_to_holding(row: dict, isin: str | None = None) -> dict:
    """Map one ``FUND_REPORTED_HOLDING`` TSV row to an ``NportHolding`` dict."""
    issuer = (row.get("ISSUER_NAME") or "").strip() or None
    asset = _clean(row.get("ASSET_CAT"))
    cusip = _clean(row.get("ISSUER_CUSIP"), zeros=True)
    lei = _clean(row.get("ISSUER_LEI"))
    isin = _clean(isin)
    return {
        "accession_number": row["ACCESSION_NUMBER"],
        "holding_key": nport_parser.derive_holding_key(
            issuer_name=issuer, asset_category=asset, cusip=cusip, isin=isin, lei=lei
        ),
        "issuer_name": issuer,
        "ticker": None,
        "cusip": cusip,
        "isin": isin,
        "lei": lei,
        "asset_category": asset,
        "units": _num(row.get("BALANCE")),
        "value_usd": _num(row.get("CURRENCY_VALUE")),
        "pct_nav": _num(row.get("PERCENTAGE")),
        "payoff_direction": _clean(row.get("PAYOFF_PROFILE")),
        "derivative_flag": False,
    }


def holding_tuple(h: dict) -> tuple:
    """``NportHolding`` -> the 13-tuple ``nport_index.upsert_holdings`` expects."""
    return (
        h["accession_number"],
        h["holding_key"],
        h.get("issuer_name") or "",
        h.get("ticker"),
        h.get("cusip"),
        h.get("isin"),
        h.get("lei"),
        h.get("asset_category"),
        h.get("units"),
        h.get("value_usd"),
        h.get("pct_nav"),
        h.get("payoff_direction"),
        1 if h.get("derivative_flag") else 0,
    )


def filing_tuple(
    *,
    accession: str,
    cik: str,
    series_id: str,
    class_id: str | None,
    report_date: date,
    filing_date,
    is_amendment: bool,
    source: str,
    raw_url: str | None = None,
    sha256: str | None = None,
    blob: str | None = None,
) -> tuple:
    """Build the 12-tuple ``nport_index.upsert_filing`` expects."""
    return (
        accession,
        str(cik).zfill(10),
        series_id,
        class_id,
        report_date,
        filing_date,
        1 if is_amendment else 0,
        source,
        _now(),
        raw_url,
        sha256,
        blob,
    )


# ------------------------------------------------------------------------- store
class MysqlStore:
    """MySQL-backed store (fmp_cached pool). Tests substitute a fake."""

    @staticmethod
    def _db():
        return nport_index._db()  # noqa: SLF001

    def etf_series(self) -> set[tuple[str, str]]:
        """Return ``(cik, series_id)`` pairs flagged ETF (not UIT)."""
        rows = self._db().execute_query(
            "SELECT cik, series_id FROM sec_nport_fund_map "
            "WHERE is_etf = 1 AND is_uit = 0"
        )
        return {(r["cik"], r["series_id"]) for r in rows or []}

    def known_accessions(self, cik: str) -> set[str]:
        """Return accessions already indexed for ``cik``."""
        rows = self._db().execute_query(
            "SELECT accession_number FROM sec_nport_filings WHERE cik = %s", (cik,)
        )
        return {r["accession_number"] for r in rows or []}

    def write(self, filing_rows: list[tuple], holding_rows: list[tuple]):
        """Upsert filings + holdings in ONE transaction (all-or-nothing)."""
        pool = self._db().get_connection_pool()
        with pool.get_connection() as conn:
            conn.autocommit(False)
            try:
                with conn.cursor() as cur:
                    if filing_rows:
                        cur.executemany(nport_index.UPSERT_FILING_SQL, filing_rows)
                    if holding_rows:
                        cur.executemany(nport_index.UPSERT_HOLDINGS_SQL, holding_rows)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.autocommit(True)
        return len(filing_rows), len(holding_rows)

    def get_cursor(self, quarter: str) -> str | None:
        """Last committed accession of an unfinished bulk run, else ``None``."""
        rows = self._db().execute_query(
            "SELECT mode, last_accession_seen FROM sec_nport_ingest_runs "
            "WHERE quarter = %s AND mode IN ('bulk', 'bulk-cursor') "
            "ORDER BY id DESC LIMIT 1",
            (quarter,),
        )
        if not rows or rows[0]["mode"] != "bulk-cursor":
            return None  # nothing yet, or the last run completed
        return rows[0]["last_accession_seen"]

    def save_cursor(self, quarter: str, member: str, accession: str) -> None:
        """Persist the bulk resume cursor."""
        nport_index.record_resume_cursor(quarter, member, accession)

    def failed_attempts(self, quarter: str) -> dict[str, int]:
        """Failed-attempt count per accession for ``quarter`` (bulk retry state).

        Stored as ``mode='bulk-failed'`` rows in ``sec_nport_ingest_runs``
        (accession in ``last_accession_seen``), so no new DDL is needed.
        """
        rows = self._db().execute_query(
            "SELECT last_accession_seen AS accn, COUNT(*) AS n "
            "FROM sec_nport_ingest_runs WHERE quarter = %s AND mode = %s "
            "GROUP BY last_accession_seen",
            (quarter, FAILED_MODE),
        )
        return {r["accn"]: int(r["n"]) for r in rows or []}

    def record_failures(self, quarter: str, accessions: list[str]) -> None:
        """Append one failed-attempt row per accession; raises on DB error."""
        now = _now().replace(tzinfo=None)
        for accn in accessions:
            self._db().execute_query(
                "INSERT INTO sec_nport_ingest_runs "
                "(quarter, mode, ingested_at, last_accession_seen) "
                "VALUES (%s, %s, %s, %s)",
                (quarter, FAILED_MODE, now, accn),
            )

    def abandoned(self, quarter: str) -> set[str]:
        """Return accessions already given up on (``mode='bulk-abandoned'`` rows)."""
        rows = self._db().execute_query(
            "SELECT DISTINCT last_accession_seen AS accn "
            "FROM sec_nport_ingest_runs WHERE quarter = %s AND mode = %s",
            (quarter, ABANDONED_MODE),
        )
        return {r["accn"] for r in rows or []}

    def record_abandoned(self, quarter: str, accessions: list[str]) -> None:
        """Record accessions given up on; raises on DB error."""
        now = _now().replace(tzinfo=None)
        for accn in accessions:
            self._db().execute_query(
                "INSERT INTO sec_nport_ingest_runs "
                "(quarter, mode, ingested_at, last_accession_seen) "
                "VALUES (%s, %s, %s, %s)",
                (quarter, ABANDONED_MODE, now, accn),
            )

    def clear_failures(self, quarter: str, accessions: list[str]) -> None:
        """Forget failed attempts of accessions that have now been ingested."""
        for accn in accessions:
            self._db().execute_query(
                "DELETE FROM sec_nport_ingest_runs "
                "WHERE quarter = %s AND mode = %s AND last_accession_seen = %s",
                (quarter, FAILED_MODE, accn),
            )

    def finish_run(self, quarter, mode, sha, fund_count, holding_count) -> None:
        """Record a completed run (clears the bulk cursor)."""
        nport_index.record_ingest_run(quarter, mode, sha, fund_count, holding_count)


def make_store(args: argparse.Namespace):
    """Create the store (and the tables, unless dry-running)."""
    # --database is authoritative (the env var alone loses to user_settings).
    db_target.pin_database(args.database, nport_index._db())  # noqa: SLF001
    if not args.dry_run:
        nport_index.init_nport_index()
    return MysqlStore()


# ------------------------------------------------------------------- incremental
def discover_new_filings(cik: str, known: set[str]) -> list[dict]:
    """Submissions API -> NPORT-P(/A) filings not yet in the index."""
    resp = sec_http.get(SUBMISSIONS_URL.format(cik=cik))
    resp.raise_for_status()
    recent = (resp.json().get("filings") or {}).get("recent") or {}
    out = []
    for i, accn in enumerate(recent.get("accessionNumber") or []):
        form = (recent.get("form") or [""] * (i + 1))[i]
        if form not in NPORT_FORMS or accn in known:
            continue
        out.append(
            {
                "accession": accn,
                "form": form,
                "filing_date": (recent.get("filingDate") or [None] * (i + 1))[i],
                "report_date": (recent.get("reportDate") or [None] * (i + 1))[i],
            }
        )
    return out


def run_incremental(args, store, deadline: float | None) -> dict:
    """Incremental mode. Returns a stats dict."""
    stats = {
        "discovered": 0,
        "ingested": 0,
        "holdings": 0,
        "skipped": 0,
        "errors": 0,
        "failures": [],  # accessions / "cik:<cik>"; retried automatically next run
    }
    etf = store.etf_series() if args.etf_only else set()
    ciks = [str(c).strip().zfill(10) for c in args.cik or [] if str(c).strip()]
    if not ciks:
        ciks = sorted({c for c, _ in etf})
    budget = args.limit
    for cik in ciks:
        if deadline is not None and time.monotonic() > deadline:
            logger.warning("max-runtime reached; stopping")
            return stats
        try:
            new = discover_new_filings(cik, store.known_accessions(cik))
        except sec_http.SecHttpConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 -- one bad CIK never stops the run
            logger.error("discovery failed for CIK %s: %s", cik, exc)
            stats["errors"] += 1
            stats["failures"].append(f"cik:{cik}")
            continue
        stats["discovered"] += len(new)
        if args.dry_run:
            continue
        for item in new:
            if budget is not None and budget <= 0:
                return stats
            if deadline is not None and time.monotonic() > deadline:
                logger.warning("max-runtime reached; stopping")
                return stats
            budget = None if budget is None else budget - 1
            _ingest_one(cik, item, args, store, etf, stats)
            if args.sleep > 0:
                time.sleep(args.sleep)
    return stats


def _ingest_one(cik, item, args, store, etf, stats) -> None:
    accn = item["accession"]
    url = archive_url(cik, accn)
    try:
        resp = sec_http.get(url)
        resp.raise_for_status()
        raw = resp.content
    except sec_http.SecHttpConfigError:
        raise
    except Exception as exc:  # noqa: BLE001 -- one bad filing never stops the run
        logger.error("fetch failed for %s: %s", accn, exc)
        stats["errors"] += 1
        stats["failures"].append(accn)
        return
    try:
        filing, holdings = nport_parser.parse_submission_envelope(
            raw, accession_number=accn, source=nport_index.SOURCE_NPORT_ARCHIVE
        )
    except Exception as exc:  # noqa: BLE001 -- one bad filing never stops the run
        logger.error("parse failed for %s: %s", accn, exc)
        stats["errors"] += 1
        stats["failures"].append(accn)
        return
    series = filing.get("series_id")
    report = filing.get("report_date") or parse_bulk_date(item.get("report_date"))
    if not holdings or not series or report is None:
        logger.warning(
            "%s: unparseable or empty (holdings=%d); skipped", accn, len(holdings)
        )
        stats["skipped"] += 1
        return
    if args.etf_only and (cik, series) not in etf:
        stats["skipped"] += 1
        return
    f_row = filing_tuple(
        accession=accn,
        cik=filing.get("cik") or cik,
        series_id=series,
        class_id=filing.get("class_id"),
        report_date=report,
        filing_date=item.get("filing_date") or filing.get("filing_date"),
        is_amendment=bool(filing.get("is_amendment")) or item["form"].endswith("/A"),
        source=nport_index.SOURCE_NPORT_ARCHIVE,
        raw_url=url,
        sha256=hashlib.sha256(raw).hexdigest(),
        blob=raw.decode("utf-8", "replace") if args.with_raw else None,
    )
    try:
        store.write([f_row], [holding_tuple(h) for h in holdings])
    except Exception as exc:  # noqa: BLE001 -- rolled back; keep going
        logger.error("write rolled back for %s: %s", accn, exc)
        stats["errors"] += 1
        stats["failures"].append(accn)
        return
    stats["ingested"] += 1
    stats["holdings"] += len(holdings)


# -------------------------------------------------------------------------- bulk
def _member(zf: zipfile.ZipFile, name: str) -> str | None:
    for n in zf.namelist():
        if os.path.basename(n).upper() == name:
            return n
    return None


def _required_member(zf: zipfile.ZipFile, name: str) -> str:
    member = _member(zf, name)
    if member is None:
        raise RuntimeError(f"{name} missing from the N-PORT ZIP")
    return member


# Column names below are NOT verified against a real SEC data set (no authoritative
# local source); any header mismatch aborts the run instead of silently dropping data.
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "SUBMISSION.TSV": (
        "ACCESSION_NUMBER",
        "SUB_TYPE",
        "REPORT_DATE",
        "FILING_DATE",
    ),
    "REGISTRANT.TSV": ("ACCESSION_NUMBER", "CIK"),
    "FUND_REPORTED_INFO.TSV": ("ACCESSION_NUMBER", "SERIES_ID"),
    "FUND_REPORTED_HOLDING.TSV": (
        "ACCESSION_NUMBER",
        "HOLDING_ID",
        "ISSUER_NAME",
        "ASSET_CAT",
        "ISSUER_LEI",
        "ISSUER_CUSIP",
        "BALANCE",
        "CURRENCY_VALUE",
        "PERCENTAGE",
    ),
    "IDENTIFIERS.TSV": ("HOLDING_ID", "IDENTIFIER_ISIN"),
}


def _rows(zf: zipfile.ZipFile, member: str):
    required = REQUIRED_COLUMNS.get(os.path.basename(member).upper(), ())
    with zf.open(member) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")
        reader = csv.DictReader(text, delimiter="\t")
        missing = [c for c in required if c not in (reader.fieldnames or [])]
        if missing:
            raise RuntimeError(
                f"{member}: unexpected N-PORT bulk header; missing column(s) "
                f"{', '.join(missing)} (found: {reader.fieldnames})"
            )
        yield from reader


def _bulk_filings(zf, etf_only_set: set | None) -> dict[str, dict]:
    """Join SUBMISSION + REGISTRANT + FUND_REPORTED_INFO -> filing meta per accession."""
    sub = {}
    m = _member(zf, "SUBMISSION.TSV")
    if m is None:
        raise RuntimeError("SUBMISSION.tsv missing from the N-PORT ZIP")
    for r in _rows(zf, m):
        if (r.get("SUB_TYPE") or "").strip() in NPORT_FORMS:
            sub[r["ACCESSION_NUMBER"]] = r
    cik = {
        r["ACCESSION_NUMBER"]: r.get("CIK")
        for r in _rows(zf, _required_member(zf, "REGISTRANT.TSV"))
    }
    series = {
        r["ACCESSION_NUMBER"]: r.get("SERIES_ID")
        for r in _rows(zf, _required_member(zf, "FUND_REPORTED_INFO.TSV"))
    }
    out = {}
    for accn, r in sub.items():
        c, s = (cik.get(accn) or "").strip(), (series.get(accn) or "").strip()
        rep = parse_bulk_date(r.get("REPORT_DATE") or r.get("REPORT_ENDING_PERIOD"))
        if not (c and s and rep):
            continue
        c = c.zfill(10)
        if etf_only_set is not None and (c, s) not in etf_only_set:
            continue
        out[accn] = {
            "cik": c,
            "series": s,
            "report_date": rep,
            "filing_date": parse_bulk_date(r.get("FILING_DATE")),
            "is_amendment": r["SUB_TYPE"].strip().endswith("/A"),
        }
    return out


class DownloadDeadlineExceeded(RuntimeError):
    """The ``--max-runtime`` deadline passed while downloading the bulk ZIP."""


def _remaining(deadline: float | None) -> float | None:
    """Seconds left until ``deadline``, or ``None`` when unbounded."""
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise DownloadDeadlineExceeded("max-runtime reached before download")
    return left


def _deadline_reached(deadline: float | None) -> bool:
    """Return True when the ``--max-runtime`` deadline has (all but) passed.

    A timeout only counts as a deadline stop when the deadline-derived request
    timeout can have caused it. Without a deadline, or with plenty of time left
    (e.g. an OS connect timeout), it is a genuine error.
    """
    return deadline is not None and time.monotonic() >= deadline - DEADLINE_SLACK


def _wraps_read_timeout(exc: BaseException) -> bool:
    """Return True when ``exc`` is or wraps (args/cause/context) a read timeout.

    ``requests`` re-raises a urllib3 ``ReadTimeoutError`` hit inside
    ``iter_content`` as ``requests.ConnectionError``, not ``requests.Timeout``.
    """
    seen: set[int] = set()
    stack: list = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, (Urllib3ReadTimeout, TimeoutError, requests.Timeout)):
            return True
        stack.extend(
            a for a in getattr(cur, "args", ()) if isinstance(a, BaseException)
        )
        stack.extend(c for c in (cur.__cause__, cur.__context__) if c is not None)
    return False


def _download(url: str, path: str, deadline: float | None = None) -> str:
    """Download ``url`` to ``path``; abort with ``DownloadDeadlineExceeded``.

    The remaining time is the request timeout (connect/read) and the deadline is
    re-checked between chunks, so a slow trickle cannot outlive ``--max-runtime``.
    """
    sha = hashlib.sha256()
    left = _remaining(deadline)
    kw = {} if left is None else {"timeout": left}
    try:
        resp = sec_http.get(url, stream=True, **kw)
        resp.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                if deadline is not None and time.monotonic() > deadline:
                    raise DownloadDeadlineExceeded("max-runtime reached mid-download")
                sha.update(chunk)
                fh.write(chunk)
    except requests.Timeout as exc:
        if _deadline_reached(deadline):
            raise DownloadDeadlineExceeded(f"download timed out: {exc}") from exc
        raise
    except requests.ConnectionError as exc:
        # A mid-stream read timeout surfaces as ConnectionError. Only a
        # deadline-derived timeout makes it a deadline stop; otherwise (and for
        # any genuine connection failure) it stays an error.
        if _deadline_reached(deadline) and _wraps_read_timeout(exc):
            raise DownloadDeadlineExceeded(f"download read timed out: {exc}") from exc
        raise
    return sha.hexdigest()


def run_bulk(args, store, deadline: float | None) -> int:
    """Bulk mode. Returns the process exit code."""
    zips = discover_quarter_zips()
    url = zips.get(args.quarter)
    if url is None:
        logger.error(
            "quarter %s not published; available: %s", args.quarter, sorted(zips)
        )
        return 1
    print(f"  {args.quarter} -> {url}")  # noqa: T201
    if args.dry_run:
        print("  DRY RUN -- nothing downloaded or written.")  # noqa: T201
        return 0
    etf = store.etf_series() if args.etf_only else None
    cursor = store.get_cursor(args.quarter)
    fd, path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    try:
        try:
            sha = _download(url, path, deadline)
        except DownloadDeadlineExceeded as exc:
            logger.warning("max-runtime reached; download abandoned (%s)", exc)
            return 0
        with zipfile.ZipFile(path) as zf:
            return _bulk_load(zf, args, store, etf, cursor, sha, deadline)
    finally:
        os.unlink(path)


def _bulk_load(zf, args, store, etf, cursor, sha, deadline) -> int:
    filings = _bulk_filings(zf, etf)
    isins = {}
    ident = _member(zf, "IDENTIFIERS.TSV")
    if ident:
        isins = {
            r["HOLDING_ID"]: r.get("IDENTIFIER_ISIN")
            for r in _rows(zf, ident)
            if _clean(r.get("IDENTIFIER_ISIN"))
        }
    member = _member(zf, "FUND_REPORTED_HOLDING.TSV")
    if member is None:
        raise RuntimeError("FUND_REPORTED_HOLDING.tsv missing from the N-PORT ZIP")

    quarter = args.quarter
    pend_f: list[tuple] = []
    pend_h: list[tuple] = []
    totals = {"funds": 0, "holdings": 0}
    state = {"skipping": cursor is not None, "seen": False, "stopped": False}
    attempts = store.failed_attempts(quarter)
    # Accessions behind the cursor that failed earlier and still have attempts left.
    retry = {a for a, n in attempts.items() if n < MAX_FAILED_ATTEMPTS}
    abandoned = store.abandoned(quarter) | (set(attempts) - retry)
    if abandoned:
        logger.warning(
            "%d accession(s) abandoned after %d failed attempts and skipped "
            "(manual review): %s",
            len(abandoned),
            MAX_FAILED_ATTEMPTS,
            ", ".join(sorted(abandoned)),
        )
    gave_up: list[str] = []  # abandoned on THIS run (drives the final summary)
    behind: set[str] = set()  # retried accessions located behind the cursor
    progress: dict[str, str | None] = {"last": None}  # newest non-retry accession
    failed: list[str] = []  # failed this run (drives exit 1)
    unsaved: list[str] = []  # failed, not yet recorded in the store

    def flush() -> bool:
        """Commit the pending batch, failures and cursor. False stops the run."""
        batch = [f[0] for f in pend_f]
        try:
            if pend_f:
                store.write(pend_f, pend_h)
        except Exception as exc:  # noqa: BLE001 -- rolled back; isolate the batch
            logger.error("batch write rolled back (%s): %s", ", ".join(batch), exc)
            failed.extend(batch)
            unsaved.extend(batch)
        else:
            totals["funds"] += len(pend_f)
            totals["holdings"] += len(pend_h)
            if retry.intersection(batch):
                store.clear_failures(quarter, sorted(retry.intersection(batch)))
        pend_f.clear()
        pend_h.clear()
        try:
            # Failures are recorded BEFORE the cursor passes them, so the cursor
            # always advances and the failed accessions are retried from state.
            store.record_failures(quarter, unsaved)
            for accn in unsaved:
                attempts[accn] = attempts.get(accn, 0) + 1
                if attempts[accn] >= MAX_FAILED_ATTEMPTS and accn not in abandoned:
                    store.record_abandoned(quarter, [accn])
                    abandoned.add(accn)
                    gave_up.append(accn)
            unsaved.clear()
            if progress["last"] is not None:  # retries never move it backwards
                store.save_cursor(quarter, member, progress["last"])
        except Exception as exc:  # noqa: BLE001 -- cursor stays; re-run redoes it
            logger.error("could not record progress at %s: %s", progress["last"], exc)
            failed.append(str(progress["last"]))
        if deadline is not None and time.monotonic() > deadline:
            logger.warning(
                "max-runtime reached after %s; cursor saved", progress["last"]
            )
            state["stopped"] = True
            return False
        return True

    def finalize(accn: str, group: list[tuple[dict, str | None]]) -> bool:
        meta = filings[accn]
        if accn not in behind:
            progress["last"] = accn
        try:
            holdings = nport_parser.apply_lot_suffix(
                [bulk_row_to_holding(r, isin) for r, isin in group]
            )
            f_row = filing_tuple(
                accession=accn,
                cik=meta["cik"],
                series_id=meta["series"],
                class_id=None,
                report_date=meta["report_date"],
                filing_date=meta["filing_date"],
                is_amendment=meta["is_amendment"],
                source=nport_index.SOURCE_NPORT_BULK,
            )
            h_rows = [holding_tuple(h) for h in holdings]
        except Exception as exc:  # noqa: BLE001 -- one bad filing never stops the run
            logger.error("conversion failed for %s: %s", accn, exc)
            failed.append(accn)
            unsaved.append(accn)
            return True
        pend_f.append(f_row)
        pend_h.extend(h_rows)
        return len(pend_h) < BULK_BATCH_ROWS or flush()

    done = 0
    cur_accn, group = None, []
    ok = True
    for row in _rows(zf, member):
        accn = row["ACCESSION_NUMBER"]
        if accn not in filings:
            continue
        if state["skipping"]:
            if accn == cursor:
                state["seen"] = True
                if accn not in retry:
                    continue
                behind.add(accn)
            elif not state["seen"]:
                if accn not in retry:
                    continue
                behind.add(accn)
            else:
                state["skipping"] = False
        if accn != cur_accn:
            if cur_accn is not None:
                ok = finalize(cur_accn, group)
                done += cur_accn not in behind  # retries don't use up --limit
                if not ok or (args.limit is not None and done >= args.limit):
                    cur_accn = None
                    break
            cur_accn, group = accn, []
        group.append((row, isins.get(row.get("HOLDING_ID"))))
    else:
        if cur_accn is not None:
            ok = finalize(cur_accn, group)
    limited = args.limit is not None and done >= args.limit
    if state["skipping"] and not state["seen"]:
        logger.error(
            "resume cursor %s not found in %s; nothing ingested", cursor, member
        )
        return 1
    if (pend_f or unsaved) and not state["stopped"]:
        flush()
    if failed:
        logger.error(
            "bulk run finished with %d failed accession(s): %s; cursor advanced, "
            "failures recorded and retried next run (max %d attempts)",
            len(failed),
            ", ".join(failed),
            MAX_FAILED_ATTEMPTS,
        )
        if gave_up:
            logger.error(
                "gave up on %d accession(s) after %d failed attempts, recorded as "
                "mode='%s' (later runs only warn): %s",
                len(gave_up),
                MAX_FAILED_ATTEMPTS,
                ABANDONED_MODE,
                ", ".join(gave_up),
            )
        print(f"  funds={totals['funds']} holdings={totals['holdings']}")  # noqa: T201
        return 1
    if not filings and not state["stopped"] and not limited:
        logger.error(
            "bulk run produced zero filings from %s; cursor not advanced", member
        )
        return 1
    if not state["stopped"] and not limited:
        store.finish_run(quarter, "bulk", sha, totals["funds"], totals["holdings"])
    print(f"  funds={totals['funds']} holdings={totals['holdings']}")  # noqa: T201
    return 0


# -------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    """CLI definition (11 flags per #69)."""
    p = argparse.ArgumentParser(description="Ingest SEC N-PORT-P filings (#69).")
    p.add_argument("--mode", choices=("bulk", "incremental"), required=True)
    p.add_argument("--quarter", help="bulk: e.g. 2026Q1")
    p.add_argument("--cik", action="append", help="incremental: CIK (repeatable)")
    p.add_argument(
        "--etf-only", action="store_true", help="only ETFs in sec_nport_fund_map"
    )
    p.add_argument("--limit", type=int, default=None, help="cap accessions this run")
    p.add_argument(
        "--sleep", type=float, default=0.2, help="seconds between SEC requests"
    )
    p.add_argument("--dry-run", action="store_true", help="discover only; no writes")
    p.add_argument("--database", default=None, help="target MySQL database")
    p.add_argument(
        "--with-raw", action="store_true", help="store raw XML on the filing"
    )
    p.add_argument("--max-runtime", type=float, default=None, help="seconds, then stop")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns the process exit code."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.mode == "bulk" and not args.quarter:
        logger.error("--quarter is required for bulk mode")
        return 2
    if args.mode == "incremental" and not (args.cik or args.etf_only):
        logger.error("incremental mode needs --cik and/or --etf-only")
        return 2
    started = time.monotonic()
    deadline = started + args.max_runtime if args.max_runtime else None
    try:
        store = make_store(args)
        if args.mode == "bulk":
            return run_bulk(args, store, deadline)
        stats = run_incremental(args, store, deadline)
    except db_target.DatabaseTargetMismatch as exc:
        logger.error("%s", exc)
        return 2
    except sec_http.SecHttpConfigError as exc:
        logger.error("SEC User-Agent not configured: %s", exc)
        return 1
    except BulkDiscoveryEmpty as exc:
        logger.error("bulk discovery found nothing: %s", exc)
        return 1
    except Exception as exc:  # noqa: BLE001
        logger.error("ingest aborted: %s", exc)
        return 1
    failures = stats.pop("failures", [])
    for name, value in stats.items():
        print(f"  {name:<10}: {value}")  # noqa: T201
    if failures:
        logger.error(
            "%d failure(s), will be retried on the next run: %s",
            len(failures),
            ", ".join(failures),
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
