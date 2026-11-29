# ruff: noqa: D101, D102, D103
"""OpenBB commands and the MCP server share stored answers (#1306).

The stored key is the MCP key: the path and the query the *caller* supplied.
A default only FMP itself applies (``page=0``) must not enter the key; a default
we add that changes the answer (``limit=10`` on a feed) must, or a 10-row answer
would be served to an MCP caller who asked for FMP's default page.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from openbb_fmp_cached import fmp_cached_provider
from openbb_fmp_cached.utils import raw_response_store as store

_MCP_DIR = Path(__file__).parents[3] / "extensions" / "fmp_cached_mcp"
_CREDS = {"fmp_cached_api_key": "MOCK_API_KEY"}


@pytest.fixture
def mcp(monkeypatch):
    if not _MCP_DIR.exists():
        pytest.skip("fmp_cached_mcp sources are not part of this checkout")
    monkeypatch.syspath_prepend(str(_MCP_DIR))
    for name in [m for m in sys.modules if m.startswith("openbb_fmp_cached_mcp")]:
        monkeypatch.delitem(sys.modules, name)
    from openbb_fmp_cached_mcp.endpoint_map import PARAM_RENAMES
    from openbb_fmp_cached_mcp.store import request_key
    from openbb_fmp_cached_mcp.upstream import to_rest_params

    def key(path: str, arguments: dict[str, Any]) -> str:
        return request_key(path, to_rest_params(arguments, PARAM_RENAMES))

    return key


class FakeWriter:
    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple]] = []
        self.body = json.dumps([{"symbol": "AAPL", "title": "t"}]).encode()

    def ensure_tables(self) -> None:
        """No tables."""

    def execute(self, sql: str, params: tuple = ()) -> int:
        self.statements.append((sql, params))
        return 1

    def executemany(self, sql: str, rows: list[tuple]) -> int:
        return len(rows)


@pytest.fixture
def stored(monkeypatch):
    writer = FakeWriter()
    monkeypatch.setattr(store, "_WRITER", writer)
    real = httpx.AsyncClient

    class _Client(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(
                lambda request: httpx.Response(200, content=writer.body)
            )
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return writer


async def _key_stored(model: str, params: dict[str, Any], writer: FakeWriter) -> str:
    fetcher = fmp_cached_provider.fetcher_dict[model]
    await fetcher.aextract_data(fetcher.transform_query(params), _CREDS)
    return writer.statements[-1][1][0]


@pytest.mark.asyncio
async def test_8k_without_page_keys_like_mcp(mcp, stored):
    """``page=0`` is FMP's own default: it is sent but not part of the key."""
    window = {"from_date": "2026-11-20", "to_date": "2026-11-21"}
    ours = await _key_stored("SecFilings8K", window, stored)
    assert ours == mcp("/sec-filings-8k", window)


@pytest.mark.asyncio
async def test_8k_with_explicit_page_keys_like_mcp(mcp, stored):
    args = {"from_date": "2026-11-20", "to_date": "2026-11-21", "page": 0, "limit": 3}
    ours = await _key_stored("SecFilings8K", args, stored)
    assert ours == mcp("/sec-filings-8k", args)


@pytest.mark.asyncio
async def test_xlsx_keys_like_mcp(mcp, stored):
    stored.body = b"PK\x03\x04" + b"x" * 10
    args = {"symbol": "AAPL", "year": 2024, "period": "FY"}
    ours = await _key_stored("FinancialReportsXlsx", args, stored)
    assert ours == mcp("/financial-reports-xlsx", args)


@pytest.mark.asyncio
async def test_unset_feed_limit_keys_like_an_mcp_call_without_one(mcp, stored):
    assert await _key_stored("HouseLatest", {}, stored) == mcp("/house-latest", {})
    ours = await _key_stored("HouseLatest", {"limit": 10}, stored)
    assert ours == mcp("/house-latest", {"limit": 10})


@pytest.mark.asyncio
async def test_caller_set_values_key_like_mcp(mcp, stored):
    ours = await _key_stored(
        "SearchName", {"query": "Apple", "limit": 3, "exchange": "NASDAQ"}, stored
    )
    assert ours == mcp(
        "/search-name", {"query": "Apple", "limit": 3, "exchange": "NASDAQ"}
    )


@pytest.mark.asyncio
async def test_xlsx_period_stays_in_the_key_because_fmp_requires_it(mcp, stored):
    """Recorded 2026-11-28: without ``period`` FMP answers 400, so FY is not a
    server default. It is sent, and the MCP server always has it too."""
    stored.body = b"PK\x03\x04" + b"x" * 10
    ours = await _key_stored(
        "FinancialReportsXlsx", {"symbol": "AAPL", "year": 2024}, stored
    )
    assert ours == mcp(
        "/financial-reports-xlsx", {"symbol": "AAPL", "year": 2024, "period": "FY"}
    )
