"""Unit tests for openbb_fmp_cached.models.etf_holdings_issuer (#97 T4).

All offline -- the synthetic SSGA fixture XLSX is generated in-test, and
requests.get is patched so no live network call is made.

The fixture layout mirrors the live SSGA workbook layout confirmed by
the T1 spike (design doc §0.4): header row at index 4, columns
Name|Ticker|Identifier|SEDOL|Weight|Sector|Shares Held|Local Currency,
weight as percentage-decimal (divide by 100), Identifier = 9-char CUSIP.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import openpyxl
import pytest


def _no_sectors(symbols):
    """Hermetic sector_lookup stub: never touches the DB."""
    return {}


def _build_ssga_fixture_workbook(path: Path) -> None:
    """Build a tiny SSGA-shaped XLSX. Mirrors live XLK layout from T1 spike.

    Rows 0-3: metadata; row 4: header; rows 5+: data including 1 cash row
    and 1 dash-only row to exercise the parser's skip logic.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "holdings"
    # 4 metadata rows
    ws.append(["Fund Name:", "Technology Select Sector SPDR Fund"])
    ws.append(["Ticker Symbol:", "XLK"])
    ws.append(["Holdings:", "As of 25-Jun-2026"])
    ws.append([])
    # Header row (index 4)
    ws.append(
        [
            "Name",
            "Ticker",
            "Identifier",
            "SEDOL",
            "Weight",
            "Sector",
            "Shares Held",
            "Local Currency",
        ]
    )
    # Data rows (3 real holdings)
    ws.append(
        [
            "NVIDIA CORP",
            "NVDA",
            "67066G104",
            "2379504",
            14.79788,
            "-",
            90692271.0,
            "USD",
        ]
    )
    ws.append(
        ["APPLE INC", "AAPL", "037833100", "2046251", 12.613907, "-", 54995918.0, "USD"]
    )
    ws.append(
        [
            "MICROSOFT CORP",
            "MSFT",
            "594918104",
            "2588173",
            8.180864,
            "Information Technology",
            27815318.0,
            "USD",
        ]
    )
    # Cash row (parser must skip — name contains "CASH")
    ws.append(["USD CASH", "-", "-", "-", 0.05, "-", 0, "USD"])
    # Dash-only row (parser must skip — ticker is "-")
    ws.append(["-", "-", "-", "-", "-", "-", "-", "-"])
    wb.save(path)


@pytest.fixture
def ssga_fixture_path(tmp_path: Path) -> Path:
    """Build a tiny SSGA-shaped fixture XLSX in a tmp dir; return its path."""
    p = tmp_path / "ssga_xlk_sample.xlsx"
    _build_ssga_fixture_workbook(p)
    return p


# ---------------------------------------------------------------------------
# _parse_ssga_xlsx
# ---------------------------------------------------------------------------


def test_parse_ssga_xlsx_yields_three_real_holdings(ssga_fixture_path):
    """3 real rows + cash + dash-only = 3 returned."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    assert len(rows) == 3
    assert [r["symbol"] for r in rows] == ["NVDA", "AAPL", "MSFT"]


def test_parse_ssga_xlsx_skips_cash_rows(ssga_fixture_path):
    """USD CASH name is excluded."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    assert all((r.get("name") or "").upper() != "USD CASH" for r in rows)


def test_parse_ssga_xlsx_skips_dash_only_rows(ssga_fixture_path):
    """Ticker '-' is excluded."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    assert all(r["symbol"] != "-" for r in rows)


def test_parse_ssga_xlsx_emits_weight_as_percent_not_fraction(ssga_fixture_path):
    """SSGA writes weight as 14.79788 (%); parser passes it through unchanged.

    UPDATED for #512: the previous version of this test asserted parser
    output was a *fraction* (0.14 < w < 0.15), which was correct given
    the previous `if weight > 1: weight /= 100` heuristic. But that
    heuristic was actually a bug — it silently kept sub-1% holdings as
    fractional-looking-numbers-that-are-really-percentages, producing
    SPY total_weight = 57 instead of 1. Discovered by #512's live
    fixtures. The correct behavior is: parser emits percentages
    UNCHANGED (matching FMP's raw API shape); the FMPEtfHoldingsData
    validator normalizes percent → fraction at model construction.
    """
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    nvda = next(r for r in rows if r["symbol"] == "NVDA")
    # Percent form: NVDA in XLK ≈ 14.79%
    assert 14.0 < nvda["weight"] < 15.5


def test_parse_ssga_xlsx_extracts_cusip_from_identifier(ssga_fixture_path):
    """The Identifier column is the 9-char CUSIP."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    aapl = next(r for r in rows if r["symbol"] == "AAPL")
    assert aapl["cusip"] == "037833100"


def test_parse_ssga_xlsx_extracts_shares(ssga_fixture_path):
    """Shares Held column is read as a float."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    aapl = next(r for r in rows if r["symbol"] == "AAPL")
    assert aapl["shares"] == 54995918.0


def test_parse_ssga_xlsx_extracts_name(ssga_fixture_path):
    """Name column is preserved verbatim (stripped)."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    aapl = next(r for r in rows if r["symbol"] == "AAPL")
    assert aapl["name"] == "APPLE INC"


def test_parse_ssga_xlsx_keeps_sector_and_nulls_dash(ssga_fixture_path):
    """Sector column maps to ``sector``; SSGA's "-" placeholder becomes None (#183)."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = {
        r["symbol"]: r
        for r in _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    }
    assert rows["MSFT"]["sector"] == "Information Technology"
    assert rows["NVDA"]["sector"] is None


def test_parse_ssga_xlsx_sets_data_source_tag(ssga_fixture_path):
    """Every parsed row carries data_source='issuer_ssga' for tier attribution."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    rows = _parse_ssga_xlsx(ssga_fixture_path.read_bytes(), ticker="XLK")
    assert all(r["data_source"] == "issuer_ssga" for r in rows)


def test_parse_ssga_xlsx_empty_content_returns_empty():
    """Bad bytes don't crash; return []."""
    from openbb_fmp_cached.models.etf_holdings_issuer import _parse_ssga_xlsx

    assert _parse_ssga_xlsx(b"", ticker="XLK") == []


# ---------------------------------------------------------------------------
# ISSUER_REGISTRY
# ---------------------------------------------------------------------------


def test_issuer_registry_has_all_eleven_spdrs():
    """All 11 GICS sector SPDRs (techtrade scan universe) are registered."""
    from openbb_fmp_cached.models.etf_holdings_issuer import ISSUER_REGISTRY

    for t in (
        "XLB",
        "XLC",
        "XLE",
        "XLF",
        "XLI",
        "XLK",
        "XLP",
        "XLRE",
        "XLU",
        "XLV",
        "XLY",
    ):
        assert t in ISSUER_REGISTRY, f"{t} missing from ISSUER_REGISTRY"
        spec = ISSUER_REGISTRY[t]
        assert spec.issuer_id == "issuer_ssga"
        assert t.lower() in spec.url
        assert spec.url.startswith("https://www.ssga.com/")


# ---------------------------------------------------------------------------
# fetch_issuer_holdings
# ---------------------------------------------------------------------------


def test_fetch_issuer_holdings_unknown_ticker_returns_empty_no_http():
    """Unknown ETF -> [] without making any HTTP call."""
    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    fake_http = MagicMock()
    fake_http.get.side_effect = AssertionError("must NOT be called for unknown")
    assert (
        fetch_issuer_holdings("BOGUS", http=fake_http, sector_lookup=_no_sectors) == []
    )
    fake_http.get.assert_not_called()


def test_fetch_issuer_holdings_http_error_returns_empty():
    """Network failure -> [] (never raises)."""
    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    fake_http = MagicMock()
    fake_http.get.side_effect = ConnectionError("DNS down")
    assert fetch_issuer_holdings("XLK", http=fake_http, sector_lookup=_no_sectors) == []


def test_fetch_issuer_holdings_404_returns_empty():
    """4xx response -> [] (never raises)."""
    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    response = MagicMock(status_code=404)
    response.raise_for_status.side_effect = Exception("404 Not Found")
    fake_http = MagicMock()
    fake_http.get.return_value = response
    assert fetch_issuer_holdings("XLK", http=fake_http, sector_lookup=_no_sectors) == []


def test_fetch_issuer_holdings_happy_path_returns_rows(ssga_fixture_path):
    """200 + valid SSGA workbook -> parsed rows with data_source tag."""
    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    fake_http = MagicMock()
    response = MagicMock(status_code=200)
    response.content = ssga_fixture_path.read_bytes()
    response.raise_for_status.return_value = None
    fake_http.get.return_value = response
    rows = fetch_issuer_holdings("XLK", http=fake_http, sector_lookup=_no_sectors)
    assert len(rows) == 3
    assert all(r["data_source"] == "issuer_ssga" for r in rows)
    # URL hit was the SPDR XLK template
    called_url = fake_http.get.call_args.args[0]
    assert "holdings-daily-us-en-xlk.xlsx" in called_url


def test_fetch_issuer_holdings_uppercases_input(ssga_fixture_path):
    """`xlk` (lowercase) resolves to the same XLK ISSUER_REGISTRY entry."""
    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    fake_http = MagicMock()
    response = MagicMock(status_code=200)
    response.content = ssga_fixture_path.read_bytes()
    response.raise_for_status.return_value = None
    fake_http.get.return_value = response
    rows = fetch_issuer_holdings("xlk", http=fake_http, sector_lookup=_no_sectors)
    assert len(rows) == 3


# ---------------------------------------------------------------------------
# #183: SPDR trust products (SPY/DIA) ship '-' sectors -> profile lookup fill
# ---------------------------------------------------------------------------

_LOGGER = "openbb_fmp_cached.models.etf_holdings_issuer"

_SPY_ROWS = [
    ("APPLE INC", "AAPL", "037833100", 7.1, "Information Technology"),
    ("MICROSOFT CORP", "MSFT", "594918104", 6.5, "Information Technology"),
    ("AMAZON.COM INC", "AMZN", "023135106", 3.9, "Consumer Discretionary"),
    ("JPMORGAN CHASE & CO", "JPM", "46625H100", 1.5, "Financials"),
    ("EXXON MOBIL CORP", "XOM", "30231G102", 1.1, "Energy"),
    ("UNKNOWN CO", "ZZZZ", "000000000", 0.1, None),
]
_SPY_SECTORS = {r[1]: r[4] for r in _SPY_ROWS}


def _spy_http(tmp_path: Path) -> MagicMock:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Fund Name:", "SPDR S&P 500 ETF Trust"])
    ws.append(["Ticker Symbol:", "SPY"])
    ws.append(["Holdings:", "As of 25-Jun-2026"])
    ws.append([])
    ws.append(
        ["Name", "Ticker", "Identifier", "SEDOL", "Weight", "Sector", "Shares Held"]
    )
    for name, tk, cusip, w, _sec in _SPY_ROWS:
        ws.append([name, tk, cusip, "0000000", w, "-", 1000.0])
    p = tmp_path / "spy.xlsx"
    wb.save(p)
    resp = MagicMock()
    resp.status_code = 200
    resp.content = p.read_bytes()
    resp.raise_for_status.return_value = None
    http = MagicMock()
    http.get.return_value = resp
    return http


def _fake_lookup(symbols):
    return {s: _SPY_SECTORS.get(s) for s in symbols}


def test_spy_sectors_filled_and_country_us(tmp_path):
    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    calls = []

    def lookup(symbols):
        calls.append(list(symbols))
        return _fake_lookup(symbols)

    rows = fetch_issuer_holdings("SPY", http=_spy_http(tmp_path), sector_lookup=lookup)
    assert len(calls) == 1, "lookup must be one batched call"
    by_sym = {r["symbol"]: r for r in rows}
    assert by_sym["AAPL"]["sector"] == "Information Technology"
    assert by_sym["ZZZZ"]["sector"] is None
    assert all(r["country"] == "US" for r in rows)


def test_spy_sector_coverage_at_least_80_percent(tmp_path):
    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    rows = fetch_issuer_holdings(
        "SPY", http=_spy_http(tmp_path), sector_lookup=_fake_lookup
    )
    covered = sum(1 for r in rows if r["sector"]) / len(rows)
    assert covered >= 0.8, f"sector coverage {covered:.0%} below 80%"


def test_sector_lookup_failure_leaves_none_one_warning(tmp_path, caplog):
    import logging

    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    def boom(symbols):
        raise RuntimeError("db down")

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        rows = fetch_issuer_holdings(
            "SPY", http=_spy_http(tmp_path), sector_lookup=boom
        )
    assert rows and all(r["sector"] is None for r in rows)
    assert all(r["country"] == "US" for r in rows)
    failed = [r for r in caplog.records if "sector lookup failed" in r.getMessage()]
    assert len(failed) == 1
    assert "db down" not in failed[0].getMessage()


def test_all_sectors_none_warns_loud_empty(tmp_path, caplog):
    import logging

    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        fetch_issuer_holdings(
            "SPY", http=_spy_http(tmp_path), sector_lookup=_no_sectors
        )
    assert any("0 of" in r.getMessage() for r in caplog.records)


def test_default_sector_lookup_degrades_on_blocked_real_db(tmp_path, caplog):
    """#183: RealDatabaseBlockedError (a pymysql OperationalError) from the
    default equity_profile lookup leaves sectors None, never raises.
    """
    import logging
    from unittest.mock import patch

    from openbb_fmp_cached.models.etf_holdings_issuer import fetch_issuer_holdings
    from openbb_fmp_cached.testing import RealDatabaseBlockedError

    def blocked(sql, params=()):
        raise RealDatabaseBlockedError("real database blocked in tests")

    with (
        patch("openbb_fmp_cached.utils.database.execute_query", new=blocked),
        caplog.at_level(logging.WARNING, logger=_LOGGER),
    ):
        rows = fetch_issuer_holdings("SPY", http=_spy_http(tmp_path))
    assert rows and all(r["sector"] is None for r in rows)
    assert (
        len([r for r in caplog.records if "sector lookup failed" in r.getMessage()])
        == 1
    )


def _run_default_lookup(symbols, db_rows):
    from unittest.mock import patch

    from openbb_fmp_cached.models.etf_holdings_issuer import _default_sector_lookup

    calls = []

    def fake_query(sql, params=()):
        calls.append((sql, tuple(params)))
        return db_rows

    with patch("openbb_fmp_cached.utils.database.execute_query", new=fake_query):
        return _default_sector_lookup(symbols), calls


def test_default_sector_lookup_maps_dotted_class_share_to_dashed_row():
    """#183 F1: SSGA 'BRK.B' must hit the FMP-form 'BRK-B' row, one query."""
    found, calls = _run_default_lookup(
        ["BRK.B", "BF.B", "AAPL"],
        [
            {"symbol": "BRK-B", "sector": "Financial Services"},
            {"symbol": "BF-B", "sector": "Consumer Defensive"},
            {"symbol": "AAPL", "sector": "Technology"},
        ],
    )
    assert found["BRK.B"] == "Financial Services"
    assert found["BF.B"] == "Consumer Defensive"
    assert found["AAPL"] == "Technology"
    assert len(calls) == 1
    sql, params = calls[0]
    assert {"BRK.B", "BRK-B", "BF.B", "BF-B", "AAPL"} <= set(params)
    assert sql.count("%s") == len(params)


def test_default_sector_lookup_prefers_exact_match_over_variant():
    """#183 F1: an exact-form row wins over a dotted/dashed variant row."""
    found, _ = _run_default_lookup(
        ["BRK.B"],
        [
            {"symbol": "BRK-B", "sector": "Dashed"},
            {"symbol": "BRK.B", "sector": "Dotted"},
        ],
    )
    assert found["BRK.B"] == "Dotted"
