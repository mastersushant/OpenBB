"""Owner configuration: versioned schema, strict validator and importers (#1493).

The owner describes the household's investment set-up once, in YAML (and
optionally CSV for the account register and the holding map). Each accepted
upload becomes a new immutable configuration VERSION (``config_store``); the
Portfolio Manager readouts (``config_widgets``) show the version in force at
the header's as-of date.

Schema version 1 (``SCHEMA_VERSION``). Every item is stored as
``(kind, key, schema_version, payload)`` where ``kind`` is one of
:data:`KINDS` and ``payload`` is validated against ``KIND_SCHEMAS[kind]``, a
JSON-Schema subset (type, properties, required, additionalProperties,
propertyNames, enum, pattern, format=date, minimum/maximum, items,
minItems/maxItems, minProperties) interpreted by :func:`check`. A breaking
change bumps ``SCHEMA_VERSION`` and keeps the old schema readable.

Rules that are quarantined (never published):

* unknown keys, sections or CSV columns; a different ``schema_version``;
* weights that do not sum to 100 (profile mix, model weights, target bands
  per dimension); weights outside 0-100;
* references to an undefined profile, model, member role, goal or sleeve;
* members that are anything but a role (names are rejected by construction:
  ``role`` is an enum, and there is no free-text member field);
* formula-like text (CSV-injection shapes) anywhere.

Account labels keep at most the last 4 digits: longer digit runs are masked
on import (``Brokerage 12345678`` -> ``Brokerage ****5678``).

Quarantine reasons name the path and the rule, never the offending value.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from portfolio_utils.parse_fidelity_positions import mask_account_number

from .importers import CONFIG_ITEM_TABLE, NOTE, Context, Extraction, StagedRecord
from .masking import is_masked_ok, mask_label
from .tax_tables import FILING_STATUSES
from .validate import Validated, formula_like

SCHEMA_VERSION = 1
OWNER = "owner"
WEIGHT_TOLERANCE = 0.01

KINDS = (
    "account",
    "bucket",
    "goal",
    "sleeve",
    "profile",
    "model",
    "model_weight",
    "member_role",
    "holding_map",
    "target_band",
    "watchlist",
    "tlh_replacement",
    "obligation",
    "tax_input",
    "manual_balance",
    "asset_class_override",
    "asset_class_target",
    "tax_profile",
    "tax_contribution",
    "benchmark",
    "stress_scenario",
    "market_assumption",
)
# Asset classes (#1501, AC-10): the profile mix keys. "unclassified" is never
# an owner input; it is what the classifier shows when nothing is known.
ASSET_CLASSES = ("equity", "bonds", "cash", "other")
ROLES = (
    "Owner",
    "Spouse",
    "Partner",
    "Co-owner",
    "Joint",
    "Child",
    "Dependent",
    "Trust",
    "Beneficiary",
    "Other",
)
DIMENSIONS = ("goal", "sleeve", "account", "tag")
TAX_TYPES = ("taxable", "tax_deferred", "tax_free", "hsa", "education", "none")
# #1505: plans with a contribution limit in tax_tables, and the age bands the
# catch-up rules need (50+ plans and IRA, 55+ HSA, 60-63 plan super catch-up).
CONTRIBUTION_PLANS = ("401k_deferral", "ira", "hsa")
AGE_BANDS = ("under_50", "50_54", "55_59", "60_63", "64_plus")

_ROLE_REF = {"type": "string", "pattern": rf"(?:{'|'.join(ROLES)})(?: [1-9])?"}
_NAME = {"type": "string", "pattern": r"[\w][\w .,&/()+'%-]{0,63}"}
_TEXT = {"type": "string", "maxLength": 200, "pattern": r"[^\x00-\x1f]*"}
_SLUG = {"type": "string", "pattern": r"[a-z0-9][a-z0-9_-]{0,31}"}
_SYMBOL = {"type": "string", "pattern": r"[A-Z0-9][A-Z0-9.^=/-]{0,14}"}
_PCT = {"type": "number", "minimum": 0, "maximum": 100}
_DATE = {"type": "string", "format": "date"}
# Masked account label: at most 4 numerals in total (masking runs first).
_LABEL = {"type": "string", "pattern": r"(?!(?:\D*\d){5})[\w .,&/()#*-]{1,64}"}


def _obj(required: tuple[str, ...], **props: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "required": list(required),
        "properties": props,
        "additionalProperties": False,
    }


KIND_SCHEMAS: dict[str, dict[str, Any]] = {
    "account": _obj(
        ("label", "institution", "type", "tax_type"),
        label=_LABEL,
        institution=_SLUG,
        type=_SLUG,
        tax_type={"type": "string", "enum": list(TAX_TYPES)},
        owner_role=_ROLE_REF,
        is_liability={"type": "boolean"},
        in_net_worth={"type": "boolean"},
        cadence_days={"type": "integer", "minimum": 1, "maximum": 366},
        goal=_NAME,
    ),
    "goal": _obj(
        ("name",),
        name=_NAME,
        priority={"type": "integer", "minimum": 1, "maximum": 99},
        target_date=_DATE,
        target_amount={"type": "number", "exclusiveMinimum": 0},
        member_roles={"type": "array", "items": _ROLE_REF, "maxItems": 10},
        profile=_NAME,
        # Goals and projections (#1504, AC-13): the goal-pivot buckets that
        # fund it (default: the bucket with the goal's own name), owner
        # manual-balance assets (AC-05) that also fund it, the planned
        # contribution and whether it is the retirement goal.
        funding_buckets={
            "type": "array",
            "items": _NAME,
            "maxItems": 10,
            "uniqueItems": True,
        },
        funding_assets={
            "type": "array",
            "items": _LABEL,
            "maxItems": 10,
            "uniqueItems": True,
        },
        monthly_contribution={"type": "number", "minimum": 0, "maximum": 1e9},
        retirement={"type": "boolean"},
    ),
    "bucket": _obj(
        ("name", "dimension"),
        name=_NAME,
        dimension={"type": "string", "enum": list(DIMENSIONS)},
        profile=_NAME,
        model=_NAME,
        member_role=_ROLE_REF,
        description=_TEXT,
    ),
    "sleeve": _obj(
        ("name",),
        name=_NAME,
        mandate=_TEXT,
        model=_NAME,
        rebalance_rule=_TEXT,
        band_pp=_PCT,
    ),
    "profile": _obj(
        ("name", "mix"),
        name=_NAME,
        mix=_obj(
            ("equity", "bonds", "cash"),
            equity=_PCT,
            bonds=_PCT,
            cash=_PCT,
            other=_PCT,
        ),
        max_drawdown_pct=_PCT,
        description=_TEXT,
    ),
    "model": _obj(
        ("name",),
        name=_NAME,
        expense_ratio_pct={"type": "number", "minimum": 0, "maximum": 5},
        description=_TEXT,
    ),
    "model_weight": _obj(
        ("model", "symbol", "weight_pct"),
        model=_NAME,
        symbol=_SYMBOL,
        weight_pct=_PCT,
    ),
    "member_role": _obj(
        ("role",),
        role={"type": "string", "enum": list(ROLES)},
        ordinal={"type": "integer", "minimum": 1, "maximum": 9},
    ),
    "holding_map": _obj(
        ("symbol",),
        symbol=_SYMBOL,
        account=_LABEL,
        goal=_NAME,
        sleeve=_NAME,
        tag=_SLUG,
        asset_class=_NAME,
    ),
    "target_band": _obj(
        ("dimension", "bucket", "target_pct"),
        dimension={"type": "string", "enum": list(DIMENSIONS)},
        bucket=_NAME,
        target_pct=_PCT,
        band_pp=_PCT,
    ),
    "watchlist": _obj(("symbol",), symbol=_SYMBOL, note=_TEXT),
    "tlh_replacement": _obj(
        ("symbol", "replacements"),
        symbol=_SYMBOL,
        replacements={"type": "array", "items": _SYMBOL, "minItems": 1, "maxItems": 5},
        # AC-15 (#1506): symbols the owner treats as substantially identical
        # for the wash-sale preview (matched as whole symbols).
        identical={"type": "array", "items": _SYMBOL, "maxItems": 10},
    ),
    "obligation": _obj(
        ("name", "amount"),
        name=_NAME,
        amount={"type": "number", "minimum": 0},
        due_date=_DATE,
        cadence={
            "type": "string",
            "enum": ["once", "monthly", "quarterly", "annual"],
        },
        member_role=_ROLE_REF,
    ),
    "tax_input": _obj(
        ("year", "field", "value"),
        year={"type": "integer", "minimum": 2000, "maximum": 2100},
        field=_SLUG,
        value={"type": "number"},
    ),
    # Owner-entered balances (#1496, AC-05): assets and liabilities held
    # outside the imported accounts (home, other institutions), mortgage terms,
    # and statement-balance anchors for registered cards (same label).
    "manual_balance": _obj(
        ("label", "category"),
        label=_LABEL,
        category={"type": "string", "enum": ["asset", "liability"]},
        type=_SLUG,
        institution=_SLUG,
        balance={"type": "number", "minimum": 0, "maximum": 1e12},
        balance_date=_DATE,
        liquid={"type": "boolean"},
        invested={"type": "boolean"},
        in_net_worth={"type": "boolean"},
        cadence_days={"type": "integer", "minimum": 1, "maximum": 3660},
        loan_amount={"type": "number", "minimum": 1, "maximum": 1e12},
        annual_rate_pct={"type": "number", "minimum": 0, "maximum": 50},
        term_years={"type": "integer", "minimum": 1, "maximum": 50},
        first_payment_date=_DATE,
        extra_monthly={"type": "number", "minimum": 0, "maximum": 1e9},
    ),
    # Asset-class override per fund (#1501, AC-10): wins over fund data.
    "asset_class_override": _obj(
        ("symbol", "asset_class"),
        symbol=_SYMBOL,
        asset_class={"type": "string", "enum": list(ASSET_CLASSES)},
        note=_TEXT,
    ),
    # Household target mix per asset class (#1501, AC-10); band default 5 pp.
    "asset_class_target": _obj(
        ("asset_class", "target_pct"),
        asset_class={"type": "string", "enum": list(ASSET_CLASSES)},
        target_pct=_PCT,
        band_pp=_PCT,
    ),
    # #1505 (AC-14): filing status and state of residence per tax year.
    "tax_profile": _obj(
        ("year", "filing_status", "state"),
        year={"type": "integer", "minimum": 2000, "maximum": 2100},
        filing_status={"type": "string", "enum": list(FILING_STATUSES)},
        state={"type": "string", "pattern": r"[A-Z]{2}"},
    ),
    # #1505: year-to-date contributions per member and plan (limits in code).
    "tax_contribution": _obj(
        ("year", "member_role", "plan", "amount", "age_band"),
        year={"type": "integer", "minimum": 2000, "maximum": 2100},
        member_role=_ROLE_REF,
        plan={"type": "string", "enum": list(CONTRIBUTION_PLANS)},
        amount={"type": "number", "minimum": 0},
        age_band={"type": "string", "enum": list(AGE_BANDS)},
        coverage={"type": "string", "enum": ["self", "family"]},
    ),
    # Benchmark blend (#1502, AC-11): weights per scope sum to 100. Without
    # dimension/bucket it is the household default; with both, it is the
    # benchmark of that one Portfolio Manager bucket.
    "benchmark": _obj(
        ("symbol", "weight_pct"),
        symbol=_SYMBOL,
        weight_pct=_PCT,
        dimension={"type": "string", "enum": list(DIMENSIONS)},
        bucket=_NAME,
    ),
    # Owner stress shocks (#1503, AC-12): one row per scenario and asset class
    # or symbol (exactly one of the two, checked in check_merged).
    "stress_scenario": _obj(
        ("scenario", "shock_pct"),
        scenario=_NAME,
        asset_class={"type": "string", "enum": list(ASSET_CLASSES)},
        symbol=_SYMBOL,
        shock_pct={"type": "number", "minimum": -100, "maximum": 1000},
        note=_TEXT,
    ),
    # Capital-market assumption per asset class (#1504, AC-13): annual,
    # nominal, percent. Overrides the labelled default of that class.
    "market_assumption": _obj(
        ("asset_class", "expected_return_pct", "volatility_pct"),
        asset_class={"type": "string", "enum": list(ASSET_CLASSES)},
        expected_return_pct={"type": "number", "minimum": -20, "maximum": 30},
        volatility_pct={"type": "number", "minimum": 0, "maximum": 80},
    ),
}
MORTGAGE_TERMS = ("loan_amount", "annual_rate_pct", "term_years", "first_payment_date")

# YAML section -> kind. ``models`` entries also carry ``weights``.
SECTIONS: dict[str, str] = {
    "members": "member_role",
    "accounts": "account",
    "goals": "goal",
    "buckets": "bucket",
    "profiles": "profile",
    "models": "model",
    "sleeves": "sleeve",
    "target_bands": "target_band",
    "holding_map": "holding_map",
    "watchlist": "watchlist",
    "tlh_replacements": "tlh_replacement",
    "obligations": "obligation",
    "tax_inputs": "tax_input",
    "manual_balances": "manual_balance",
    "asset_class_overrides": "asset_class_override",
    "asset_class_targets": "asset_class_target",
    "tax_profiles": "tax_profile",
    "tax_contributions": "tax_contribution",
    "benchmarks": "benchmark",
    "stress_scenarios": "stress_scenario",
    "market_assumptions": "market_assumption",
}
_MODEL_ENTRY = dict(
    KIND_SCHEMAS["model"],
    properties=dict(
        KIND_SCHEMAS["model"]["properties"],
        weights={
            "type": "object",
            "propertyNames": _SYMBOL,
            "additionalProperties": _PCT,
            "minProperties": 1,
        },
    ),
)
_MAX_ITEMS = 2000
TOP_SCHEMA: dict[str, Any] = _obj(
    ("schema_version",),
    schema_version={"type": "integer"},
    household=_SLUG,
    as_of=_DATE,
    review_every_days={"type": "integer", "minimum": 1, "maximum": 3660},
    **{
        section: {
            "type": "array",
            "maxItems": _MAX_ITEMS,
            "items": _MODEL_ENTRY if kind == "model" else KIND_SCHEMAS[kind],
        }
        for section, kind in SECTIONS.items()
    },
)

# CSV document types -> the kind each row becomes.
CSV_KINDS = {
    "holding_map_csv": "holding_map",
    "account_register_csv": "account",
    "manual_balances_csv": "manual_balance",
    "asset_class_overrides_csv": "asset_class_override",
    "asset_class_targets_csv": "asset_class_target",
    "tlh_replacements_csv": "tlh_replacement",  # #1506
    "tax_inputs_csv": "tax_input",  # #1506 (gains_budget per year)
    "stress_scenarios_csv": "stress_scenario",  # #1503
    "goals_csv": "goal",  # #1504
    "market_assumptions_csv": "market_assumption",  # #1504
}
DEFAULT_HOUSEHOLD = "household"
_DIGIT_RUN = re.compile(r"\d{5,}")
_TRUE = ("true", "yes", "y", "1")
_FALSE = ("false", "no", "n", "0")


# -- JSON-Schema subset ------------------------------------------------------
def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _check_object(schema: dict[str, Any], value: Any, path: str) -> str:
    if not isinstance(value, dict):
        return f"{path}: expected a mapping"
    if len(value) < schema.get("minProperties", 0):
        return f"{path}: needs at least {schema['minProperties']} entries"
    for req in schema.get("required", ()):
        if req not in value:
            return f"{path}: missing required key {req}"
    props = schema.get("properties", {})
    extra = schema.get("additionalProperties", False)
    names = schema.get("propertyNames")
    for key, sub_value in value.items():
        if not isinstance(key, str):
            return f"{path}: keys must be text"
        if names is not None and check(names, key, f"{path} key"):
            return f"{path}: invalid key"
        sub = props.get(key)
        label = key
        if sub is None:
            if extra is False:
                return f"{path}: unknown key (allowed: {', '.join(sorted(props))})"
            sub = extra
            label = "entry"
        err = check(sub, sub_value, f"{path}.{label}")
        if err:
            return err
    return ""


def _check_scalar(  # noqa: PLR0911  # pylint: disable=too-many-return-statements
    schema: dict[str, Any], value: Any, path: str
) -> str:
    kind = schema.get("type")
    if kind == "string":
        if not isinstance(value, str):
            return f"{path}: expected text"
        if formula_like(value):
            return f"{path}: formula-like text"
        if len(value) > schema.get("maxLength", 200):
            return f"{path}: text too long"
        pattern = schema.get("pattern")
        if pattern and not re.fullmatch(pattern, value):
            return f"{path}: unsupported characters or format"
        if schema.get("format") == "date":
            try:
                date.fromisoformat(value)
            except ValueError:
                return f"{path}: expected a date (YYYY-MM-DD)"
    elif kind in ("number", "integer"):
        if not _is_number(value) or (kind == "integer" and not isinstance(value, int)):
            return f"{path}: expected {'a whole number' if kind == 'integer' else 'a number'}"
        if value < schema.get("minimum", float("-inf")):
            return f"{path}: below the minimum {schema['minimum']}"
        if value <= schema.get("exclusiveMinimum", float("-inf")):
            return f"{path}: must be above {schema['exclusiveMinimum']}"
        if value > schema.get("maximum", float("inf")):
            return f"{path}: above the maximum {schema['maximum']}"
    elif kind == "boolean" and not isinstance(value, bool):
        return f"{path}: expected true or false"
    return ""


def check(schema: dict[str, Any], value: Any, path: str = "config") -> str:
    """Return the first violation of ``schema`` by ``value`` ("" when valid)."""
    kind = schema.get("type")
    if kind == "object":
        return _check_object(schema, value, path)
    if kind == "array":
        if not isinstance(value, list):
            return f"{path}: expected a list"
        if len(value) < schema.get("minItems", 0):
            return f"{path}: needs at least {schema['minItems']} entries"
        if len(value) > schema.get("maxItems", _MAX_ITEMS):
            return f"{path}: too many entries"
        if schema.get("uniqueItems") and len({repr(v) for v in value}) < len(value):
            return f"{path}: duplicate entries"
        for i, item in enumerate(value):
            err = check(schema["items"], item, f"{path}[{i}]")
            if err:
                return err
        return ""
    err = _check_scalar(schema, value, path)
    if not err and "enum" in schema and value not in schema["enum"]:
        return f"{path}: must be one of {', '.join(map(str, schema['enum']))}"
    return err


# -- items ----------------------------------------------------------------------
def role_label(payload: dict[str, Any]) -> str:
    """Display label of a member role item ("Owner", "Child 2")."""
    ordinal = payload.get("ordinal")
    return f"{payload['role']} {ordinal}" if ordinal else str(payload["role"])


def item_key(kind: str, p: dict[str, Any]) -> str:
    """Natural key of an item within its kind (stable across versions)."""
    keys = {
        "account": lambda: p["label"],
        "bucket": lambda: f"{p['dimension']}:{p['name']}",
        "model_weight": lambda: f"{p['model']}|{p['symbol']}",
        "member_role": lambda: role_label(p),
        "target_band": lambda: f"{p['dimension']}:{p['bucket']}",
        "holding_map": lambda: f"{p.get('account') or '*'}|{p['symbol']}",
        "watchlist": lambda: p["symbol"],
        "tlh_replacement": lambda: p["symbol"],
        "tax_input": lambda: f"{p['year']}:{p['field']}",
        "manual_balance": lambda: p["label"],
        "asset_class_override": lambda: p["symbol"],
        "asset_class_target": lambda: p["asset_class"],
        "tax_profile": lambda: str(p["year"]),
        "tax_contribution": lambda: f"{p['year']}:{p['member_role']}:{p['plan']}",
        "benchmark": lambda: (
            f"{p.get('dimension') or '*'}:{p.get('bucket') or '*'}|{p['symbol']}"
        ),
        "stress_scenario": lambda: (
            f"{p['scenario']}|{p['symbol']}"
            if p.get("symbol")
            else f"{p['scenario']}|class:{p.get('asset_class', '')}"
        ),
        "market_assumption": lambda: p["asset_class"],
    }
    return str(keys.get(kind, lambda: p["name"])())


def _item(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": kind,
        "key": item_key(kind, payload),
        "schema_version": SCHEMA_VERSION,
        "payload": payload,
    }


def _plain(value: Any) -> Any:
    """YAML dates -> ISO text, recursively (so payloads are JSON)."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


_LABEL_FIELD = {"account": "label", "holding_map": "account", "manual_balance": "label"}


def _mask(payload: dict[str, Any], kind: str) -> bool:
    """Mask account digit runs in place; True when something was masked."""
    field_name = _LABEL_FIELD.get(kind, "")
    text = payload.get(field_name) if field_name else None
    if not isinstance(text, str) or is_masked_ok(text):
        return False
    payload[field_name] = mask_label(text)
    return True


@dataclass
class ConfigExtraction(Extraction):
    """An importer run for owner configuration (``config`` holds version meta)."""

    config: dict[str, Any] = field(default_factory=dict)


def _record(
    out: ConfigExtraction, line: int, source: list[str], kind: str, payload: dict
) -> None:
    masked = _mask(payload, kind)
    item = _item(kind, payload)
    rec = StagedRecord(line=line, source=source, table=CONFIG_ITEM_TABLE, values=item)
    if masked:
        rec.flags.append((NOTE, "account number masked to the last 4 digits"))
    out.records.append(rec)


def _from_tree(tree: Any, out: ConfigExtraction) -> None:
    if not isinstance(tree, dict):
        out.problem = "configuration must be a mapping at the top level"
        return
    tree = _plain(tree)
    for section, kind in SECTIONS.items():
        items = tree.get(section)
        if not isinstance(items, list):
            continue
        for payload in items:
            if isinstance(payload, dict):
                _mask(payload, kind)  # before the label pattern check
    if tree.get("schema_version") != SCHEMA_VERSION:
        out.problem = f"schema_version must be {SCHEMA_VERSION}"
        return
    err = check(TOP_SCHEMA, tree)
    if err:
        out.problem = err
        return
    out.config = {
        k: tree[k] for k in ("household", "as_of", "review_every_days") if k in tree
    }
    covered = []
    line = 0
    for section, kind in SECTIONS.items():
        if section not in tree:
            continue
        covered.append(kind)
        for i, entry in enumerate(tree[section]):
            line += 1
            source = [f"{section}[{i}]"]
            if kind == "model":
                weights = entry.pop("weights", {})
                if "model_weight" not in covered:
                    covered.append("model_weight")
                _record(out, line, source, "model", entry)
                for symbol, pct in weights.items():
                    weight = {
                        "model": entry["name"],
                        "symbol": symbol,
                        "weight_pct": pct,
                    }
                    _record(out, line, source + [symbol], "model_weight", weight)
            else:
                _record(out, line, source, kind, entry)
    out.config["covered"] = sorted(set(covered))


def _coerce(schema: dict[str, Any], raw: str, path: str) -> tuple[Any, str]:
    kind = schema.get("type")
    text = raw.strip()
    try:
        if kind == "integer":
            return int(text), ""
        if kind == "number":
            return float(text.rstrip("%")), ""
    except ValueError:
        return None, f"{path}: expected a number"
    if kind == "boolean":
        if text.lower() in _TRUE:
            return True, ""
        if text.lower() in _FALSE:
            return False, ""
        return None, f"{path}: expected true or false"
    if kind == "array":
        return [p.strip() for p in text.split(";") if p.strip()], ""
    return text, ""


def _from_rows(rows: list[list[str]], kind: str, out: ConfigExtraction) -> None:
    schema = KIND_SCHEMAS[kind]
    props = schema["properties"]
    header = [c.strip().lower() for c in rows[0]] if rows else []
    for col in header:
        if col and col not in props:
            out.problem = f"unknown column (allowed: {', '.join(props)})"
            return
    missing = [c for c in schema["required"] if c not in header]
    if missing:
        out.problem = f"missing required column {missing[0]}"
        return
    for n, row in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in row):
            out.skipped_rows += 1
            continue
        payload: dict[str, Any] = {}
        for col, cell in zip(header, row):
            if not col or not cell.strip():
                continue  # blank = not configured (never 0)
            value, err = _coerce(props[col], cell, f"line {n} {col}")
            if err:
                out.problem = err
                return
            payload[col] = value
        masked = dict(payload)
        _mask(masked, kind)
        err = check(schema, masked, f"line {n}")
        if err:
            out.problem = err
            return
        label_col = _LABEL_FIELD.get(kind, "")
        source = [
            (
                mask_label(c)
                if i < len(header) and header[i] == label_col
                else _DIGIT_RUN.sub(lambda m: mask_account_number(m.group()), c)
            )
            for i, c in enumerate(row)
        ]
        _record(out, n, source, kind, payload)
    out.config = {"covered": [kind]}


def extract_config(
    doc_type: str, checked: Validated, ctx: Context | None
) -> ConfigExtraction:
    """Validate and stage one owner-configuration upload (pure)."""
    out = ConfigExtraction(importer=f"{OWNER}.{doc_type}")
    if doc_type == "config_yaml":
        if checked.kind != "yaml":
            out.problem = "household configuration expects a .yaml file"
            return out
        _from_tree(checked.tree, out)
    elif doc_type in CSV_KINDS:
        if checked.kind not in ("csv", "xlsx"):
            out.problem = "this document type expects a CSV/XLSX file"
            return out
        _from_rows(checked.rows, CSV_KINDS[doc_type], out)
    else:
        out.problem = "unsupported owner document type"
        return out
    if out.problem:
        out.records = []
        return out
    seen: set[tuple[str, str]] = set()
    for rec in out.records:
        ident = (rec.values["kind"], rec.values["key"])
        if ident in seen:
            out.problem = f"{ident[0]}: duplicate entry"
            out.records = []
            return out
        seen.add(ident)
    if ctx is not None and ctx.as_of and "as_of" not in out.config:
        out.config["as_of"] = ctx.as_of.isoformat()
    return out


# -- whole-version checks ---------------------------------------------------------
def _sums_to_100(values: list[float]) -> bool:
    return abs(sum(values) - 100) <= WEIGHT_TOLERANCE


def check_merged(items: list[dict[str, Any]]) -> str:
    """Cross-item rules over a complete version; "" when consistent."""
    by: dict[str, list[dict[str, Any]]] = {k: [] for k in KINDS}
    for item in items:
        by[item["kind"]].append(item["payload"])
    for n, prof in enumerate(by["profile"], start=1):
        if not _sums_to_100([float(v) for v in prof["mix"].values()]):
            return f"profile #{n}: mix does not sum to 100%"
    models = {m["name"] for m in by["model"]}
    weights: dict[str, list[float]] = {m: [] for m in models}
    for w in by["model_weight"]:
        if w["model"] not in models:
            return "a model weight refers to an undefined model"
        weights[w["model"]].append(float(w["weight_pct"]))
    for n, name in enumerate(sorted(models), start=1):
        if not _sums_to_100(weights[name]):
            return f"model #{n}: weights do not sum to 100%"
    bands: dict[str, list[float]] = {}
    for band in by["target_band"]:
        bands.setdefault(band["dimension"], []).append(float(band["target_pct"]))
    for dim, pcts in sorted(bands.items()):
        if not _sums_to_100(pcts):
            return f"target bands for {dim}: weights do not sum to 100%"
    mix = [float(t["target_pct"]) for t in by["asset_class_target"]]
    if mix and not _sums_to_100(mix):
        return "asset class targets: weights do not sum to 100%"
    blends: dict[tuple[str, str], list[float]] = {}
    for bench in by["benchmark"]:
        scope = (bench.get("dimension") or "", bench.get("bucket") or "")
        if bool(scope[0]) != bool(scope[1]):
            return "benchmark: dimension and bucket go together"
        blends.setdefault(scope, []).append(float(bench["weight_pct"]))
    for n, (_scope, pcts) in enumerate(sorted(blends.items()), start=1):
        if not _sums_to_100(pcts):
            return f"benchmark blend #{n}: weights do not sum to 100%"
    return (
        _check_references(by, models)
        or _check_manual(by["manual_balance"])
        or _check_stress(by["stress_scenario"])
    )


def _check_stress(entries: list[dict[str, Any]]) -> str:
    """Each stress shock targets exactly one asset class or one symbol."""
    for n, entry in enumerate(entries, start=1):
        if ("asset_class" in entry) == ("symbol" in entry):
            return f"stress scenario #{n}: needs exactly one of asset_class or symbol"
    return ""


def _check_manual(entries: list[dict[str, Any]]) -> str:
    """Each manual balance is a dated balance or a full set of mortgage terms."""
    for n, entry in enumerate(entries, start=1):
        terms = [k in entry for k in MORTGAGE_TERMS]
        if any(terms) and not all(terms):
            return (
                f"manual balance #{n}: mortgage terms need "
                f"{', '.join(MORTGAGE_TERMS)}"
            )
        if not all(terms) and not ("balance" in entry and "balance_date" in entry):
            return (
                f"manual balance #{n}: needs balance and balance_date, "
                "or mortgage terms"
            )
    return ""


def _check_references(by: dict[str, list[dict[str, Any]]], models: set[str]) -> str:
    profiles = {p["name"] for p in by["profile"]}
    roles = {role_label(m) for m in by["member_role"]}
    goals = {g["name"] for g in by["goal"]} | {
        b["name"] for b in by["bucket"] if b["dimension"] == "goal"
    }
    sleeves = {s["name"] for s in by["sleeve"]} | {
        b["name"] for b in by["bucket"] if b["dimension"] == "sleeve"
    }
    accounts = {a["label"] for a in by["account"]}
    refs = (
        ("profile", profiles, ("bucket", "goal")),
        ("model", models, ("bucket", "sleeve")),
        ("member_role", roles, ("bucket", "obligation")),
        ("owner_role", roles, ("account",)),
        ("goal", goals, ("account", "holding_map")),
        ("sleeve", sleeves, ("holding_map",)),
        ("account", accounts, ("holding_map",)),
    )
    for fld, defined, kinds in refs:
        if not defined and fld not in ("profile", "model"):
            continue  # nothing of that kind configured yet: not checkable
        for kind in kinds:
            for n, payload in enumerate(by[kind], start=1):
                if fld in payload and payload[fld] not in defined:
                    noun = fld.replace("owner_role", "member role").replace("_", " ")
                    return f"{kind} #{n} refers to an undefined {noun}"
    reason = _check_funding(by, goals)
    if reason:
        return reason
    if roles:
        for n, goal in enumerate(by["goal"], start=1):
            if any(r not in roles for r in goal.get("member_roles", [])):
                return f"goal #{n} refers to an undefined member role"
    return ""


def _check_funding(by: dict[str, list[dict[str, Any]]], goals: set[str]) -> str:
    """Funding sources must exist and each may fund at most one goal (#1504).

    A goal without ``funding_buckets`` funds from the bucket with its own name,
    so that default claim counts too. Otherwise one bucket or asset would be
    added to two goals' progress and projections.
    """
    assets = {m["label"] for m in by["manual_balance"] if m["category"] == "asset"}
    claimed: set[tuple[str, str]] = set()
    for n, goal in enumerate(by["goal"], start=1):
        buckets = goal.get("funding_buckets") or [goal["name"]]
        if any(b not in goals for b in buckets):
            return f"goal #{n} refers to an undefined funding bucket"
        if any(a not in assets for a in goal.get("funding_assets", [])):
            return f"goal #{n} refers to an undefined manual-balance asset"
        for source in [("bucket", b) for b in buckets] + [
            ("asset", a) for a in goal.get("funding_assets", [])
        ]:
            if source in claimed:
                return (
                    f"goal #{n}: a funding {source[0]} is claimed by more than one goal"
                )
            claimed.add(source)
    return ""


def merge(
    base: list[dict[str, Any]], covered: list[str], new: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Build the next version: base items of uncovered kinds + the upload."""
    kept = [i for i in base if i["kind"] not in covered]
    return sorted(kept + list(new), key=lambda i: (i["kind"], i["key"]))


def diff(
    base: list[dict[str, Any]], covered: list[str], new: list[dict[str, Any]]
) -> tuple[list[str], int]:
    """Per new item: new | changed | unchanged; plus the removed count."""
    old = {(i["kind"], i["key"]): i["payload"] for i in base}
    status = []
    for item in new:
        prev = old.get((item["kind"], item["key"]))
        status.append(
            "new"
            if prev is None
            else ("unchanged" if prev == item["payload"] else "changed")
        )
    keys = {(i["kind"], i["key"]) for i in new}
    removed = sum(1 for k in old if k[0] in covered and k not in keys)
    return status, removed


def content_hash(items: list[dict[str, Any]]) -> str:
    """sha256 of the canonical item set (order independent)."""
    canon = sorted(
        (i["kind"], i["key"], json.dumps(i["payload"], sort_keys=True)) for i in items
    )
    return hashlib.sha256(json.dumps(canon).encode()).hexdigest()
