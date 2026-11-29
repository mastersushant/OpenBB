#!/usr/bin/env python3
"""Record raw FMP REST responses as JSON fixtures for fmp_cached unit tests (#1306, #1307).

``pi_fmp_record.py`` records VCR cassettes through the fetcher test suite and
clears cache rows in MySQL first. This recorder does neither: it sends one
GET per spec, keeps the real response body and writes it under
``openbb_platform/providers/fmp_cached/tests/fixtures/fmp_rest/``. The key
travels in the ``apikey`` header, never in a URL, and is never written.

Usage::

    python scripts/pi_fmp_record_rest.py                  # record every spec
    python scripts/pi_fmp_record_rest.py --only grades    # names containing text
    python scripts/pi_fmp_record_rest.py --list

A fixture is ``{"path", "params", "status", "recorded", "rows_total",
"truncated", "body"}``; the 10-K workbook (an XLSX download) is stored as
base64 under ``body.content_base64``. Long lists keep the first ``MAX_ROWS`` rows so the
repository stays small; ``rows_total`` says how many FMP sent. A 402 is
recorded as a fixture with ``status: 402`` and the response text, which is the
evidence for a ``plan_limited`` registry entry (see CLAUDE.md).
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT_DIR = REPO / "openbb_platform/providers/fmp_cached/tests/fixtures/fmp_rest"
REST_BASE = "https://financialmodelingprep.com/stable"
MAX_ROWS = 25
PAUSE_S = 0.25

# name -> (path, params). The name is the fixture file stem.
SPECS: dict[str, tuple[str, dict]] = {
    # --- #1306: parameters the old single-query fetchers dropped ---------------
    "search-name": (
        "search-name",
        {"query": "Apple", "limit": 3, "exchange": "NASDAQ"},
    ),
    "search-symbol": (
        "search-symbol",
        {"query": "AAPL", "limit": 3, "exchange": "NASDAQ"},
    ),
    "search-cik": ("search-cik", {"cik": "320193", "limit": 1}),
    "grades-historical": ("grades-historical", {"symbol": "AAPL", "limit": 5}),
    "ratings-historical": ("ratings-historical", {"symbol": "AAPL", "limit": 5}),
    "house-latest": ("house-latest", {"page": 0, "limit": 3}),
    "senate-latest": ("senate-latest", {"page": 0, "limit": 3}),
    "news-crypto-latest": ("news/crypto-latest", {"page": 0, "limit": 3}),
    "delisted-companies": ("delisted-companies", {"page": 0, "limit": 3}),
    "sector-performance-snapshot": (
        "sector-performance-snapshot",
        {"date": "2026-11-20", "exchange": "NASDAQ"},
    ),
    "historical-sector-performance": (
        "historical-sector-performance",
        {
            "sector": "Technology",
            "from": "2026-11-10",
            "to": "2026-11-20",
            "exchange": "NASDAQ",
        },
    ),
    "income-statement-as-reported": (
        "income-statement-as-reported",
        {"symbol": "AAPL", "limit": 2, "period": "FY"},
    ),
    "holidays-by-exchange": (
        "holidays-by-exchange",
        {"exchange": "NASDAQ", "from": "2026-01-01", "to": "2026-12-31"},
    ),
    "economic-indicators": (
        "economic-indicators",
        {"name": "GDP", "from": "2025-01-01", "to": "2026-01-01"},
    ),
    "news-crypto": (
        "news/crypto",
        {"symbols": "BTCUSD", "from": "2026-11-20", "to": "2026-11-21", "limit": 3},
    ),
    "sec-filings-8k": (
        "sec-filings-8k",
        {"from": "2026-11-20", "to": "2026-11-21", "page": 0, "limit": 3},
    ),
    "industry-performance-snapshot": (
        "industry-performance-snapshot",
        {
            "date": "2026-11-20",
            "exchange": "NASDAQ",
            "industry": "Software - Application",
        },
    ),
    # The documented parameter names (cusip / isin / symbol); "query" is ignored by
    # FMP, which then answers with a fixed Apple sample.
    "search-cusip": ("search-cusip", {"cusip": "594918104"}),
    "search-isin": ("search-isin", {"isin": "US5949181045"}),
    "search-exchange-variants": ("search-exchange-variants", {"symbol": "MSFT"}),
    # --- #1307: endpoints that had no fetcher ---------------------------------
    "insider-trading-latest": ("insider-trading/latest", {"page": 0, "limit": 5}),
    "insider-trading-reporting-name": (
        "insider-trading/reporting-name",
        {"name": "Cook"},
    ),
    "insider-trading-transaction-type": ("insider-trading-transaction-type", {}),
    "news-press-releases-latest": (
        "news/press-releases-latest",
        {"page": 0, "limit": 3},
    ),
    "news-stock-latest": ("news/stock-latest", {"page": 0, "limit": 3}),
    "sec-filings-company-search-cik": (
        "sec-filings-company-search/cik",
        {"cik": "320193"},
    ),
    "sec-filings-company-search-symbol": (
        "sec-filings-company-search/symbol",
        {"symbol": "AAPL"},
    ),
    "sec-filings-company-search-name": (
        "sec-filings-company-search/name",
        {"company": "Apple"},
    ),
    "house-trades-by-name": ("house-trades-by-name", {"name": "Pelosi"}),
    "senate-trades-by-name": ("senate-trades-by-name", {"name": "Cruz"}),
    "employee-count": ("employee-count", {"symbol": "AAPL", "limit": 3}),
    "financial-reports-xlsx": (
        "financial-reports-xlsx",
        {"symbol": "AAPL", "year": 2024, "period": "FY"},
    ),
}


# fixture name -> stem of the VCR cassette written beside the JSON fixture, so the
# ``@pytest.mark.record_http`` test of the fetcher replays the same real answer.
CASSETTES: dict[str, str] = {
    "search-cusip": "search_cusip",
    "search-isin": "search_isin",
    "search-exchange-variants": "search_exchange_variants",
    "insider-trading-latest": "insider_trading_latest",
    "insider-trading-reporting-name": "insider_trading_reporting_name",
    "insider-trading-transaction-type": "insider_trading_transaction_types",
    "news-press-releases-latest": "press_releases_latest",
    "news-stock-latest": "stock_news_latest",
    "sec-filings-company-search-cik": "sec_company_search_cik",
    "sec-filings-company-search-symbol": "sec_company_search_symbol",
    "sec-filings-company-search-name": "sec_company_search_name",
    "house-trades-by-name": "house_trades_by_name",
    "senate-trades-by-name": "senate_trades_by_name",
    "employee-count": "employee_count",
    "financial-reports-xlsx": "financial_reports_xlsx",
}
CASSETTE_DIR = (
    REPO / "openbb_platform/providers/fmp_cached/tests/record/http"
    "/test_fmp_cached_fetchers"
)


#: Cassettes not written because they would have carried the key (non-zero exit).
SKIPPED_CASSETTES: list[str] = []


def _load_key() -> str:
    key = os.environ.get("FMP_API_KEY", "")
    if not key:
        try:
            # pylint: disable-next=import-outside-toplevel
            from openbb_core.app.service.user_service import (  # noqa: PLC0415
                UserService,
            )

            creds = UserService().default_user_settings.credentials.model_dump(
                mode="json"
            )
            key = creds.get("fmp_cached_api_key") or creds.get("fmp_api_key") or ""
        except Exception:  # noqa: BLE001
            key = ""
    if len(key) < 16:
        sys.exit("error: no FMP key in FMP_API_KEY or user_settings.json")
    return key


def _get(key: str, path: str, params: dict) -> tuple[int, bytes, str, str]:
    query = urllib.parse.urlencode(params)
    url = f"{REST_BASE}/{path}" + (f"?{query}" if query else "")
    request = urllib.request.Request(url, headers={"apikey": key})  # noqa: S310
    time.sleep(PAUSE_S)
    try:
        with urllib.request.urlopen(request, timeout=120) as resp:  # noqa: S310
            return (
                resp.status,
                resp.read(),
                resp.headers.get("Content-Disposition", ""),
                resp.reason,
            )
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), "", exc.reason


def _scrub(text: str, key: str) -> str:
    text = text.replace(key, "<redacted>")
    return re.sub(r"(?i)(apikey=)[^&\s\"'\\]+", r"\1<redacted>", text)


def _cassette(
    path: str,
    params: dict,
    *,
    status: int,
    raw: bytes,
    disposition: str,
    reason: str,
):
    """Return a VCR (version 1) cassette for one recorded call; the key is masked."""
    query = urllib.parse.urlencode({**params, "apikey": "MOCK_API_KEY"})
    headers = {"content-type": ["application/json; charset=utf-8"]}
    if disposition:
        headers["content-disposition"] = [disposition]
    return {
        "interactions": [
            {
                "request": {
                    "body": "",
                    "headers": {
                        "accept": ["*/*"],
                        "host": ["financialmodelingprep.com"],
                    },
                    "method": "GET",
                    "uri": f"{REST_BASE}/{path}?{query}",
                },
                "response": {
                    "body": {"string": raw},
                    "headers": headers,
                    "status": {"code": status, "message": reason},
                },
            }
        ],
        "version": 1,
    }


def record(name: str, key: str) -> dict:
    """Fetch one spec and return the fixture document (key-free)."""
    path, params = SPECS[name]
    status, raw, disposition, reason = _get(key, path, params)
    if name in CASSETTES:
        # pylint: disable-next=import-outside-toplevel
        import yaml

        stem = CASSETTES[name]
        CASSETTE_DIR.mkdir(parents=True, exist_ok=True)
        target = CASSETTE_DIR / f"test_fmp_cached_{stem}_fetcher_urllib3_v2.yaml"
        text = yaml.safe_dump(
            _cassette(
                path,
                params,
                status=status,
                raw=raw,
                disposition=disposition,
                reason=reason,
            )
        )
        # YAML keeps bodies as base64 (!!binary), so also look in the raw bytes.
        if key not in text and key.encode() not in raw:
            target.write_text(text, encoding="utf-8")
        else:
            SKIPPED_CASSETTES.append(target.name)
            print(f"error: cassette {target.name} carried the key and was not written")
    body: object
    if raw.startswith(b"PK"):  # an XLSX workbook sent as a download
        body = {
            "content_base64": base64.b64encode(raw).decode("ascii"),
            "content_disposition": disposition,
            "size": len(raw),
        }
    else:
        text = raw.decode("utf-8", "replace")
        try:
            body = json.loads(text)
        except ValueError:
            body = _scrub(text, key)[:2000]
    rows_total = len(body) if isinstance(body, list) else None
    truncated = isinstance(body, list) and len(body) > MAX_ROWS
    if truncated:
        body = body[:MAX_ROWS]
    return {
        "path": f"/{path}",
        "params": params,
        "status": status,
        "recorded": dt.date.today().isoformat(),
        "rows_total": rows_total,
        "truncated": truncated,
        "body": body,
    }


def main() -> int:
    """Record the selected specs."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", help="record specs whose name contains this text")
    parser.add_argument("--list", action="store_true", help="list spec names")
    args = parser.parse_args()
    names = [n for n in SPECS if not args.only or args.only in n]
    if args.list:
        print("\n".join(names))
        return 0
    key = _load_key()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    leaked = 0
    for name in names:
        doc = record(name, key)
        text = json.dumps(doc, indent=1, ensure_ascii=False) + "\n"
        if key in text:  # never write a file that carries the key
            leaked += 1
            continue
        (OUT_DIR / f"{name}.json").write_text(text, encoding="utf-8")
        size = doc["rows_total"] if doc["rows_total"] is not None else "-"
        print(
            f"{name}: status={doc['status']} rows={size} truncated={doc['truncated']}"
        )
    if leaked or SKIPPED_CASSETTES:
        print(
            f"error: {leaked} fixture(s) and {len(SKIPPED_CASSETTES)} cassette(s) "
            "contained the key and were not written"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
