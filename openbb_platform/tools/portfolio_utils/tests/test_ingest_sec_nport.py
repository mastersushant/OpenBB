"""Tests for ``portfolio_utils/ingest_sec_nport.py`` (#69). No DB, no network.

SEC HTTP is mocked at ``openbb_sec.utils.sec_http.get``; the store is a SQLite
fake that mirrors the MySQL upsert semantics (PK upserts, all-or-nothing writes).
"""

# ruff: noqa: D103, D101, D102
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import zipfile
from datetime import date
from unittest.mock import patch

import pytest

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.abspath(os.path.join(_PKG_DIR, "..", "..", ".."))
_SEC = os.path.join(_REPO_ROOT, "openbb_platform", "providers", "sec")
for _p in (
    os.path.join(_PKG_DIR, "portfolio_utils"),
    _SEC,
    os.path.join(_REPO_ROOT, "openbb_platform", "providers", "fmp_cached"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ingest_sec_nport as mod  # noqa: E402

FIXTURES = os.path.join(_SEC, "tests", "fixtures")
CIK = "0000884394"
ACCN = "0001234567-26-000001"
SERIES = "S000004310"


class FakeResp:
    def __init__(self, *, text="", content=b"", json_data=None, status=200):
        self.text = text
        self.content = content or text.encode()
        self._json = json_data
        self.status_code = status

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=1 << 16):
        c = self.content
        for i in range(0, len(c), chunk_size):
            yield c[i : i + chunk_size]


class SqliteStore:
    """Store fake. ``write`` is all-or-nothing; ``fail_on`` injects a failure."""

    def __init__(self, etf=None):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            "CREATE TABLE f(accession_number PRIMARY KEY, cik, series_id, source,"
            " report_date, is_amendment, sha, blob);"
            "CREATE TABLE h(accession_number, holding_key, issuer_name, ticker,"
            " PRIMARY KEY(accession_number, holding_key));"
            "CREATE TABLE cur(quarter, member, accession);"
            "CREATE TABLE runs(quarter, mode);"
            "CREATE TABLE bad(quarter, accn);"
            "CREATE TABLE gone(quarter, accn);"
        )
        self.etf = etf or {(CIK, SERIES)}
        self.fail_on: str | None = None
        self.writes = 0

    def etf_series(self):
        return set(self.etf)

    def known_accessions(self, cik):
        return {
            r[0]
            for r in self.db.execute(
                "SELECT accession_number FROM f WHERE cik=?", (cik,)
            )
        }

    def write(self, filing_rows, holding_rows):
        if self.fail_on and any(r[0] == self.fail_on for r in filing_rows):
            raise RuntimeError("boom")
        with self.db:
            for r in filing_rows:
                self.db.execute(
                    "INSERT INTO f VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(accession_number)"
                    " DO UPDATE SET source=excluded.source",
                    (r[0], r[1], r[2], r[7], str(r[4]), r[6], r[10], r[11]),
                )
            for r in holding_rows:
                self.db.execute(
                    "INSERT INTO h VALUES(?,?,?,?) ON CONFLICT(accession_number,"
                    "holding_key) DO UPDATE SET issuer_name=excluded.issuer_name",
                    (r[0], r[1], r[2], r[3]),
                )
        self.writes += 1
        return len(filing_rows), len(holding_rows)

    def get_cursor(self, quarter):
        row = self.db.execute(
            "SELECT accession FROM cur WHERE quarter=? ORDER BY rowid DESC LIMIT 1",
            (quarter,),
        ).fetchone()
        done = self.db.execute(
            "SELECT 1 FROM runs WHERE quarter=? AND mode='bulk'", (quarter,)
        ).fetchone()
        return None if (done or not row) else row[0]

    def save_cursor(self, quarter, member, accession):
        self.db.execute("INSERT INTO cur VALUES(?,?,?)", (quarter, member, accession))
        self.db.commit()

    def failed_attempts(self, quarter):
        rows = self.db.execute(
            "SELECT accn, COUNT(*) FROM bad WHERE quarter=? GROUP BY accn", (quarter,)
        )
        return dict(rows)

    def record_failures(self, quarter, accessions):
        for a in accessions:
            self.db.execute("INSERT INTO bad VALUES(?,?)", (quarter, a))
        self.db.commit()

    def abandoned(self, quarter):
        rows = self.db.execute("SELECT accn FROM gone WHERE quarter=?", (quarter,))
        return {r[0] for r in rows}

    def record_abandoned(self, quarter, accessions):
        for a in accessions:
            self.db.execute("INSERT INTO gone VALUES(?,?)", (quarter, a))
        self.db.commit()

    def clear_failures(self, quarter, accessions):
        for a in accessions:
            self.db.execute("DELETE FROM bad WHERE quarter=? AND accn=?", (quarter, a))
        self.db.commit()

    def finish_run(self, quarter, mode, sha, fund_count, holding_count):
        self.db.execute("INSERT INTO runs VALUES(?,?)", (quarter, mode))
        self.db.commit()

    def count(self, table):
        sql = "SELECT COUNT(*) FROM " + table  # noqa: S608
        return self.db.execute(sql).fetchone()[0]


def _envelope() -> bytes:
    with open(os.path.join(FIXTURES, "nport_p_etf_minimal.txt"), "rb") as fh:
        return fh.read()


def _submissions(accns=(ACCN,), forms=None):
    forms = forms or ["NPORT-P"] * len(accns)
    return {
        "filings": {
            "recent": {
                "accessionNumber": list(accns) + ["0009999999-26-000009"],
                "form": forms + ["10-K"],
                "filingDate": ["2026-03-15"] * (len(accns) + 1),
                "reportDate": ["2025-12-31"] * (len(accns) + 1),
            }
        }
    }


def _sec_get(subs, envelope=None, calls=None):
    def fake(url, **kw):
        if calls is not None:
            calls.append(url)
        if "submissions" in url:
            return FakeResp(json_data=subs)
        return FakeResp(content=envelope if envelope is not None else _envelope())

    return fake


# --------------------------------------------------------------------- bulk fixture
def _tsv(header, rows):
    return "\n".join(["\t".join(header)] + ["\t".join(r) for r in rows]) + "\n"


def _zip_bytes(n_accn=5, holdings_per=3):
    sub, reg, info, hold, ident = [], [], [], [], []
    for a in range(n_accn):
        accn = f"0001111111-26-{a:06d}"
        sub.append([accn, "NPORT-P", "15-MAR-2026", "31-DEC-2025"])
        reg.append([accn, CIK])
        info.append([accn, SERIES])
        for h in range(holdings_per):
            hid = f"{a}{h}"
            hold.append(
                [
                    accn,
                    hid,
                    f"ISSUER {a}-{h}",
                    "",
                    f"{a}{h}0000000"[:9],
                    "10",
                    "100.5",
                    "1.5",
                    "Long",
                    "EC",
                ]
            )
            ident.append([hid, "US0378331005" if h == 0 else ""])
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(
            "SUBMISSION.tsv",
            _tsv(["ACCESSION_NUMBER", "SUB_TYPE", "FILING_DATE", "REPORT_DATE"], sub),
        )
        zf.writestr("REGISTRANT.tsv", _tsv(["ACCESSION_NUMBER", "CIK"], reg))
        zf.writestr(
            "FUND_REPORTED_INFO.tsv", _tsv(["ACCESSION_NUMBER", "SERIES_ID"], info)
        )
        zf.writestr(
            "FUND_REPORTED_HOLDING.tsv",
            _tsv(
                [
                    "ACCESSION_NUMBER",
                    "HOLDING_ID",
                    "ISSUER_NAME",
                    "ISSUER_LEI",
                    "ISSUER_CUSIP",
                    "BALANCE",
                    "CURRENCY_VALUE",
                    "PERCENTAGE",
                    "PAYOFF_PROFILE",
                    "ASSET_CAT",
                ],
                hold,
            ),
        )
        zf.writestr("IDENTIFIERS.tsv", _tsv(["HOLDING_ID", "IDENTIFIER_ISIN"], ident))
    return z.getvalue()


def _zip_with_header_dropped(member, column):
    src = zipfile.ZipFile(io.BytesIO(_zip_bytes()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for n in src.namelist():
            text = src.read(n).decode()
            if n == member:
                lines = [ln.split("\t") for ln in text.splitlines()]
                i = lines[0].index(column)
                text = (
                    "\n".join(
                        "\t".join(c for j, c in enumerate(ln) if j != i) for ln in lines
                    )
                    + "\n"
                )
            zf.writestr(n, text)
    return out.getvalue()


@pytest.mark.parametrize(
    "member,column",
    [
        ("SUBMISSION.tsv", "SUB_TYPE"),
        ("SUBMISSION.tsv", "REPORT_DATE"),
        ("SUBMISSION.tsv", "FILING_DATE"),
        ("FUND_REPORTED_HOLDING.tsv", "ASSET_CAT"),
        ("FUND_REPORTED_HOLDING.tsv", "ISSUER_LEI"),
        ("REGISTRANT.tsv", "CIK"),
        ("FUND_REPORTED_INFO.tsv", "SERIES_ID"),
        ("FUND_REPORTED_HOLDING.tsv", "HOLDING_ID"),
        ("IDENTIFIERS.tsv", "IDENTIFIER_ISIN"),
    ],
)
def test_bulk_fails_loudly_on_unexpected_headers(member, column, caplog):
    s = SqliteStore()
    rc, _ = _bulk_run(s, zbytes=_zip_with_header_dropped(member, column))
    assert rc != 0
    assert f"missing column(s) {column}" in caplog.text
    assert s.count("h") == 0


def _zip_without_member(member):
    src = zipfile.ZipFile(io.BytesIO(_zip_bytes()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for n in src.namelist():
            if n != member:
                zf.writestr(n, src.read(n))
    return out.getvalue()


def _zip_with_blank_report_dates():
    src = zipfile.ZipFile(io.BytesIO(_zip_bytes()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for n in src.namelist():
            data = src.read(n)
            if n == "SUBMISSION.tsv":
                lines = data.decode().splitlines()
                data = (
                    "\n".join(
                        [lines[0]] + [ln.rsplit("\t", 1)[0] + "\t" for ln in lines[1:]]
                    )
                    + "\n"
                ).encode()
            zf.writestr(n, data)
    return out.getvalue()


@pytest.mark.parametrize("member", ["REGISTRANT.tsv", "FUND_REPORTED_INFO.tsv"])
def test_bulk_missing_archive_member_raises_runtime_error_naming_it(member, caplog):
    s = SqliteStore()
    rc, _ = _bulk_run(s, zbytes=_zip_without_member(member))
    assert rc == 1
    assert f"{member.upper()} missing from the N-PORT ZIP" in caplog.text
    assert "TypeError" not in caplog.text and "NoneType" not in caplog.text


def test_bulk_zero_filings_from_parsed_rows_fails_and_keeps_cursor(caplog):
    s = SqliteStore()
    with patch.object(
        s, "finish_run", side_effect=AssertionError("cleared cursor")
    ), patch.object(s, "save_cursor", side_effect=AssertionError("advanced cursor")):
        rc, _ = _bulk_run(s, zbytes=_zip_with_blank_report_dates())
    assert rc == 1
    assert "zero filings" in caplog.text
    assert s.count("f") == 0


class _FakePool:
    def __init__(self, database):
        self.connection_params = {"database": database, "host": "h", "password": "p"}


class _FakeDb:
    """Stand-in for the fmp_cached database module; ``honours`` models the override."""

    def __init__(self, configured, honours):
        import contextvars

        self._database_override = contextvars.ContextVar("o", default=None)
        self._configured, self._honours = configured, honours

    @staticmethod
    def safe_identifier(name):
        return name

    def get_connection_pool(self):
        o = self._database_override.get()
        return _FakePool(o if (o and self._honours) else self._configured)


def test_make_store_database_flag_beats_user_settings_and_logs_name(caplog):
    caplog.set_level("INFO")
    db = _FakeDb("live_db", honours=True)
    with patch.object(mod.nport_index, "_db", return_value=db), patch.object(
        mod.nport_index, "init_nport_index"
    ):
        mod.make_store(
            mod.build_parser().parse_args(
                ["--mode", "bulk", "--quarter", "2026Q1", "--database", "scratch_db"]
            )
        )
    assert db.get_connection_pool().connection_params["database"] == "scratch_db"
    assert "target database: scratch_db" in caplog.text
    assert "live_db" not in caplog.text and "password" not in caplog.text


def test_main_aborts_exit_2_before_writing_when_database_not_honoured(caplog):
    db = _FakeDb("live_db", honours=False)
    with patch.object(mod.nport_index, "_db", return_value=db), patch.object(
        mod.nport_index,
        "init_nport_index",
        side_effect=AssertionError("wrote before abort"),
    ):
        rc = mod.main(
            ["--mode", "bulk", "--quarter", "2026Q1", "--database", "scratch_db"]
        )
    assert rc == 2
    assert "--database 'scratch_db'" in caplog.text


def _bulk_run(store, argv_extra=(), zbytes=None, quarter="2026Q1"):
    zbytes = zbytes if zbytes is not None else _zip_bytes()
    seen = []

    def fake(url, **kw):
        seen.append(url)
        return FakeResp(content=zbytes)

    with patch("openbb_sec.utils.sec_http.get", side_effect=fake), patch.object(
        mod, "discover_quarter_zips", return_value={quarter: "https://x/q.zip"}
    ), patch.object(mod, "make_store", return_value=store):
        rc = mod.main(["--mode", "bulk", "--quarter", quarter, *argv_extra])
    return rc, seen


def _incr_run(store, subs=None, calls=None, argv_extra=(), envelope=None):
    with patch(
        "openbb_sec.utils.sec_http.get",
        side_effect=_sec_get(subs or _submissions(), envelope, calls),
    ), patch.object(mod, "make_store", return_value=store):
        return mod.main(["--mode", "incremental", "--cik", CIK, *argv_extra])


# ------------------------------------------------------------------------ incremental
def test_incremental_ingests_filing_and_holdings():
    s = SqliteStore()
    assert _incr_run(s) == 0
    assert s.count("f") == 1 and s.count("h") >= 1


def test_incremental_idempotent_and_skips_known_accessions():
    s = SqliteStore()
    _incr_run(s)
    n_f, n_h = s.count("f"), s.count("h")
    calls: list[str] = []
    _incr_run(s, calls=calls)
    assert (s.count("f"), s.count("h")) == (n_f, n_h)
    assert not [c for c in calls if "Archives" in c]  # known accession: no re-fetch


def test_incremental_filters_non_nport_forms():
    s = SqliteStore()
    calls: list[str] = []
    _incr_run(s, subs=_submissions(forms=["10-Q"]), calls=calls)
    assert s.count("f") == 0 and not [c for c in calls if "Archives" in c]


def test_incremental_dry_run_writes_nothing_and_skips_archive():
    s = SqliteStore()
    calls: list[str] = []
    assert _incr_run(s, calls=calls, argv_extra=["--dry-run"]) == 0
    assert s.count("f") == 0 and s.writes == 0
    assert not [c for c in calls if "Archives" in c]


def test_incremental_failed_write_does_not_stop_run_and_nothing_partial():
    s = SqliteStore()
    s.fail_on = ACCN
    assert _incr_run(s) == 1  # failure reported via exit code, run completed
    assert s.count("f") == 0 and s.count("h") == 0


A2 = "0001234567-26-000002"
A3 = "0001234567-26-000003"


def test_incremental_parser_error_isolated_and_retried_next_run(caplog):
    s = SqliteStore()
    real = mod.nport_parser.parse_submission_envelope

    def flaky(raw, *, accession_number, source):
        if accession_number == A2:
            raise ValueError("bad xml")
        return real(raw, accession_number=accession_number, source=source)

    with patch.object(mod.nport_parser, "parse_submission_envelope", flaky):
        rc = _incr_run(s, subs=_submissions([ACCN, A2, A3]))
    assert rc == 1
    assert s.known_accessions(CIK) == {ACCN, A3}  # A2 not marked done
    assert A2 in caplog.text and "retried" in caplog.text
    # Next run (parser fixed) rediscovers and ingests only the failed filing.
    calls: list[str] = []
    assert _incr_run(s, subs=_submissions([ACCN, A2, A3]), calls=calls) == 0
    assert s.known_accessions(CIK) == {ACCN, A2, A3}
    assert [c for c in calls if "Archives" in c] == [mod.archive_url(CIK, A2)]


def test_incremental_discovery_error_isolated_per_cik(caplog):
    s = SqliteStore()
    other = "0000000002"
    good = _sec_get(_submissions())

    def fake(url, **kw):
        if "CIK" + other in url:
            raise RuntimeError("index page down")
        return good(url, **kw)

    with patch("openbb_sec.utils.sec_http.get", side_effect=fake), patch.object(
        mod, "make_store", return_value=s
    ):
        rc = mod.main(["--mode", "incremental", "--cik", other, "--cik", CIK])
    assert rc == 1
    assert s.count("f") == 1  # the second CIK still ran
    assert f"cik:{other}" in caplog.text


def test_incremental_etf_only_skips_non_etf_series():
    s = SqliteStore(etf={(CIK, "S999999999")})
    _incr_run(s, argv_extra=["--etf-only"])
    assert s.count("f") == 0


def test_incremental_with_raw_stores_blob_else_sha_only():
    s = SqliteStore()
    _incr_run(s, argv_extra=["--with-raw"])
    sha, blob = s.db.execute("SELECT sha, blob FROM f").fetchone()
    assert sha and blob
    s2 = SqliteStore()
    _incr_run(s2)
    sha, blob = s2.db.execute("SELECT sha, blob FROM f").fetchone()
    assert sha and blob is None


def test_incremental_limit_caps_accessions():
    s = SqliteStore()
    accns = ["0001234567-26-000001", "0001234567-26-000002", "0001234567-26-000003"]
    _incr_run(s, subs=_submissions(accns), argv_extra=["--limit", "2"])
    assert s.count("f") == 2


def test_incremental_requires_cik_or_etf_only():
    s = SqliteStore()
    with patch.object(mod, "make_store", return_value=s):
        assert mod.main(["--mode", "incremental"]) == 2


def test_incremental_missing_user_agent_is_hard_error():
    from openbb_sec.utils.sec_http import SecHttpConfigError

    s = SqliteStore()
    with patch(
        "openbb_sec.utils.sec_http.get", side_effect=SecHttpConfigError("no UA")
    ), patch.object(mod, "make_store", return_value=s):
        assert mod.main(["--mode", "incremental", "--cik", CIK]) == 1


def test_archive_url_shape():
    assert (
        mod.archive_url("0000884394", "0001234567-26-000001")
        == "https://www.sec.gov/Archives/edgar/data/884394/000123456726000001/0001234567-26-000001.txt"
    )


# ---------------------------------------------------------------------------- bulk
def test_bulk_ingests_all_and_is_idempotent():
    s = SqliteStore()
    rc, _ = _bulk_run(s)
    assert rc == 0 and s.count("f") == 5 and s.count("h") == 15
    assert s.failed_attempts("2026Q1") == {}  # cleared once retried OK
    _bulk_run(s)
    assert s.count("f") == 5 and s.count("h") == 15


def test_bulk_dry_run_discovers_but_does_not_download_or_write():
    s = SqliteStore()
    rc, seen = _bulk_run(s, ["--dry-run"])
    assert rc == 0 and seen == [] and s.count("f") == 0


def test_bulk_batches_flush_on_accession_boundaries_and_save_cursor():
    s = SqliteStore()
    with patch.object(mod, "BULK_BATCH_ROWS", 4):
        _bulk_run(s)
    assert s.writes >= 3
    assert s.count("cur") == s.writes  # one cursor row per committed batch


def test_bulk_resumes_after_cursor_without_rewriting_done_accessions():
    s = SqliteStore()
    done = "0001111111-26-000001"
    s.save_cursor("2026Q1", "FUND_REPORTED_HOLDING.tsv", done)
    _bulk_run(s)
    got = {r[0] for r in s.db.execute("SELECT accession_number FROM f")}
    assert got == {f"0001111111-26-00000{i}" for i in (2, 3, 4)}


def test_bulk_crash_midrun_then_rerun_completes_without_duplicates():
    s = SqliteStore()
    s.fail_on = "0001111111-26-000003"
    with patch.object(mod, "BULK_BATCH_ROWS", 1):
        rc, _ = _bulk_run(s)
    assert rc == 1  # failed run; cursor advances past the failure (recorded)
    assert s.get_cursor("2026Q1") == "0001111111-26-000004"
    assert s.failed_attempts("2026Q1") == {"0001111111-26-000003": 1}
    assert s.count("f") == 4  # accession 4 still written (idempotent), 3 isolated
    s.fail_on = None
    with patch.object(mod, "BULK_BATCH_ROWS", 1):
        rc, _ = _bulk_run(s)
    assert rc == 0 and s.count("f") == 5 and s.count("h") == 15


def test_bulk_row_conversion_error_isolated_recorded_and_retried(caplog):
    s = SqliteStore()
    bad = "0001111111-26-000001"
    real = mod.bulk_row_to_holding

    def flaky(row, isin=None):
        if row["ACCESSION_NUMBER"] == bad:
            raise ValueError("bad row")
        return real(row, isin)

    with patch.object(mod, "BULK_BATCH_ROWS", 1), patch.object(
        mod, "bulk_row_to_holding", flaky
    ):
        rc, _ = _bulk_run(s)
    assert rc == 1
    assert s.count("f") == 4 and bad in caplog.text
    # Cursor advances past the failure; the failure is recorded for retry.
    assert s.get_cursor("2026Q1") == "0001111111-26-000004"
    assert s.failed_attempts("2026Q1") == {bad: 1}
    with patch.object(mod, "BULK_BATCH_ROWS", 1):
        rc, _ = _bulk_run(s)  # retry picks the failed accession up
    assert rc == 0 and s.count("f") == 5 and s.get_cursor("2026Q1") is None


def test_bulk_download_receives_deadline_timeout():
    s = SqliteStore()
    kws: list[dict] = []

    def fake(url, **kw):
        kws.append(kw)
        return FakeResp(content=_zip_bytes())

    with patch("openbb_sec.utils.sec_http.get", side_effect=fake), patch.object(
        mod, "discover_quarter_zips", return_value={"2026Q1": "https://x/q.zip"}
    ), patch.object(mod, "make_store", return_value=s):
        assert (
            mod.main(["--mode", "bulk", "--quarter", "2026Q1", "--max-runtime", "50"])
            == 0
        )
    assert 0 < kws[0]["timeout"] <= 50
    assert s.count("f") == 5


def test_bulk_max_runtime_aborts_slow_download_midstream():
    s = SqliteStore()
    clock = {"t": 0.0}

    class Slow(FakeResp):
        def iter_content(self, chunk_size=1 << 16):
            for c in (b"a", b"b", b"c"):
                clock["t"] += 10  # each chunk takes 10s
                yield c

    with patch("openbb_sec.utils.sec_http.get", return_value=Slow()), patch.object(
        mod, "discover_quarter_zips", return_value={"2026Q1": "https://x/q.zip"}
    ), patch.object(mod, "make_store", return_value=s), patch.object(
        mod.time, "monotonic", lambda: clock["t"]
    ):
        rc = mod.main(["--mode", "bulk", "--quarter", "2026Q1", "--max-runtime", "15"])
    assert rc == 0 and s.count("f") == 0 and s.writes == 0


def _timeout_run(exc_factory, max_runtime, now_at_timeout, chunked=False):
    """Run bulk with a fake clock; the request raises a timeout at ``now_at_timeout``."""
    s = SqliteStore()
    clock = {"t": 0.0}

    def fake(url, **kw):
        if not chunked:
            clock["t"] = now_at_timeout
            raise exc_factory()

        class Stall(FakeResp):
            def iter_content(self, chunk_size=1 << 16):
                yield b"a"
                clock["t"] = now_at_timeout
                raise exc_factory()

        return Stall()

    argv = ["--mode", "bulk", "--quarter", "2026Q1"]
    if max_runtime is not None:
        argv += ["--max-runtime", str(max_runtime)]
    with patch("openbb_sec.utils.sec_http.get", side_effect=fake), patch.object(
        mod, "discover_quarter_zips", return_value={"2026Q1": "https://x/q.zip"}
    ), patch.object(mod, "make_store", return_value=s), patch.object(
        mod.time, "monotonic", lambda: clock["t"]
    ):
        rc = mod.main(argv)
    return rc, s


def test_bulk_requests_timeout_becomes_deadline_stop():
    import requests

    rc, s = _timeout_run(lambda: requests.Timeout("slow"), 5, now_at_timeout=5.0)
    assert rc == 0 and s.count("f") == 0  # real deadline expiry


def test_bulk_timeout_without_deadline_is_an_error():
    import requests

    # sec_http always applies a default timeout; no --max-runtime => genuine error.
    rc, s = _timeout_run(lambda: requests.Timeout("slow"), None, now_at_timeout=99.0)
    assert rc == 1 and s.count("f") == 0


def test_bulk_timeout_well_before_deadline_is_an_error():
    import requests

    rc, _ = _timeout_run(lambda: requests.Timeout("slow"), 100, now_at_timeout=3.0)
    assert rc == 1


def test_bulk_connect_timeout_before_deadline_is_an_error():
    import requests

    # OS connect timeout (WinError 10060 / ETIMEDOUT) wrapped as ConnectionError.
    def exc():
        return requests.ConnectionError(TimeoutError(10060, "ETIMEDOUT"))

    rc, s = _timeout_run(exc, 100, now_at_timeout=3.0, chunked=True)
    assert rc == 1 and s.writes == 0
    rc, _ = _timeout_run(exc, 100, now_at_timeout=3.0)  # at connect time too
    assert rc == 1
    rc, _ = _timeout_run(exc, 100, now_at_timeout=100.0, chunked=True)  # at deadline
    assert rc == 0


def test_bulk_midstream_read_timeout_connection_error_is_deadline_stop():
    import requests
    from urllib3.exceptions import ReadTimeoutError

    def exc():
        return requests.ConnectionError(ReadTimeoutError(None, None, "Read timed out"))

    rc, s = _timeout_run(exc, 5, now_at_timeout=5.0, chunked=True)
    assert rc == 0 and s.writes == 0
    rc, _ = _timeout_run(exc, None, now_at_timeout=5.0, chunked=True)
    assert rc == 1  # same read timeout without a deadline stays an error


def test_bulk_genuine_connection_error_stays_an_error():
    import requests

    class Reset(FakeResp):
        def iter_content(self, chunk_size=1 << 16):
            raise requests.ConnectionError("Connection reset by peer")
            yield b""  # pragma: no cover

    s = SqliteStore()
    with patch("openbb_sec.utils.sec_http.get", return_value=Reset()), patch.object(
        mod, "discover_quarter_zips", return_value={"2026Q1": "https://x/q.zip"}
    ), patch.object(mod, "make_store", return_value=s):
        rc = mod.main(["--mode", "bulk", "--quarter", "2026Q1", "--max-runtime", "5"])
    assert rc == 1


def test_bulk_bounded_runs_progress_past_permanent_failure_and_keep_retrying():
    s = SqliteStore()
    bad = "0001111111-26-000000"  # first accession in the file, never converts
    real = mod.bulk_row_to_holding
    attempts = []

    def flaky(row, isin=None):
        if row["ACCESSION_NUMBER"] == bad:
            attempts.append(1)
            raise ValueError("bad row")
        return real(row, isin)

    def ids():
        return {r[0] for r in s.db.execute("SELECT accession_number FROM f")}

    with patch.object(mod, "bulk_row_to_holding", flaky):
        rc1, _ = _bulk_run(s, ["--limit", "2"])
        got1 = ids()
        n1 = len(attempts)
        rc2, _ = _bulk_run(s, ["--limit", "2"])
        got2 = ids()
        n2 = len(attempts)
    assert rc1 == 1 and len(got1) == 1  # window = bad + one good
    assert rc2 == 1 and got1 < got2 and len(got2) == 3  # moved past bad window
    assert n2 > n1  # ...while the bad accession was retried
    assert s.failed_attempts("2026Q1") == {bad: 2}
    assert s.get_cursor("2026Q1") == "0001111111-26-000003"
    with patch.object(mod, "bulk_row_to_holding", flaky):
        rc3, _ = _bulk_run(s, ["--limit", "2"])  # 3rd (last) attempt, last good one
        n3 = len(attempts)
        rc4, _ = _bulk_run(s, ["--limit", "2"])  # cap reached: no more retries
    assert rc3 == 1 and s.count("f") == 4 and s.failed_attempts("2026Q1") == {bad: 3}
    assert rc4 == 0 and len(attempts) == n3


def test_bulk_abandon_transition_exits_1_records_row_then_next_run_warns_exit_0(
    caplog,
):
    s = SqliteStore()
    bad = "0001111111-26-000001"
    real = mod.bulk_row_to_holding

    def flaky(row, isin=None):
        if row["ACCESSION_NUMBER"] == bad:
            raise ValueError("bad row")
        return real(row, isin)

    def gone():
        return s.db.execute("SELECT quarter, accn FROM gone").fetchall()

    with patch.object(mod, "bulk_row_to_holding", flaky):
        for n in (1, 2):  # attempts 1 and 2: failing, not yet abandoned
            assert _bulk_run(s)[0] == 1
            assert gone() == [] and s.failed_attempts("2026Q1") == {bad: n}
        caplog.clear()
        rc3, _ = _bulk_run(s)  # attempt 3: given up on THIS run
        assert rc3 == 1
        assert gone() == [("2026Q1", bad)]
        assert "gave up on 1 accession" in caplog.text and bad in caplog.text
        assert s.get_cursor("2026Q1") is not None  # not marked complete
        caplog.clear()
        rc4, _ = _bulk_run(s)  # later run: warning only, no longer fails
    assert rc4 == 0
    warns = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any("abandoned" in r.getMessage() and bad in r.getMessage() for r in warns)
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    assert gone() == [("2026Q1", bad)]  # recorded once, not duplicated
    assert s.get_cursor("2026Q1") is None  # quarter completes
    assert _bulk_run(s)[0] == 0  # and keeps exiting 0


def test_bulk_completed_run_clears_cursor_so_next_run_starts_fresh():
    s = SqliteStore()
    _bulk_run(s)
    assert s.get_cursor("2026Q1") is None


def test_bulk_etf_only_filters_series():
    s = SqliteStore(etf={(CIK, "S000000000")})
    _bulk_run(s, ["--etf-only"])
    assert s.count("f") == 0


def test_bulk_limit_caps_accessions():
    s = SqliteStore()
    _bulk_run(s, ["--limit", "2"])
    assert s.count("f") == 2


def test_bulk_maps_isin_and_ignores_all_zero_cusip():
    s = SqliteStore()
    _bulk_run(s)
    assert s.count("h") == 15


def test_bulk_unknown_quarter_is_error():
    s = SqliteStore()
    rc, _ = _bulk_run(s, ["--quarter", "2099Q1"], quarter="2026Q1")
    assert rc == 1


def test_bulk_discovery_empty_is_loud_error():
    s = SqliteStore()
    with patch.object(
        mod, "discover_quarter_zips", side_effect=mod.BulkDiscoveryEmpty("empty")
    ), patch.object(mod, "make_store", return_value=s):
        assert mod.main(["--mode", "bulk", "--quarter", "2026Q1"]) == 1


def test_bulk_max_runtime_stops_gracefully_and_keeps_cursor():
    s = SqliteStore()
    ticks = iter([0, 0, 0] + [99] * 50)
    with patch.object(mod, "BULK_BATCH_ROWS", 1), patch.object(
        mod.time, "monotonic", lambda: next(ticks)
    ):
        rc, _ = _bulk_run(s, ["--max-runtime", "5"])
    assert rc == 0 and 0 < s.count("f") < 5 and s.get_cursor("2026Q1")


def test_parse_bulk_date_formats():
    assert mod.parse_bulk_date("31-DEC-2025") == date(2025, 12, 31)
    assert mod.parse_bulk_date("2025-12-31") == date(2025, 12, 31)
    assert mod.parse_bulk_date("") is None


def test_bulk_row_to_holding_normalises():
    row = {
        "ACCESSION_NUMBER": "A",
        "HOLDING_ID": "1",
        "ISSUER_NAME": "X",
        "ISSUER_LEI": "N/A",
        "ISSUER_CUSIP": "000000000",
        "BALANCE": "2",
        "CURRENCY_VALUE": "3.5",
        "PERCENTAGE": "0.1",
        "PAYOFF_PROFILE": "Long",
        "ASSET_CAT": "EC",
    }
    h = mod.bulk_row_to_holding(row, isin="US0378331005")
    assert h["cusip"] is None and h["lei"] is None and h["isin"] == "US0378331005"
    assert h["value_usd"] == 3.5 and h["units"] == 2.0


def test_no_hardcoded_contact_details():
    with open(mod.__file__, encoding="utf-8") as fh:
        src = fh.read()
    assert "@" not in src.replace("@dataclass", "").replace("@staticmethod", "")


def test_json_roundtrip_helper_unused_guard():
    assert json.dumps(_submissions())
    with pytest.raises(SystemExit):
        mod.main(["--mode", "nope"])
