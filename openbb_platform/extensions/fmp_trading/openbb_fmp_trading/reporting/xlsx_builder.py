"""Excel workbook builder (P5.2).

Reuse posture (NG3): call ``openbb_techtrade.reporting.excel_export.export()``
for the 6-sheet base workbook (Recommendations, Levels, Reasoning, Orders,
Fills, Summary — techtrade's contract). Then open the file with openpyxl
and append 3 intraday-specific sheets (Fills, Vetoes, PerSymbolPnL —
where "Fills" is the fmp_trading name; techtrade already has a Fills
sheet in the base workbook, so ours is named ``IntradayFills`` to
avoid collision).

DO NOT reimplement techtrade internals. If the export signature changes,
we adapt the _call_techtrade_export adapter here; if SHEET_SPEC changes,
we accept whatever techtrade produces and lay our sheets on top.

Money precision (review finding #3, P2): PerSymbolPnL accumulates in
``Decimal``, not float. Excel cell value is the ``Decimal`` string
representation so 0.1 + 0.2 renders as "0.30", not "0.30000000000000004".

Contract adaptation note: techtrade's ``export()`` takes ``plans:
list[TradePlan]`` from the SIGNAL pipeline (not from journal FillEvents).
In P5.2 shipping we hand it an empty ``plans=[]`` — that produces a
header-only base workbook per techtrade's own docstring. The intraday
data lives in our appended sheets. Follow-up: when a journal-to-
TradePlan adapter exists, populate ``plans`` from FillEvents so the
Recommendations/Orders/Fills sheets show real data too.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

# pylint: disable=import-outside-toplevel,unused-argument,unused-import
logger = logging.getLogger(__name__)


class XLSXUnavailable(Exception):
    """openbb-techtrade not importable — install it (already a required
    dep but transitive imports can be broken).
    """


def build_workbook(
    session_id: str,
    events: list[Any],
    metrics,
    output_path: Path,
    engine: str = "openpyxl",
    *,
    alerts_path: Path | None = None,
) -> Path:
    """Build the 6+6 sheet end-of-day workbook. See design-spec §4.3.

    ``alerts_path`` overrides the alerts store read for the AlertLog sheet
    (default: the CLI's ``alerts.json`` state file).
    """
    try:
        from openbb_techtrade.reporting import excel_export  # noqa: F401
    except ImportError as exc:
        raise XLSXUnavailable(
            "openbb-techtrade required for XLSX report; install it"
        ) from exc

    from openpyxl import load_workbook

    output_path = Path(output_path)
    # Step 1: techtrade produces the base 6-sheet workbook.
    _call_techtrade_export(session_id, events, metrics, output_path, engine=engine)

    # Step 2: open + append 3 intraday sheets.
    #
    # `load_workbook(path)` validates the file extension (openpyxl rejects
    # anything that isn't .xlsx / .xlsm / .xltx / .xltm). When the caller
    # is `report.py`, it writes to a `<name>.xlsx.<rand>.tmp` file first
    # then does an atomic rename — so the path we receive here has a `.tmp`
    # extension and load_workbook refuses it. Load via BytesIO to bypass
    # the extension check (the file content is still a valid xlsx zip).
    with open(output_path, "rb") as f:
        _wb_bytes = f.read()
    from io import BytesIO

    wb = load_workbook(BytesIO(_wb_bytes))
    _append_intraday_fills_sheet(wb, events)
    _append_vetoes_sheet(wb, events)
    _append_per_symbol_pnl_sheet(wb, events)
    _append_tick_summary_sheet(wb, events)
    _append_alert_log_sheet(wb, events, alerts_path)
    _append_position_ledger_sheet(wb, events)
    wb.save(output_path)
    return output_path


def _call_techtrade_export(
    session_id: str,
    events: list[Any],
    metrics,
    output_path: Path,
    engine: str,
) -> None:
    """Adapter: invoke openbb_techtrade.reporting.excel_export.export().

    Signature verified against the shipped code at
    openbb_platform/extensions/techtrade/openbb_techtrade/reporting/
    excel_export.py:29.

      export(
        plans: list[TradePlan],
        *,
        config: ExportConfig | None = None,
        context: dict[str, Any] | None = None,
      ) -> str  # returns path

    ``TradePlan`` comes from the signal pipeline; a journal-driven report
    doesn't have TradePlan objects readily available (they'd need to be
    reconstructed from OrderEvent + FillEvent payloads). For P5.2
    shipping we pass ``plans=[]`` which produces a header-only base
    workbook — the intraday data lives in our appended sheets.

    A future follow-up bead can build a journal-to-TradePlan reconstructor
    and populate the base sheets too. Filed as `P5-followup-2`.
    """
    from openbb_techtrade.models import ExportConfig
    from openbb_techtrade.reporting import excel_export

    try:
        cfg = ExportConfig(path=str(output_path), engine=engine)
        excel_export.export(
            plans=[],
            config=cfg,
            context={
                "session_id": session_id,
                "session_events_count": len(events),
            },
        )
    except TypeError as exc:
        # techtrade's signature diverged from what we adapted for.
        # Do NOT ship a placeholder workbook (review finding #1) — fail loud.
        raise XLSXUnavailable(
            f"openbb-techtrade excel_export.export() signature has diverged "
            f"from P5.2's adapter (got: {exc}). Update _call_techtrade_export "
            f"to match; do NOT ship a placeholder workbook."
        ) from exc


def _append_intraday_fills_sheet(wb, events):
    """Build the intraday fills sheet from journal FillEvent payloads.

    Named ``IntradayFills`` to avoid colliding with techtrade's own
    ``Fills`` sheet in the base workbook. The base sheet holds
    signal-pipeline fills; this one holds journal-recorded intraday
    execution fills.
    """
    ws = wb.create_sheet("IntradayFills")
    ws.append(["ts", "symbol", "side", "qty", "fill_price", "commission", "slippage"])
    for e in events:
        if getattr(e, "event_type", None) == "fill":
            p = getattr(e, "payload", {}) or {}
            _append_safe(
                ws,
                [
                    str(getattr(e, "ts", "")),
                    p.get("symbol", ""),
                    p.get("side", ""),
                    p.get("qty", ""),
                    p.get("fill_price", ""),
                    p.get("commission", ""),
                    p.get("slippage", ""),
                ],
            )


def _append_vetoes_sheet(wb, events):
    """Vetoes sheet from journal VetoEvent payloads."""
    ws = wb.create_sheet("Vetoes")
    ws.append(["ts", "symbol", "reason_code", "gate", "plan"])
    for e in events:
        if getattr(e, "event_type", None) == "veto":
            p = getattr(e, "payload", {}) or {}
            _append_safe(
                ws,
                [
                    str(getattr(e, "ts", "")),
                    p.get("symbol", ""),
                    p.get("reason_code", ""),
                    p.get("gate", ""),
                    str(p.get("plan", "")),
                ],
            )


def _append_per_symbol_pnl_sheet(wb, events):
    """PerSymbolPnL — accumulate in Decimal, not float (review finding #3).

    The operator reads THIS sheet to judge which names worked today.
    Float accumulation across a day of fills silently drifts. Decimal
    preserves precision end-to-end (P2 constraint).
    """
    ws = wb.create_sheet("PerSymbolPnL")
    ws.append(["symbol", "realized_pnl", "fill_count"])
    per_symbol: dict[str, dict] = defaultdict(lambda: {"pnl": Decimal("0"), "fills": 0})
    for e in events:
        if getattr(e, "event_type", None) == "fill":
            p = getattr(e, "payload", {}) or {}
            sym = p.get("symbol", "")
            per_symbol[sym]["fills"] += 1
            rp = p.get("realized_pnl")
            if rp is not None:
                with contextlib.suppress(TypeError, ValueError):
                    per_symbol[sym]["pnl"] += Decimal(str(rp))
    for sym, data in sorted(per_symbol.items()):
        # Decimal is a native openpyxl numeric type: written as a NUMBER
        # cell with its exact decimal text (no float coercion).
        _append_safe(ws, [sym, data["pnl"], data["fills"]])


def _safe_cell(value: Any) -> Any:
    """Neutralise spreadsheet formula injection in string cells.

    Numbers (int/float/Decimal) pass through untouched so they stay numeric
    cells. Only genuine strings starting with ``=``, ``+``, ``-`` or ``@``
    that do not parse as a number get a leading apostrophe.
    """
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        try:
            Decimal(value)
        except (ArithmeticError, ValueError):
            return "'" + value
    return value


def _append_safe(ws, row: list) -> None:
    """``ws.append`` with every string cell passed through ``_safe_cell``."""
    ws.append([_safe_cell(v) for v in row])


def _num(value: Any) -> Any:
    """Decimal when ``value`` parses as a number, else the value unchanged."""
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError):
        return value


def _warn_empty(sheet: str, why: str) -> None:
    """Loud signal that a sheet has headers only (never fail silently)."""
    logger.warning("xlsx: %s sheet is empty (%s); header row only", sheet, why)


def _append_tick_summary_sheet(wb, events):
    """TickSummary: one row per journaled tick (loop cadence + mode)."""
    ws = wb.create_sheet("TickSummary")
    ws.append(["ts", "watchlist_size", "quotes_fetched", "mode"])
    rows = 0
    for e in events:
        if getattr(e, "event_type", None) == "tick":
            p = getattr(e, "payload", {}) or {}
            _append_safe(
                ws,
                [
                    str(getattr(e, "ts", "")),
                    p.get("watchlist_size", ""),
                    p.get("quotes_fetched", ""),
                    p.get("mode", ""),
                ],
            )
            rows += 1
    if not rows:
        _warn_empty("TickSummary", "no tick events in the journal")


def _alert_spec_text(spec: dict) -> str:
    """Human-readable rule text for a persisted alert spec."""
    kind = spec.get("kind", "")
    if kind == "price_threshold":
        return f"price crosses {spec.get('crosses', '')} {spec.get('price', '')}"
    if kind == "percent_change":
        return (
            f"|change| >= {spec.get('threshold_pct', '')}% ({spec.get('window', '')})"
        )
    if kind == "volume_spike":
        return f"volume >= {spec.get('ratio_vs_avg', '')}x avg"
    return str(kind)


def _load_registered_alerts(alerts_path: Path | None) -> list[dict]:
    """Read the alerts store (alerts.json); missing/corrupt -> [] + warning."""
    from openbb_fmp_trading.cli.alert_cmd import state_file

    path = Path(alerts_path) if alerts_path else state_file()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("xlsx: cannot read alerts store %s (%s)", path, exc)
        return []
    if not isinstance(data, list):
        logger.warning("xlsx: alerts store %s is not a JSON list", path)
        return []
    return [a for a in data if isinstance(a, dict)]


def _append_alert_log_sheet(wb, events, alerts_path=None):
    """AlertLog: alerts fired in the journal + registered alerts in the store.

    Journal-fired rows (status ``fired``, from AlertFiredEvents) and
    registered alert rules (status ``active``/``inactive``, from the
    alerts store) are intentionally listed separately: a rule can be
    registered without having fired, and a fired event may reference a
    rule that has since been removed. They are not de-duplicated.
    """
    ws = wb.create_sheet("AlertLog")
    ws.append(["ts", "alert_id", "symbol", "condition", "status", "fired_count"])
    rows = 0
    for e in events:
        if getattr(e, "event_type", None) == "alert":
            p = getattr(e, "payload", {}) or {}
            _append_safe(
                ws,
                [
                    str(getattr(e, "ts", "")),
                    p.get("alert_id", ""),
                    p.get("symbol", ""),
                    p.get("condition", ""),
                    "fired",
                    "",
                ],
            )
            rows += 1
    for a in _load_registered_alerts(alerts_path):
        spec = a.get("spec") or {}
        _append_safe(
            ws,
            [
                str(a.get("created_at", "")),
                a.get("id", ""),
                spec.get("symbol", ""),
                _alert_spec_text(spec),
                "active" if a.get("is_active", True) else "inactive",
                a.get("fired_count", 0),
            ],
        )
        rows += 1
    if not rows:
        _warn_empty("AlertLog", "no fired alerts and no alerts in the store")


_BUY_SIDES = frozenset({"buy", "buy_to_cover"})
_SELL_SIDES = frozenset({"sell", "sell_short"})


def _position_ledger_fills(events) -> list[tuple[Any, int, dict]]:
    """Fill events joined to their order by ``order_ref`` and sorted.

    The session's FillEvent payload may lack ``symbol``/``side`` (older
    journals); those are resolved from the OrderEvent sharing the same
    non-empty ``order_ref``. Sorted by fill timestamp, journal sequence
    (position in ``events``) as the tiebreak.
    """
    # refs like "SYM:entry" repeat across a session, so each fill joins the
    # most recent PRECEDING order with that ref (journal order), not the last.
    orders: dict[str, dict] = {}
    joined: list[tuple[Any, int, dict]] = []
    for seq, e in enumerate(events):
        kind = getattr(e, "event_type", None)
        p = getattr(e, "payload", {}) or {}
        if kind == "order" and p.get("order_ref"):
            orders[str(p["order_ref"])] = p
        elif kind == "fill":
            fp = dict(p)
            order = orders.get(str(fp.get("order_ref") or ""), {})
            for key in ("symbol", "side"):
                if not fp.get(key) and order.get(key):
                    fp[key] = order[key]
            joined.append((getattr(e, "ts", None), seq, fp))
    joined.sort(key=lambda t: (str(t[0]), t[1]))
    return joined


def _append_position_ledger_sheet(wb, events):
    """PositionLedger: running paper position per fill (Decimal, string cells).

    ``avg_cost`` is the volume-weighted fill price and EXCLUDES fees;
    commission is shown in its own column. Fills whose side cannot be
    resolved (neither on the fill nor on its order) are skipped with a
    WARNING rather than assumed to be buys.
    """
    ws = wb.create_sheet("PositionLedger")
    ws.append(
        [
            "ts",
            "symbol",
            "side",
            "qty",
            "fill_price",
            "position_qty",
            "avg_cost",
            "commission",
        ]
    )
    state: dict[str, tuple[Decimal, Decimal]] = {}
    rows = 0
    for ts, _seq, p in _position_ledger_fills(events):
        sym = str(p.get("symbol") or "")
        side = str(p.get("side") or "").lower()
        if side not in _BUY_SIDES and side not in _SELL_SIDES:
            logger.warning(
                "xlsx: PositionLedger skipped fill for %r: unknown side %r",
                sym,
                side,
            )
            continue
        try:
            qty = Decimal(str(p.get("qty", p.get("fill_qty"))))
            price = Decimal(str(p.get("fill_price", p.get("price"))))
        except (ArithmeticError, TypeError, ValueError):
            logger.warning("xlsx: PositionLedger skipped unparsable fill for %r", sym)
            continue
        signed = -abs(qty) if side in _SELL_SIDES else abs(qty)
        held, cost = state.get(sym, (Decimal("0"), Decimal("0")))
        new = held + signed
        if new == 0:
            cost = Decimal("0")
        elif held == 0 or (held > 0) != (signed > 0) and (new > 0) != (held > 0):
            cost = price  # opened or flipped through zero
        elif (held > 0) == (signed > 0):
            cost = (abs(held) * cost + abs(signed) * price) / abs(new)
        state[sym] = (new, cost)
        _append_safe(
            ws,
            [
                str(ts or ""),
                sym,
                side,
                qty,
                price,
                new,
                cost,
                _num(p.get("commission", "")),
            ],
        )
        rows += 1
    if not rows:
        _warn_empty("PositionLedger", "no parsable fill events")


__all__ = ["XLSXUnavailable", "build_workbook"]
