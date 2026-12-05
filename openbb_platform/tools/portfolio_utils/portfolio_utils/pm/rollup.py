"""Portfolio Manager bucket rollup engine (#1500, AC-09).

Rolls the household's holdings up into buckets along one of the four
Portfolio Manager pivots (:data:`DIMENSIONS`): ``goal``, ``sleeve``,
``account`` (the account's tax type) and ``tag``. It is a reusable module:
the PM widgets (:mod:`portfolio_utils.pm.widgets`), drift (AC-10, #1501) and
rebalance (AC-16) call it.

Inputs (all read from ONE publish target, the import wizard's
:class:`~portfolio_utils.import_wizard.publish.SqlTarget`):

* the owner configuration version in force at ``as_of``
  (:func:`config_store.version_in_force` / :func:`config_store.items`, AC-02):
  ``holding_map`` (symbol, optional account -> goal, sleeve, tag, asset
  class), ``account`` (label -> tax type, owner role, goal, cadence) and
  ``member_role``;
* the latest ``Portfolio_Positions`` snapshot on or before ``as_of`` (the
  Fidelity positions the wizard publishes; same table and "latest snapshot"
  rule as ``openbb_portfolio.data.get_positions_df``, #1486);
* the latest ``bank_transactions`` running balance on or before ``as_of`` for
  a bank account, ONLY when the holding map maps ``CASH`` in that account.

Why this read path: the AC-02 configuration lives in the import wizard's
publish target, and in production that target is the same MySQL schema that
holds ``Portfolio_Positions`` (sandbox: the same tables in SQLite). Reading
both through it gives one consistent view at one ``as_of`` under the import
wizard's existing token gate, with no second service, token or network hop.

API
---
:func:`compute` is the entry point::

    result = compute(target, group_by="goal", as_of="2026-06-30",
                     household_id="", account_scope="all")
    result.groups        # list[Group], assigned buckets, largest first
    result.unassigned    # Group named "Unassigned" (or None when empty)
    result.unmapped      # holdings with no holding_map entry at all
    result.holdings      # every Holding in scope (pivot-independent)
    result.as_dict()     # JSON-ready document (the /pm/rollup route)

:func:`load` (store reads) and :func:`build` (pure) are the two halves of
``compute``; AC-10/AC-16 can call :func:`build` with their own
:class:`Inputs` (e.g. what-if holdings) and re-pivot with
:func:`Rollup.pivot` without reading the store again.

Semantics
---------
* **Never dropped:** a holding without a value for the pivot goes to the
  visible :data:`UNASSIGNED` bucket. Holdings without any holding-map entry
  are also listed in ``unmapped``. The total is the same for every pivot.
* **Unknown is not zero:** a lot with a non-zero quantity and a zero value
  (the importer reads unparseable values as 0) makes the holding's value
  ``None``; a group whose holdings are all unknown has ``value None``; a
  weight is ``None`` when the total is unknown or 0.
* **Status** (worst first): ``unavailable`` (the store could not be read),
  ``unknown`` (no positions or no configuration in force, or a value is
  unknown), ``stale`` (positions older than the account's ``cadence_days``,
  default :data:`DEFAULT_STALE_DAYS`; or the configuration is older than its
  ``review_every_days``), ``ok``.
* **Privacy:** account labels and bucket/tag names that leave this module go
  through :func:`mask_label` (more than 4 digits -> ``****NNNN``). Symbols
  are public security identifiers and are kept. Logs carry counts only.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from portfolio_utils.import_wizard import config_store
from portfolio_utils.import_wizard.importers import BANK_TABLE, POSITIONS_TABLE
from portfolio_utils.import_wizard.owner_config import DIMENSIONS, TAX_TYPES

LOG = logging.getLogger("portfolio_utils.pm")

UNASSIGNED = "Unassigned"
CASH_SYMBOL = "CASH"
DEFAULT_STALE_DAYS = 7
DIMENSION_LABELS = {
    "goal": "Goal",
    "sleeve": "Strategy sleeve",
    "account": "Account / tax type",
    "tag": "Tag",
}
TAX_LABELS = dict(
    zip(
        TAX_TYPES,
        ("Taxable", "Tax-deferred", "Tax-free", "HSA", "Education", "None"),
    )
)
# Header account_scope -> which registered accounts are in scope.
ACCOUNT_SCOPES = ("all", "taxable", "retirement", "cash")
_RETIREMENT_TAX = frozenset({"tax_deferred", "tax_free"})
_CASH_TYPES = frozenset({"checking", "savings", "money_market", "cash"})
STATUS_ORDER = ("ok", "stale", "unknown", "unavailable")

_DIGIT = re.compile(r"\d")
_LAST4 = re.compile(r"\*+(\d{4})(?!\d)")
_WORD = re.compile(r"[a-z]+")


def mask_label(text: str | None) -> str | None:
    """Mask a label that carries more than 4 digits, keeping the last 4.

    Digits are counted across the WHOLE label after removing separators, so
    ``4111-1111-1111-1111``, ``1234 5678`` and ``1.234.567`` are all masked:
    the span from the first to the last digit becomes ``****NNNN``. Mirrors
    ``import_wizard/masking.py`` (AC-02); switch to it once it lands.
    """
    if text is None:
        return None
    digits = _DIGIT.findall(text)
    if len(digits) <= 4:
        return text
    spans = [m.start() for m in _DIGIT.finditer(text)]
    head = text[: spans[0]].rstrip("*")
    return f"{head}****{''.join(digits[-4:])}{text[spans[-1] + 1 :]}"


def worst(statuses: Iterable[str]) -> str:
    """Return the worst of some statuses (``ok`` for none)."""
    return max(statuses, key=STATUS_ORDER.index, default="ok")


# -- data shapes -----------------------------------------------------------------
@dataclass(frozen=True)
class Position:
    """One holding as read from the store: lots of a symbol in one account."""

    account: str  # as stored (masked by the importer; masked again on output)
    symbol: str
    value: float | None  # None: unknown (never an invented 0)
    lots: int
    as_of: str  # snapshot / balance date (ISO)
    source: str = "positions"  # or "bank"
    status: str = "ok"  # "unknown"/"unavailable" when the source said so
    ambiguous: bool = False  # matches several CASH entries: never mapped


@dataclass(frozen=True)
class Holding:  # pylint: disable=too-many-instance-attributes
    """A position with its bucket assignments (``None``: not assigned)."""

    symbol: str
    account: str  # masked label
    value: float | None
    lots: int
    as_of: str
    source: str
    goal: str | None
    sleeve: str | None
    tax_type: str | None
    tag: str | None
    asset_class: str | None
    owner_role: str | None
    mapped: bool  # a holding_map entry applies
    status: str

    def bucket(self, dimension: str) -> str:
        """Return this holding's bucket on a pivot (:data:`UNASSIGNED` if none)."""
        value = self.tax_type if dimension == "account" else getattr(self, dimension)
        return value or UNASSIGNED

    def as_dict(self, dimension: str) -> dict[str, Any]:
        """JSON-ready row (labels masked)."""
        return {
            "symbol": self.symbol,
            "account": self.account,
            "bucket": mask_label(self.bucket(dimension)),
            "goal": mask_label(self.goal),
            "sleeve": mask_label(self.sleeve),
            "tax_type": self.tax_type,
            "tag": mask_label(self.tag),
            "asset_class": mask_label(self.asset_class),
            "owner_role": self.owner_role,
            "value": self.value,
            "lots": self.lots,
            "mapped": self.mapped,
            "source": self.source,
            "as_of": self.as_of,
            "status": self.status,
        }


@dataclass
class Group:
    """One bucket on the selected pivot."""

    name: str
    value: float | None
    weight: float | None
    holdings: int
    unknown_values: int
    symbols: list[str]
    status: str

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready row (name masked)."""
        return {
            "bucket": mask_label(self.name),
            "value": self.value,
            "weight": self.weight,
            "holdings": self.holdings,
            "unknown_values": self.unknown_values,
            "symbols": ", ".join(self.symbols),
            "status": self.status,
        }


@dataclass
class Inputs:  # pylint: disable=too-many-instance-attributes
    """Everything :func:`build` needs (from :func:`load`, or a caller's own)."""

    as_of: str
    household: str = ""
    positions: list[Position] = field(default_factory=list)
    positions_as_of: str | None = None
    config: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    config_version: int | None = None
    config_as_of: str | None = None
    config_kinds: list[str] = field(default_factory=list)
    review_every_days: int | None = None
    store_status: str = "ok"  # "unavailable" when the store could not be read
    bank_accounts_unmapped: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class Rollup:  # pylint: disable=too-many-instance-attributes
    """The rollup on one pivot. Re-pivot with :meth:`pivot`."""

    group_by: str
    as_of: str
    status: str
    config_status: str
    config_version: int | None
    config_as_of: str | None
    positions_as_of: str | None
    holdings: list[Holding]
    groups: list[Group]
    unassigned: Group | None
    total_value: float | None
    out_of_scope: int = 0
    bank_accounts_unmapped: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def unmapped(self) -> list[Holding]:
        """Holdings with no holding-map entry (listed, never dropped)."""
        return [h for h in self.holdings if not h.mapped]

    def all_groups(self) -> list[Group]:
        """Return the assigned buckets, then the Unassigned bucket if any."""
        return self.groups + ([self.unassigned] if self.unassigned else [])

    def group(self, name: str) -> Group | None:
        """Return a bucket by name (masked or raw), or None."""
        for g in self.all_groups():
            if name in (g.name, mask_label(g.name)):
                return g
        return None

    def pivot(self, group_by: str) -> Rollup:
        """Roll the same holdings up on another pivot."""
        return _aggregate(
            self.holdings,
            check_dimension(group_by),
            base=self,
        )

    def meta(self) -> dict[str, Any]:
        """Per-row context: config version, dates and the overall status."""
        return {
            "config_version": self.config_version,
            "config_as_of": self.config_as_of,
            "positions_as_of": self.positions_as_of,
            "status": self.status,
        }

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready document (the ``/pm/rollup`` route and the AI context)."""
        return {
            "group_by": self.group_by,
            "as_of": self.as_of,
            "status": self.status,
            "config_status": self.config_status,
            "config_version": self.config_version,
            "config_as_of": self.config_as_of,
            "positions_as_of": self.positions_as_of,
            "total_value": self.total_value,
            "holding_count": len(self.holdings),
            "groups": [g.as_dict() for g in self.groups],
            "unassigned": self.unassigned.as_dict() if self.unassigned else None,
            "unmapped": [
                {"symbol": h.symbol, "account": h.account, "value": h.value}
                for h in self.unmapped
            ],
            "out_of_scope": self.out_of_scope,
            "bank_accounts_unmapped": self.bank_accounts_unmapped,
            "notes": list(self.notes),
        }


def check_dimension(group_by: str | None) -> str:
    """Validate a pivot name (empty: ``goal``); ValueError otherwise."""
    dim = (group_by or "goal").strip()
    if dim not in DIMENSIONS:
        raise ValueError("group_by must be one of goal, sleeve, account, tag")
    return dim


def check_scope(account_scope: str | None) -> str:
    """Validate the header's account scope (empty: ``all``); ValueError otherwise."""
    scope = (account_scope or "all").strip().lower()
    if scope not in ACCOUNT_SCOPES:
        raise ValueError("account_scope must be one of all, taxable, retirement, cash")
    return scope


# -- account matching ------------------------------------------------------------
def _last4(text: str) -> str:
    found = _LAST4.search(text or "")
    return found.group(1) if found else ""


def _words(text: str) -> tuple[str, ...]:
    return tuple(_WORD.findall((text or "").lower()))


def match_account(stored: str, accounts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the registered account a stored account name refers to, or None.

    Positive evidence only: the masked last-4 digit token (``****NNNN``) must
    be equal; when two registered accounts share it, the whole name words
    must also be equal. Labels without digits match on equal name words.
    Ambiguity is no match (the holding is then unassigned on ``account``).
    """
    last4 = _last4(stored)
    if last4:
        found = [a for a in accounts if _last4(a.get("label", "")) == last4]
        if len(found) > 1:
            found = [a for a in found if _words(a["label"]) == _words(stored)]
    else:
        words = _words(stored)
        found = [
            a
            for a in accounts
            if words
            and not _last4(a.get("label", ""))
            and _words(a.get("label", "")) == words
        ]
    return found[0] if len(found) == 1 else None


# -- store reads -----------------------------------------------------------------
def _rows(target: Any, sql: str, params: tuple = ()) -> list[Any]:
    conn = target.connect()
    try:
        cur = target.cursor(conn)
        cur.execute(sql, params)
        return list(cur.fetchall())
    finally:
        conn.close()


def _number(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        return float(str(raw).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def read_positions(target: Any, as_of: str) -> tuple[str | None, list[Position]]:
    """Latest ``Portfolio_Positions`` snapshot on or before ``as_of``, PER account.

    Each account contributes its own latest snapshot, so an account exported
    less often than the others is still included; its holdings carry their
    own date, so the account's cadence can mark them stale. Lots are summed
    per (account, symbol). Returns ``(oldest account snapshot date, rows)``;
    ``(None, [])`` when no snapshot exists at that date.
    """
    bound = f"{as_of} 23:59:59"  # DATE, DATETIME and ISO text all compare
    lots = _rows(
        target,
        "SELECT p.account_name, p.symbol, p.quantity, p.current_value, "  # noqa: S608
        f"p.snapshot_date FROM {POSITIONS_TABLE} p JOIN ("
        "SELECT account_name, MAX(snapshot_date) AS latest "
        f"FROM {POSITIONS_TABLE} WHERE snapshot_date <= %s "
        "GROUP BY account_name) l ON (p.account_name = l.account_name "
        "OR (p.account_name IS NULL AND l.account_name IS NULL)) "
        "AND p.snapshot_date = l.latest",
        (bound,),
    )
    if not lots:
        return None, []
    agg: dict[tuple[str, str], list[Any]] = {}
    days: dict[str, str] = {}
    for account, symbol, quantity, value, snapshot in lots:
        qty, val = _number(quantity), _number(value)
        if val is None or (val == 0 and qty not in (None, 0.0)):
            val = None  # read as 0 by the importer: unknown, not zero
        acct = str(account or "")
        days[acct] = str(snapshot)[:10]
        slot = agg.setdefault((acct, str(symbol)), [0.0, 0, False])
        slot[0] += val or 0.0
        slot[1] += 1
        slot[2] = slot[2] or val is None
    return min(days.values()), [
        Position(acct, sym, None if unknown else round(total, 2), n, days[acct])
        for (acct, sym), (total, n, unknown) in sorted(agg.items())
    ]


def read_bank_balances(target: Any, as_of: str) -> dict[str, tuple[float | None, str]]:
    """Latest running balance per bank account on or before ``as_of``.

    ``{account_name: (balance or None, posted_date)}``; a missing or
    unparseable balance is None (unknown).
    """
    latest = _rows(
        target,
        f"SELECT account_name, MAX(posted_date) FROM {BANK_TABLE} "  # noqa: S608
        "WHERE posted_date <= %s GROUP BY account_name",
        (as_of,),
    )
    out: dict[str, tuple[float | None, str]] = {}
    for account, posted in latest:
        rows = _rows(
            target,
            f"SELECT running_balance FROM {BANK_TABLE} "  # noqa: S608
            "WHERE account_name = %s AND posted_date = %s ORDER BY id DESC LIMIT 1",
            (account, posted),
        )
        out[str(account)] = (_number(rows[0][0]) if rows else None, str(posted)[:10])
    return out


def _resolve_household(target: Any, wanted: str) -> str:
    known = config_store.households(target)
    if wanted in known:
        return wanted
    return known[0] if len(known) == 1 else ""


def _bank_positions(
    target: Any, inputs: Inputs, positions: list[Position]
) -> list[Position]:
    """Bank cash the owner mapped (holding_map CASH entries in a bank account)."""
    entries = [
        e
        for e in inputs.config.get("holding_map", [])
        if e.get("symbol") == CASH_SYMBOL and e.get("account")
    ]
    held = [p.account for p in positions]
    wanted = [
        e
        for e in entries
        if not any(match_account(a, [{"label": e["account"]}]) for a in held)
    ]
    labels = list(dict.fromkeys(e["account"] for e in wanted))
    try:
        balances = read_bank_balances(target, inputs.as_of)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("bank balances unavailable: %s", type(exc).__name__)
        if labels:  # only a mapped bank account makes this worth a note
            inputs.notes.append("bank balances unavailable")
        return [
            Position(lbl, CASH_SYMBOL, None, 0, inputs.as_of, "bank", "unavailable")
            for lbl in labels
        ]
    # A CASH entry maps a balance only when each is the other's ONLY match.
    # Any overlap is ambiguous: the balance is counted once and left
    # unassigned with a note (never double counted, never dropped).
    hits = {
        n: [lbl for lbl in labels if match_account(n, [{"label": lbl}])]
        for n in balances
    }
    out, used = [], set()
    for lbl in labels:
        touched = [n for n in balances if lbl in hits[n]]
        if len(touched) == 1 and hits[touched[0]] == [lbl]:
            used.add(touched[0])
            balance, posted = balances[touched[0]]
            out.append(Position(touched[0], CASH_SYMBOL, balance, 1, posted, "bank"))
        elif not touched:  # no bank account behind the mapping
            out.append(
                Position(lbl, CASH_SYMBOL, None, 0, inputs.as_of, "bank", "unknown")
            )
    for name in sorted(n for n in balances if hits[n] and n not in used):
        used.add(name)
        balance, posted = balances[name]
        out.append(
            Position(name, CASH_SYMBOL, balance, 1, posted, "bank", ambiguous=True)
        )
        inputs.notes.append(
            f"ambiguous CASH mapping for bank account {mask_label(name)}: "
            "counted once, unassigned"
        )
    inputs.bank_accounts_unmapped = len(set(balances) - used)
    return out


def load(target: Any, *, as_of: str, household_id: str = "") -> Inputs:
    """Read the configuration in force and the holdings at ``as_of``.

    Never raises on data: a store failure returns ``store_status
    "unavailable"`` with no holdings.
    """
    inputs = Inputs(as_of=as_of)
    try:
        inputs.household = _resolve_household(target, household_id)
        version = (
            config_store.version_in_force(target, inputs.household, as_of)
            if inputs.household
            else None
        )
        if version:
            inputs.config_version = version["version_no"]
            inputs.config_as_of = version["as_of"]
            inputs.config_kinds = list(version["kinds"])
            inputs.review_every_days = version.get("review_every_days")
            for item in config_store.items(target, version["id"]):
                inputs.config.setdefault(item["kind"], []).append(item["payload"])
        inputs.positions_as_of, positions = read_positions(target, as_of)
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("pm rollup store unavailable: %s", type(exc).__name__)
        inputs.store_status = "unavailable"
        inputs.notes.append("store unavailable")
        return inputs
    inputs.positions = positions + _bank_positions(target, inputs, positions)
    return inputs


# -- pure build ------------------------------------------------------------------
def _config_status(inputs: Inputs) -> str:
    if inputs.store_status == "unavailable":
        return "unavailable"
    if inputs.config_version is None or "holding_map" not in inputs.config_kinds:
        return "unknown"
    review = inputs.review_every_days
    age = (
        date.fromisoformat(inputs.as_of) - date.fromisoformat(str(inputs.config_as_of))
    ).days
    return "stale" if review and age > review else "ok"


def _map_entry(
    pos: Position, account: dict[str, Any] | None, entries: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Most specific holding-map entry: (account, symbol), then (*, symbol)."""
    same = [e for e in entries if e.get("symbol") == pos.symbol]
    specific = [
        e
        for e in same
        if e.get("account")
        and (
            (account is not None and e["account"] == account.get("label"))
            or match_account(pos.account, [{"label": e["account"]}])
        )
    ]
    if len(specific) == 1:
        return specific[0]
    if len(specific) > 1:
        return None  # ambiguous: never guess
    generic = [e for e in same if not e.get("account")]
    return generic[0] if len(generic) == 1 else None


def _holding_status(pos: Position, account: dict[str, Any] | None, as_of: str) -> str:
    if pos.status != "ok":
        return pos.status
    if pos.value is None:
        return "unknown"
    cadence = (account or {}).get("cadence_days") or DEFAULT_STALE_DAYS
    age = (date.fromisoformat(as_of) - date.fromisoformat(pos.as_of[:10])).days
    return "stale" if age > cadence else "ok"


def _in_scope(account: dict[str, Any] | None, scope: str) -> bool:
    if scope == "all":
        return True
    if account is None:
        return False
    if scope == "taxable":
        return account.get("tax_type") == "taxable"
    if scope == "retirement":
        return account.get("tax_type") in _RETIREMENT_TAX
    return account.get("type") in _CASH_TYPES


def assign(inputs: Inputs, account_scope: str = "all") -> tuple[list[Holding], int]:
    """Assign buckets to the holdings in scope; also count those out of scope."""
    scope = check_scope(account_scope)
    accounts = inputs.config.get("account", [])
    entries = inputs.config.get("holding_map", [])
    holdings, out_of_scope = [], 0
    for pos in inputs.positions:
        account = match_account(pos.account, accounts)
        if not _in_scope(account, scope):
            out_of_scope += 1
            continue
        entry = {} if pos.ambiguous else (_map_entry(pos, account, entries) or {})
        holdings.append(
            Holding(
                symbol=pos.symbol,
                account=mask_label(pos.account) or "",
                value=pos.value,
                lots=pos.lots,
                as_of=pos.as_of,
                source=pos.source,
                goal=entry.get("goal") or (account or {}).get("goal"),
                sleeve=entry.get("sleeve"),
                tax_type=(account or {}).get("tax_type"),
                tag=entry.get("tag"),
                asset_class=entry.get("asset_class"),
                owner_role=(account or {}).get("owner_role"),
                mapped=bool(entry),
                status=_holding_status(pos, account, inputs.as_of),
            )
        )
    return holdings, out_of_scope


def _group(name: str, members: list[Holding], total: float | None) -> Group:
    known = [h.value for h in members if h.value is not None]
    value = round(sum(known), 2) if known else None
    return Group(
        name=name,
        value=value,
        weight=round(value / total, 6) if value is not None and total else None,
        holdings=len(members),
        unknown_values=len(members) - len(known),
        symbols=sorted({h.symbol for h in members}),
        status=worst(h.status for h in members),
    )


def _aggregate(
    holdings: list[Holding], group_by: str, *, base: Rollup | Inputs
) -> Rollup:
    known = [h.value for h in holdings if h.value is not None]
    total = round(sum(known), 2) if known else None
    by: dict[str, list[Holding]] = {}
    for h in holdings:
        by.setdefault(h.bucket(group_by), []).append(h)
    groups = sorted(
        (_group(n, m, total) for n, m in by.items() if n != UNASSIGNED),
        key=lambda g: (-(g.value or 0.0), g.name),
    )
    unassigned = _group(UNASSIGNED, by[UNASSIGNED], total) if UNASSIGNED in by else None
    if isinstance(base, Rollup):
        return replace(base, group_by=group_by, groups=groups, unassigned=unassigned)
    config_status = _config_status(base)
    positions_status = (
        base.store_status
        if base.store_status != "ok"
        else ("unknown" if base.positions_as_of is None and not holdings else "ok")
    )
    status = worst([config_status, positions_status] + [h.status for h in holdings])
    return Rollup(
        group_by=group_by,
        as_of=base.as_of,
        status=status,
        config_status=config_status,
        config_version=base.config_version,
        config_as_of=base.config_as_of,
        positions_as_of=base.positions_as_of,
        holdings=holdings,
        groups=groups,
        unassigned=unassigned,
        total_value=total,
        bank_accounts_unmapped=base.bank_accounts_unmapped,
        notes=list(base.notes),
    )


def build(inputs: Inputs, group_by: str = "goal", account_scope: str = "all") -> Rollup:
    """Pure rollup of some inputs on one pivot (no store access)."""
    dim = check_dimension(group_by)
    holdings, out_of_scope = assign(inputs, account_scope)
    result = _aggregate(holdings, dim, base=inputs)
    result.out_of_scope = out_of_scope
    if out_of_scope:
        result.notes.append(f"{out_of_scope} holdings outside the account scope")
    return result


def compute(
    target: Any,
    *,
    group_by: str = "goal",
    as_of: str,
    household_id: str = "",
    account_scope: str = "all",
) -> Rollup:
    """Read the store and roll up on ``group_by`` (see the module docstring)."""
    dim, scope = check_dimension(group_by), check_scope(account_scope)
    result = build(load(target, as_of=as_of, household_id=household_id), dim, scope)
    LOG.info(
        "pm rollup %s: %d groups, %d holdings, %d unassigned, %d unmapped, v%s",
        dim,
        len(result.groups),
        len(result.holdings),
        result.unassigned.holdings if result.unassigned else 0,
        len(result.unmapped),
        result.config_version,
    )
    return result
