"""Capability-by-capability backend cutover policy (#1358, HFP-P18).

Each consumer of simulation results (``backtest.run``, ``story.backtest``,
``techtrade.validate_plan``, the story paper books, ...) asks for one
capability (``run``, ``sweep``, ``validate``, ``tearsheet``, ``reconcile``,
``paper_fill``). The reviewed policy file ``cutover_policy.json`` next to this
module decides, per ``(consumer, capability)``:

- the default backend (``legacy`` until the capability is qualified by recorded
  evidence; ``nautilus`` as a default is refused without that evidence);
- whether Nautilus may be requested at all (``opt_in``) or not (``unavailable``);
- the operator rollback switch (``rollback``): legacy by default and any
  Nautilus request fails closed.

The policy is configuration, changed only by a reviewed commit (its sha256 is
pinned by a test and recorded on every result). No environment variable can
change a decision: the old ``OPENBB_BACKTEST_DEFAULT_BACKEND`` setting may only
say ``legacy``. A refused request raises :class:`CutoverPolicyError` and never
runs the legacy engine in its place.

The consumer is set in code with :func:`consumer_scope` (a context variable),
never from a request body, so a caller cannot pick a more permissive consumer.
The outermost scope wins.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from openbb_backtest.errors import CutoverPolicyError
from openbb_backtest.models import BackendSelection, BackendSource
from openbb_backtest.settings import DEFAULT_SETTINGS

POLICY_PATH = Path(__file__).with_name("cutover_policy.json")

Capability = Literal["run", "sweep", "validate", "tearsheet", "reconcile", "paper_fill"]

_CONSUMER: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "openbb_backtest_consumer", default=None
)


class PolicyEntry(BaseModel):
    """One reviewed ``(consumer, capability)`` decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    consumer: str
    capability: Capability
    nautilus: Literal["opt_in", "unavailable"]
    default: Literal["legacy", "nautilus"] = "legacy"
    qualified: bool = False
    evidence: tuple[str, ...] = ()
    rollback: bool = False
    note: str = ""

    @model_validator(mode="after")
    def _consistent(self) -> PolicyEntry:
        key = f"{self.consumer}/{self.capability}"
        if self.qualified and not self.evidence:
            raise ValueError(f"{key}: qualified needs recorded evidence")
        if self.capability == "paper_fill" and self.nautilus != "unavailable":
            raise ValueError(
                f"{key}: a Nautilus paper capability needs separate approved scope"
            )
        if self.default == "nautilus":
            if not self.qualified:
                raise ValueError(f"{key}: default nautilus needs qualified evidence")
            if self.nautilus != "opt_in":
                raise ValueError(f"{key}: default nautilus but nautilus unavailable")
        return self


class CutoverPolicy(BaseModel):
    """The whole reviewed policy file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    description: str = ""
    entries: tuple[PolicyEntry, ...]

    @model_validator(mode="after")
    def _unique(self) -> CutoverPolicy:
        keys = [(e.consumer, e.capability) for e in self.entries]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate (consumer, capability) entries")
        if not keys:
            raise ValueError("empty policy")
        return self

    def entry(self, consumer: str, capability: str) -> PolicyEntry | None:
        """Return the entry for ``(consumer, capability)``, if any."""
        for item in self.entries:
            if item.consumer == consumer and item.capability == capability:
                return item
        return None


def policy_sha256(data: object) -> str:
    """sha256 of the canonical JSON (sorted keys, compact) of ``data``."""
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_policy(path: Path) -> tuple[CutoverPolicy, str]:
    """Load and validate a policy file; any defect fails closed."""
    try:
        data = json.loads(path.read_text("utf-8"))
        return CutoverPolicy.model_validate(data), policy_sha256(data)
    except OSError as exc:
        # Never interpolate the OSError itself: it carries the absolute path.
        detail = exc.strerror or type(exc).__name__
        raise CutoverPolicyError(
            f"cutover policy {path.name} cannot be read: {detail}"
            f" (errno {exc.errno})",
            reason="policy_invalid",
        ) from exc
    except (ValueError, ValidationError) as exc:
        raise CutoverPolicyError(
            f"cutover policy {path.name} is invalid: {exc}", reason="policy_invalid"
        ) from exc


@lru_cache(maxsize=4)
def _cached_policy(path: Path, mtime_ns: int, size: int) -> tuple[CutoverPolicy, str]:
    """Load once per file state; the stat pair is only the cache key."""
    del mtime_ns, size
    return load_policy(path)


def active_policy() -> tuple[CutoverPolicy, str]:
    """Return the packaged reviewed policy and the sha256 of what was loaded.

    The cache is keyed by the file's ``(st_mtime_ns, st_size)``, so an edited
    file (for example an operator rollback) is re-read on the next decision
    without a process restart; the returned sha256 is that of the loaded file.
    """
    try:
        stat = POLICY_PATH.stat()
    except OSError as exc:
        raise CutoverPolicyError(
            f"cutover policy {POLICY_PATH.name} cannot be read:"
            f" {exc.strerror or type(exc).__name__} (errno {exc.errno})",
            reason="policy_invalid",
        ) from exc
    return _cached_policy(POLICY_PATH, stat.st_mtime_ns, stat.st_size)


@contextmanager
def consumer_scope(consumer: str) -> Iterator[None]:
    """Mark the calling consumer for backend selection; the outermost wins."""
    if _CONSUMER.get() is not None:
        yield
        return
    token = _CONSUMER.set(consumer)
    try:
        yield
    finally:
        _CONSUMER.reset(token)


def current_consumer() -> str | None:
    """Return the consumer set by the outermost :func:`consumer_scope`, if any."""
    return _CONSUMER.get()


def decide(
    consumer: str,
    capability: str,
    requested: str | None,
    source: BackendSource,
) -> BackendSelection:
    """Apply the reviewed policy to one request; refuse rather than fall back.

    ``requested`` is the explicit backend (``legacy``/``nautilus``) or ``None``
    for the policy default (``source`` must then be ``default``).
    """
    if DEFAULT_SETTINGS.default_backend.strip().lower() != "legacy":
        raise CutoverPolicyError(
            "default_backend may only be 'legacy'; defaults change only through"
            " the reviewed cutover policy.",
            reason="unreviewed_default_override",
        )
    policy, sha = active_policy()
    entry = policy.entry(consumer, capability)
    if entry is None:
        raise CutoverPolicyError(
            f"no reviewed cutover entry for consumer '{consumer}' capability"
            f" '{capability}'.",
            reason="unknown_consumer",
        )
    key = f"{consumer}/{capability}"
    default = "legacy" if entry.rollback else entry.default
    backend = default if requested is None else requested
    if backend == "nautilus":
        if entry.rollback:
            raise CutoverPolicyError(
                f"{key} is rolled back to legacy by the operator; the nautilus"
                " backend is refused (legacy is not used in its place).",
                reason="capability_rolled_back",
            )
        if entry.nautilus != "opt_in":
            raise CutoverPolicyError(
                f"{key} has no nautilus capability ({entry.note or 'unavailable'})",
                reason="capability_unavailable",
            )
    return BackendSelection(
        backend=backend,  # type: ignore[arg-type]
        source=source,
        consumer=consumer,
        capability=capability,
        policy_sha256=sha,
        rollback=entry.rollback,
    )
