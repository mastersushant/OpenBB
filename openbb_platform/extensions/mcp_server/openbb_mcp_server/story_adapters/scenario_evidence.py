"""Scenario versus do-nothing evidence for what-if, Brinson and baskets (#1351).

``POST /api/v1/story/analytics/scenario_evidence`` is the notebook-free form
of the portfolio what-if / attribution chapter (``portfolio/05``) and the
analyst-basket chapter (``portfolio/08``). For each section it runs the
existing engines twice, once for the do-nothing baseline (current holdings,
no trades) and once for the scenario, and returns the comparison:

- ``whatif``: ``trade_preview.whatif_weight_diff`` with no trades and with
  the trades (weights, HHI, effective-N).
- ``attribution``: ``brinson.oracle.brinson_reference`` of the baseline and
  scenario portfolios against one explicit benchmark. Group weights are the
  sum of the engine's symbol weights, group returns their weight-weighted
  mean of the caller's symbol returns. Groups come from ``holdings``: a
  trade buying a new symbol needs a 0-weight holding with its group,
  otherwise attribution is blocked with ``fixture_gap`` ``group:<symbol>``.
  A benchmark group the portfolio does not hold follows the standard
  Brinson-Fachler convention (``w_p = 0``, ``r_p = r_b``: no selection or
  interaction, allocation computed) and is reported as a non-blocking
  ``zero_weight_group`` note.
- ``analyst_basket``: ``basket_lookthrough.concentration`` of the current
  holdings and of the analyst basket.

Every section records its sources (mode, provider, as-of and, for a
simulation source, the #1358 backend selection). A fixture gap or a
provenance mismatch blocks that section with closed-vocabulary codes and no
values; the other sections are still computed (``status`` ``partial``).
Holdings, basket and benchmark weights must be unique and sum to 1; nothing
is filled, renormalized or invented. Pure computation: no provider
calls, no files.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Annotated, Any, Literal, get_args

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, status
from openbb_core.app.service.auth_service import AuthService
from openbb_portfolio_intel.analytics.basket_lookthrough import concentration
from openbb_portfolio_intel.analytics.brinson.oracle import brinson_reference
from openbb_portfolio_intel.analytics.trade_preview import whatif_weight_diff
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from openbb_mcp_server.story_adapters._fields import (
    _FINITE,
    _PRICE,
    _SYMBOL,
    _WEIGHT,
    Trade,
    _json_safe,
)

logger = logging.getLogger(__name__)

__all__ = ["APPROVED_PROVIDERS", "BLOCK_CODES", "NOTE_CODES", "build_router"]

MAX_ROWS = 200
MAX_TRADES = 100
MAX_SOURCES = 50
BlockCode = Literal[
    "fixture_gap",
    "provider_mismatch",
    "mixed_modes",
    "mismatched_as_of",
    "as_of_unknown",
    "backend_selection_missing",
    "backend_not_qualified",
    "upstream_blocked",
]
BLOCK_CODES: tuple[str, ...] = get_args(BlockCode)
# Notes never block and never carry values.
NoteCode = Literal["zero_weight_group"]
NOTE_CODES: tuple[str, ...] = get_args(NoteCode)
# Holdings, basket and benchmark weights must sum to 1 within float error.
_WEIGHT_SUM_ATOL = 1e-9
Mode = Literal["synthetic", "fixture", "live"]
SectionName = Literal["whatif", "attribution", "analyst_basket"]
_SECTIONS: tuple[SectionName, ...] = get_args(SectionName)
# Providers a source may name in each mode; never yfinance (CLAUDE.md).
APPROVED_PROVIDERS: dict[str, tuple[str, ...]] = {
    "synthetic": ("synthetic",),
    "fixture": ("fixture",),
    "live": ("fmp_cached", "sec"),
}
# No simulation capability is qualified for Nautilus yet (#1358).
_QUALIFIED_BACKENDS = ("legacy",)
_NAME = Annotated[str, Field(min_length=1, max_length=100)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BackendSelectionRecord(_Strict):
    """The #1358 ``BackendSelection`` recorded on a simulation result."""

    backend: Literal["legacy", "nautilus"]
    source: Literal["param", "config", "default"]
    consumer: _NAME
    capability: _NAME
    policy_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    rollback: bool = False


class Source(_Strict):
    """Where one section's input came from."""

    section: SectionName
    source: _NAME
    kind: Literal["market", "reference", "simulation"] = "market"
    mode: Mode
    provider: Annotated[str, Field(min_length=1, max_length=50)]
    as_of: date | None = None
    backend_selection: BackendSelectionRecord | None = None


class Holding(_Strict):
    """One current position (the do-nothing portfolio)."""

    symbol: _SYMBOL
    weight: _WEIGHT
    group: _NAME | None = None


class SymbolReturn(_Strict):
    """One symbol's return over the attribution period."""

    symbol: _SYMBOL
    period_return: _FINITE


class BenchmarkGroup(_Strict):
    """One benchmark group: weight and return."""

    group: _NAME
    weight: _WEIGHT
    period_return: _FINITE


class Benchmark(_Strict):
    """An explicit benchmark; its weights must sum to 1."""

    name: _NAME
    groups: list[BenchmarkGroup] = Field(min_length=1, max_length=MAX_ROWS)


class BasketWeight(_Strict):
    """One analyst-basket position."""

    symbol: _SYMBOL
    weight: _WEIGHT


class ScenarioEvidenceRequest(_Strict):
    """Holdings, the scenario's trades, benchmark, basket and sources."""

    as_of: date
    mode: Mode
    holdings: Annotated[list[Holding], Field(min_length=1, max_length=MAX_ROWS)]
    prices: dict[_SYMBOL, _PRICE] = Field(default_factory=dict, max_length=MAX_ROWS)
    trades: list[Trade] = Field(default_factory=list, max_length=MAX_TRADES)
    account_size: Annotated[
        float, BeforeValidator(_json_safe), Field(gt=0, le=1e12, allow_inf_nan=False)
    ] = 100_000.0
    symbol_returns: list[SymbolReturn] = Field(
        default_factory=list, max_length=MAX_ROWS
    )
    benchmark: Benchmark | None = None
    analyst_basket: list[BasketWeight] = Field(
        default_factory=list, max_length=MAX_ROWS
    )
    kill_shot_drop: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] = 0.20
    sources: list[Source] = Field(default_factory=list, max_length=MAX_SOURCES)


class Block(BaseModel):
    """Why a section has no values."""

    code: BlockCode
    subject: str


class Note(BaseModel):
    """A non-blocking remark about how a section was computed."""

    code: NoteCode
    subject: str


class SectionEvidence(BaseModel):
    """One section's status, provenance, blocks and notes."""

    section: SectionName
    status: Literal["ok", "blocked"]
    sources: list[Source]
    blocks: list[Block]
    notes: list[Note] = Field(default_factory=list)
    verdict: str | None = None
    benchmark: str | None = None


class Comparison(BaseModel):
    """One metric: do-nothing baseline, scenario and scenario minus baseline."""

    section: SectionName
    metric: str
    baseline: float | None
    scenario: float | None
    delta: float | None


class ScenarioEvidenceResponse(BaseModel):
    """Per-section evidence; comparisons exist only for unblocked sections."""

    as_of: date
    mode: Mode
    status: Literal["complete", "partial", "blocked"]
    sections: list[SectionEvidence]
    comparisons: list[Comparison]
    blocks: list[Block]
    notes: list[Note] = Field(default_factory=list)


def _duplicates(names: list[str]) -> list[str]:
    return sorted({n for n in names if names.count(n) > 1})


def _weights_ok(rows: list[tuple[str, float]]) -> bool:
    """Return whether the names are unique and the weights sum to 1."""
    total = sum(weight for _, weight in rows)
    unique = not _duplicates([name for name, _ in rows])
    return unique and abs(total - 1.0) <= _WEIGHT_SUM_ATOL


def _provenance_blocks(
    request: ScenarioEvidenceRequest, sources: list[Source]
) -> list[Block]:
    """Blocks for missing or mismatched provenance of one section."""
    if not sources:
        return [Block(code="fixture_gap", subject="sources")]
    blocks: list[Block] = []
    approved = APPROVED_PROVIDERS[request.mode]
    for src in sources:
        if src.mode != request.mode:
            blocks.append(Block(code="mixed_modes", subject=src.source))
        if src.provider not in approved:
            blocks.append(
                Block(code="provider_mismatch", subject=f"{src.source}:{src.provider}")
            )
        if src.as_of is None:
            blocks.append(Block(code="as_of_unknown", subject=src.source))
        elif src.as_of != request.as_of:
            blocks.append(Block(code="mismatched_as_of", subject=src.source))
        if src.kind == "simulation":
            selection = src.backend_selection
            if selection is None:
                blocks.append(
                    Block(code="backend_selection_missing", subject=src.source)
                )
            elif selection.backend not in _QUALIFIED_BACKENDS:
                blocks.append(
                    Block(
                        code="backend_not_qualified",
                        subject=f"{src.source}:{selection.backend}",
                    )
                )
    return blocks


def _rows(
    section: SectionName, metrics: list[tuple[str, float | None, float | None]]
) -> list[Comparison]:
    return [
        Comparison(
            section=section,
            metric=name,
            baseline=base,
            scenario=scen,
            delta=None if base is None or scen is None else scen - base,
        )
        for name, base, scen in metrics
    ]


def _unprocessable(exc: ValueError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))


def _whatif(
    request: ScenarioEvidenceRequest,
    baseline: dict[str, float],
    blocks: list[Block],
) -> tuple[Any, Any, list[Comparison]]:
    """Do-nothing and scenario weight diffs, or ``None`` when blocked."""
    needed = [h.symbol for h in request.holdings] + [t.symbol for t in request.trades]
    for symbol in sorted(set(needed)):
        if symbol not in request.prices:
            blocks.append(Block(code="fixture_gap", subject=f"price:{symbol}"))
    if blocks:
        return None, None, []
    basket = [{"symbol": s, "weight": w} for s, w in baseline.items()]
    trades = [t.model_dump() for t in request.trades]
    try:
        base = whatif_weight_diff(
            basket, request.prices, [], account_size=request.account_size
        )
        scen = whatif_weight_diff(
            basket, request.prices, trades, account_size=request.account_size
        )
    except ValueError as exc:
        raise _unprocessable(exc) from exc
    symbols = sorted(set(base.weights_after) | set(scen.weights_after))
    metrics: list[tuple[str, float | None, float | None]] = [
        ("hhi", base.hhi_after, scen.hhi_after),
        ("effective_n", base.effective_n_after, scen.effective_n_after),
    ]
    metrics += [
        (
            f"weight:{s}",
            base.weights_after.get(s, 0.0),
            scen.weights_after.get(s, 0.0),
        )
        for s in symbols
    ]
    return base, scen, _rows("whatif", metrics)


def _group_frame(
    weights: dict[str, float],
    groups: dict[str, str],
    returns: dict[str, float],
    benchmark: Benchmark,
) -> tuple[pd.DataFrame, list[str]]:
    """Brinson input: per-group weight sums and weight-weighted returns.

    A benchmark group with no portfolio weight gets ``w_p = 0`` and
    ``r_p = r_b`` (standard Brinson-Fachler: its selection and interaction
    are 0, its allocation is computed); those groups are returned so the
    caller can note them.
    """
    w_p: dict[str, float] = {}
    r_sum: dict[str, float] = {}
    for symbol, weight in weights.items():
        group = groups[symbol]
        w_p[group] = w_p.get(group, 0.0) + weight
        r_sum[group] = r_sum.get(group, 0.0) + weight * returns[symbol]
    rows = []
    zero_weight: list[str] = []
    for g in benchmark.groups:
        held = w_p.get(g.group, 0.0)
        if held > 0:
            r_p = r_sum[g.group] / held
        else:
            r_p = g.period_return
            zero_weight.append(g.group)
        rows.append({"w_p": held, "w_b": g.weight, "r_p": r_p, "r_b": g.period_return})
    return pd.DataFrame(rows), zero_weight


def _held_groups(weights: dict[str, float], groups: dict[str, str]) -> set[str]:
    return {groups[s] for s, w in weights.items() if w > 0 and s in groups}


def _attribution(
    request: ScenarioEvidenceRequest,
    whatif: tuple[Any, Any],
    blocks: list[Block],
    notes: list[Note],
) -> list[Comparison]:
    """Brinson effects of the baseline and scenario portfolios."""
    base, scen = whatif
    groups = {h.symbol: h.group for h in request.holdings if h.group is not None}
    returns = {r.symbol: r.period_return for r in request.symbol_returns}
    benchmark = request.benchmark
    duplicated_returns = _duplicates([r.symbol for r in request.symbol_returns])
    if benchmark is None:
        blocks.append(Block(code="fixture_gap", subject="benchmark"))
    else:
        bench_rows = [(g.group, g.weight) for g in benchmark.groups]
        if _duplicates([group for group, _ in bench_rows]):
            blocks.append(Block(code="fixture_gap", subject="benchmark_groups"))
        elif not _weights_ok(bench_rows):
            blocks.append(Block(code="fixture_gap", subject="benchmark_weights"))
    symbols = {h.symbol for h in request.holdings} | {t.symbol for t in request.trades}
    for symbol in sorted(symbols | set(duplicated_returns)):
        if symbol in symbols and symbol not in groups:
            blocks.append(Block(code="fixture_gap", subject=f"group:{symbol}"))
        if symbol not in returns or symbol in duplicated_returns:
            blocks.append(Block(code="fixture_gap", subject=f"return:{symbol}"))
    if base is None:
        blocks.append(Block(code="upstream_blocked", subject="whatif"))
    if blocks or benchmark is None:
        return []
    bench_groups = {g.group for g in benchmark.groups}
    held: dict[str, dict[str, float]] = {}
    unbenchmarked: set[str] = set()
    for label, weights in (
        ("baseline", base.weights_after),
        ("scenario", scen.weights_after),
    ):
        held[label] = {s: w for s, w in weights.items() if w > 0}
        if not held[label]:
            blocks.append(Block(code="fixture_gap", subject=f"{label}_portfolio"))
        unbenchmarked |= _held_groups(weights, groups) - bench_groups
    # A held group the benchmark lacks has no benchmark weight or return.
    blocks.extend(
        Block(code="fixture_gap", subject=f"benchmark_group:{group}")
        for group in sorted(unbenchmarked)
    )
    if blocks:
        return []
    effects: dict[str, dict[str, float]] = {}
    try:
        for label, weights in held.items():
            frame, zero_weight = _group_frame(weights, groups, returns, benchmark)
            effects[label] = brinson_reference(frame).as_dict()
            notes.extend(
                Note(code="zero_weight_group", subject=f"{label}_group:{group}")
                for group in zero_weight
            )
    except ValueError as exc:
        raise _unprocessable(exc) from exc
    effects_base, effects_scen = effects["baseline"], effects["scenario"]
    metrics: list[tuple[str, float | None, float | None]] = [
        (name, effects_base[name], effects_scen[name])
        for name in ("active_return", "allocation", "selection", "interaction")
    ]
    return _rows("attribution", metrics)


def _analyst_basket(
    request: ScenarioEvidenceRequest,
    baseline: dict[str, float],
    blocks: list[Block],
) -> list[Comparison]:
    """Concentration of the current holdings and of the analyst basket."""
    if not request.analyst_basket:
        blocks.append(Block(code="fixture_gap", subject="analyst_basket"))
    elif not _weights_ok([(b.symbol, b.weight) for b in request.analyst_basket]):
        blocks.append(Block(code="fixture_gap", subject="basket_weights"))
    if blocks:
        return []
    drop = request.kill_shot_drop
    base = concentration(baseline, kill_shot_drop=drop)
    scen = concentration(
        {b.symbol: b.weight for b in request.analyst_basket}, kill_shot_drop=drop
    )
    metrics: list[tuple[str, float | None, float | None]] = [
        (name, getattr(base, name), getattr(scen, name))
        for name in ("hhi", "effective_n", "top1", "top5", "kill_shot")
    ]
    return _rows("analyst_basket", metrics)


def scenario_evidence(request: ScenarioEvidenceRequest) -> ScenarioEvidenceResponse:
    """Compute every section; blocked sections carry codes, not values."""
    by_section = {
        name: [s for s in request.sources if s.section == name] for name in _SECTIONS
    }
    blocks = {name: _provenance_blocks(request, by_section[name]) for name in _SECTIONS}
    notes: dict[str, list[Note]] = {name: [] for name in _SECTIONS}
    # One do-nothing baseline for what-if and analyst basket; both sections
    # block (never renormalize) when the holdings are not a valid portfolio.
    baseline = {h.symbol: h.weight for h in request.holdings}
    if not _weights_ok([(h.symbol, h.weight) for h in request.holdings]):
        for name in ("whatif", "analyst_basket"):
            blocks[name].append(Block(code="fixture_gap", subject="holdings_weights"))
    base, scen, whatif_rows = _whatif(request, baseline, blocks["whatif"])
    comparisons = whatif_rows
    comparisons += _attribution(
        request, (base, scen), blocks["attribution"], notes["attribution"]
    )
    comparisons += _analyst_basket(request, baseline, blocks["analyst_basket"])
    sections = [
        SectionEvidence(
            section=name,
            status="blocked" if blocks[name] else "ok",
            sources=by_section[name],
            blocks=blocks[name],
            notes=notes[name],
            verdict=scen.verdict if name == "whatif" and scen is not None else None,
            benchmark=(
                request.benchmark.name
                if name == "attribution" and request.benchmark is not None
                else None
            ),
        )
        for name in _SECTIONS
    ]
    blocked = [s.section for s in sections if s.status == "blocked"]
    if blocked:
        # Codes and counts only: subjects can name tickers.
        counts: dict[str, int] = {}
        for name in blocked:
            for b in blocks[name]:
                counts[b.code] = counts.get(b.code, 0) + 1
        logger.warning(
            "scenario evidence blocked %d of %d sections: %s",
            len(blocked),
            len(sections),
            ", ".join(f"{code}={n}" for code, n in sorted(counts.items())),
        )
    overall: Literal["complete", "partial", "blocked"] = (
        "complete"
        if not blocked
        else "blocked" if len(blocked) == len(sections) else "partial"
    )
    return ScenarioEvidenceResponse(
        as_of=request.as_of,
        mode=request.mode,
        status=overall,
        sections=sections,
        comparisons=comparisons,
        blocks=[b for name in _SECTIONS for b in blocks[name]],
        notes=[n for name in _SECTIONS for n in notes[name]],
    )


def build_router() -> APIRouter:
    """Return the scenario evidence route."""
    router = APIRouter(prefix="/api/v1/story/analytics", tags=["story"])

    @router.post(
        "/scenario_evidence",
        operation_id="story_scenario_evidence",
        dependencies=[Depends(AuthService().auth_hook)],
        openapi_extra={"mcp_config": {"name": "story_scenario_evidence"}},
    )
    def story_scenario_evidence(
        request: ScenarioEvidenceRequest,
    ) -> ScenarioEvidenceResponse:
        """Compare a what-if scenario and an analyst basket with doing nothing.

        Sections ``whatif`` (weights, HHI), ``attribution`` (Brinson-Fachler
        against the explicit benchmark) and ``analyst_basket``
        (concentration). Each comparison has the do-nothing baseline, the
        scenario and the delta. A section with a fixture gap or a provider,
        mode, as-of or backend mismatch is ``blocked`` with codes and no
        values; status is then ``partial`` (or ``blocked`` if all are).
        Groups come from ``holdings``: a trade buying a new symbol needs a
        0-weight holding with its group, otherwise ``fixture_gap group:X``.
        """
        return scenario_evidence(request)

    return router
