"""Asset-class classifier with an owner override map (#1501, AC-10).

Each holding gets a split over :data:`CLASSES` (the profile mix keys) plus
:data:`UNCLASSIFIED`. The first rule that knows the answer wins:

1. the owner's ``asset_class_override`` for the symbol (AC-02 config);
2. the holding map's free-text ``asset_class`` ("US equity", "Bonds"), read on
   whole words only;
3. the ``CASH`` symbol (bank cash and sweep balances, AC-09);
4. the fmp_cached ``etf_info`` asset class ("Equity", "Fixed Income", ...);
5. the fmp_cached ``equity_profile``: a symbol that is neither an ETF nor a
   fund is a single stock, so equity;
6. the fmp_cached ``etf_holdings`` look-through: each constituent that the
   profile shows as a single stock counts as equity; the rest of the weight
   (bonds without a ticker, nested funds, missing data) stays unclassified.
   Weights are percent, or fractions of 1 when they sum to at most 1.5.

Anything else is ``unclassified``. A fund is never assumed to be equity.

``status`` tells why a holding is unclassified: ``unknown`` (the data was read
and says nothing) or ``unavailable`` (no fund data source, or it failed). After
the first failure a :class:`Classifier` (one per request) stops reading fund
data and marks the remaining symbols unavailable.

Fund data is read through :class:`FundData`. :class:`SqlFundData` reads the
fmp_cached tables (``data_json`` rows) read-only through a DB-API factory;
:func:`fund_data_from_env` builds it from ``PM_FMP_CACHE_DATABASE`` (same
``DB_*`` connection settings as the import wizard's MySQL target), or returns
``None`` when it is not configured. Logs carry counts only.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from portfolio_utils.import_wizard.owner_config import ASSET_CLASSES

LOG = logging.getLogger("portfolio_utils.pm")

CLASSES = ASSET_CLASSES  # ("equity", "bonds", "cash", "other")
UNCLASSIFIED = "unclassified"
COLUMNS = (*CLASSES, UNCLASSIFIED)
CASH_SYMBOL = "CASH"
# Constituents read for a look-through (largest weights first).
MAX_LOOK_THROUGH = 1000
# Constituent weights summing to at most this are fractions (1.0 = 100 %).
FRACTION_SUM_MAX = 1.5

_WORD = re.compile(r"[a-z]+")
# Whole words -> class. Multi-word phrases are matched as word sequences.
_PHRASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("fixed", "income"), "bonds"),
    (("money", "market"), "cash"),
    (("real", "estate"), "other"),
    (("equity",), "equity"),
    (("equities",), "equity"),
    (("stock",), "equity"),
    (("stocks",), "equity"),
    (("bond",), "bonds"),
    (("bonds",), "bonds"),
    (("treasury",), "bonds"),
    (("treasuries",), "bonds"),
    (("cash",), "cash"),
    (("reit",), "other"),
    (("reits",), "other"),
    (("commodity",), "other"),
    (("commodities",), "other"),
    (("alternative",), "other"),
    (("alternatives",), "other"),
    (("currency",), "other"),
    (("other",), "other"),
)


def normalize(label: str | None) -> str | None:
    """Map a free-text asset class to one of :data:`CLASSES` (None: unknown).

    Whole words only ("Equitable" is not equity). A label naming two classes
    ("Stocks and bonds") is ambiguous and also None.
    """
    words = _WORD.findall((label or "").lower())
    found = set()
    for phrase, cls in _PHRASES:
        n = len(phrase)
        if any(tuple(words[i : i + n]) == phrase for i in range(len(words))):
            found.add(cls)
            if n > 1:  # "fixed income" must not also read "income"-less words
                words = [w for w in words if w not in phrase]
    return found.pop() if len(found) == 1 else None


@dataclass(frozen=True)
class Classification:
    """A holding's split over classes: ``shares`` are (class, fraction) summing to 1."""

    shares: tuple[tuple[str, float], ...]
    basis: str  # owner, holding_map, cash, etf_info, profile, look_through, none
    status: str = "ok"  # ok | unknown | unavailable (why it is unclassified)


def _whole(cls: str, basis: str) -> Classification:
    return Classification(((cls, 1.0),), basis)


def _none(status: str) -> Classification:
    return Classification(((UNCLASSIFIED, 1.0),), "none", status)


class FundData(Protocol):
    """Read access to fund reference data (the fmp_cached shape)."""

    def etf_info(self, symbol: str) -> dict[str, Any] | None:
        """Return the ETF info record, or None."""

    def profiles(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        """Return profile records by symbol (missing symbols are left out)."""

    def etf_holdings(self, symbol: str) -> list[dict[str, Any]]:
        """Return constituents (``symbol``, ``weight`` in percent), or []."""


def _flag(record: dict[str, Any] | None, *keys: str) -> bool | None:
    for key in keys:
        if record is not None and isinstance(record.get(key), bool):
            return bool(record[key])
    return None


def _is_single_stock(profile: dict[str, Any] | None) -> bool:
    etf = _flag(profile, "isEtf", "is_etf")
    fund = _flag(profile, "isFund", "is_fund")
    return etf is False and not fund


def _weight(row: dict[str, Any]) -> float | None:
    raw = row.get("weight")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if raw > 0 else None


class Classifier:
    """Classify symbols (see the module docstring for the rule order)."""

    def __init__(self, overrides: Mapping[str, str], data: FundData | None) -> None:
        self.overrides = {s.upper(): c for s, c in overrides.items() if c in CLASSES}
        self.data = data
        self._cache: dict[str, Classification] = {}
        # Set on the first fund-data failure: the rest of this request (one
        # Classifier) stays unavailable instead of retrying a dead source.
        self._data_down = False

    def classify(self, symbol: str, mapped_class: str | None = None) -> Classification:
        """Return the classification of ``symbol`` (cached per symbol)."""
        sym = (symbol or "").upper()
        if sym in self.overrides:
            return _whole(self.overrides[sym], "owner")
        mapped = normalize(mapped_class)
        if mapped:
            return _whole(mapped, "holding_map")
        if sym == CASH_SYMBOL:
            return _whole("cash", "cash")
        if sym not in self._cache:
            self._cache[sym] = self._from_data(sym)
        return self._cache[sym]

    def _from_data(self, sym: str) -> Classification:
        if self.data is None or self._data_down:
            return _none("unavailable")
        try:
            info = self.data.etf_info(sym)
            cls = normalize(str((info or {}).get("asset_class") or "")) or normalize(
                str((info or {}).get("assetClass") or "")
            )
            if cls:
                return _whole(cls, "etf_info")
            profile = self.data.profiles([sym]).get(sym)
            if _is_single_stock(profile):
                return _whole("equity", "profile")
            return self._look_through(sym, self.data)
        except Exception as exc:  # pylint: disable=broad-except
            self._data_down = True
            LOG.warning("pm fund data unavailable: %s", type(exc).__name__)
            return _none("unavailable")

    def _look_through(self, sym: str, data: FundData) -> Classification:
        rows = [
            (str(r.get("symbol") or "").upper(), w)
            for r in data.etf_holdings(sym)
            if (w := _weight(r)) is not None
        ]
        if not rows:
            return _none("unknown")
        rows.sort(key=lambda r: -r[1])
        summed = sum(w for _, w in rows)
        # Weights summing to at most 1.5 are fractions of 1, not percent.
        scale = 1.0 if summed <= FRACTION_SUM_MAX else max(100.0, summed)
        top = rows[:MAX_LOOK_THROUGH]
        profiles = data.profiles(sorted({s for s, _ in top if s}))
        equity = sum(w for s, w in top if s and _is_single_stock(profiles.get(s)))
        share = round(equity / scale, 6)
        if share <= 0:
            return _none("unknown")
        if share >= 1:
            return _whole("equity", "look_through")
        return Classification(
            (("equity", share), (UNCLASSIFIED, round(1 - share, 6))), "look_through"
        )


class SqlFundData:
    """Read-only fmp_cached reader (``etf_info``, ``equity_profile``, ``etf_holdings``).

    ``target`` is any object with ``connect()`` and ``cursor(conn)`` taking
    ``%s`` placeholders (the import wizard's ``SqlTarget``).
    """

    def __init__(self, target: Any) -> None:
        self.target = target

    def _query(self, sql: str, params: tuple) -> list[Any]:
        conn = self.target.connect()
        try:
            cur = self.target.cursor(conn)
            cur.execute(sql, params)
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def _load(raw: Any) -> Any:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return None
        return raw

    def etf_info(self, symbol: str) -> dict[str, Any] | None:
        """Return the latest valid ``etf_info`` record for ``symbol``."""
        rows = self._query(
            "SELECT data_json FROM etf_info WHERE symbol = %s AND is_valid = 1 "
            "ORDER BY cached_at DESC LIMIT 1",
            (symbol,),
        )
        got = self._load(rows[0]) if rows else None
        return got if isinstance(got, dict) else None

    def profiles(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        """Return the latest valid ``equity_profile`` record per symbol."""
        out: dict[str, dict[str, Any]] = {}
        for start in range(0, len(symbols), 500):
            chunk = symbols[start : start + 500]
            marks = ", ".join(["%s"] * len(chunk))
            conn = self.target.connect()
            try:
                cur = self.target.cursor(conn)
                cur.execute(
                    "SELECT symbol, data_json FROM equity_profile "  # noqa: S608
                    f"WHERE symbol IN ({marks}) AND is_valid = 1 "  # nosec B608
                    "ORDER BY cached_at",
                    tuple(chunk),
                )
                for sym, raw in cur.fetchall():
                    got = self._load(raw)
                    if isinstance(got, dict):
                        out[str(sym)] = got  # later (newer) rows win
            finally:
                conn.close()
        return out

    def etf_holdings(self, symbol: str) -> list[dict[str, Any]]:
        """Return the valid ``etf_holdings`` constituents of ``symbol``."""
        rows = self._query(
            "SELECT data_json FROM etf_holdings WHERE symbol = %s AND is_valid = 1",
            (symbol,),
        )
        loaded = (self._load(r) for r in rows)
        return [r for r in loaded if isinstance(r, dict)]


def fund_data_from_env() -> FundData | None:
    """Return the fmp_cached reader for ``PM_FMP_CACHE_DATABASE`` (None if unset)."""
    database = os.environ.get("PM_FMP_CACHE_DATABASE", "").strip()
    if not database:
        return None
    # pylint: disable-next=import-outside-toplevel
    from portfolio_utils.import_wizard.publish import mysql_target

    return SqlFundData(mysql_target(database))
