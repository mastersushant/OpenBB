"""Machine-private exact metric values for the HFP run card (#1343 T02).

Exact private values (for example a portfolio total) never live in story
artifacts: ``story_artifact_read`` is a Hermes-activatable MCP tool, so the
model could read them. They live in this separate SQLite table,
``hfp_private_metrics``, keyed by ``(principal, run_id, artifact_id, field)``.
Deterministic local services write it with :meth:`PrivateMetricStore.put`;
only the HFP sidecar's ``POST /metrics/hydrate`` reads it, for a verified
metric token (:mod:`.metric_tokens`). No MCP route imports this module.

The store path comes from :data:`STORE_ENV` (absolute) or defaults to a
per-user file under ``~/.openbb_platform``. The resolved path must sit outside
the repository and outside every git work tree, else :class:`PrivateMetricError`
(``metric_store_in_repo``). Error codes never carry the path.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from ..projection import METRIC_NAMES
from .bundle import inside_git_tree

STORE_ENV = "HFP_PRIVATE_METRIC_STORE"
DEFAULT_FILE_NAME = "hfp_private_metrics.sqlite"
MAX_VALUE_CHARS = 64
TABLE = "hfp_private_metrics"

_ID = re.compile(r"[0-9a-f]{32}")
_VALUE = re.compile(r"[ -~]{1,64}")  # printable ASCII, bounded


class PrivateMetricError(Exception):
    """A closed-vocabulary store failure; ``code`` never names a path or value."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def default_store_path() -> Path:
    """Per-user default, outside any checkout."""
    return Path.home() / ".openbb_platform" / DEFAULT_FILE_NAME


def _repo_root() -> Path | None:
    here = Path(__file__).resolve()
    return next((p for p in here.parents if (p / ".git").exists()), None)


def resolve_store_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve and validate the store path (fail closed, no path in errors)."""
    source = os.environ if env is None else env
    raw = source.get(STORE_ENV, "").strip()
    path = Path(raw) if raw else default_store_path()
    if not path.is_absolute():
        raise PrivateMetricError("metric_store_unconfigured")
    resolved = path.resolve()
    root = _repo_root()
    if root is not None and resolved.is_relative_to(root):
        raise PrivateMetricError("metric_store_in_repo")
    if inside_git_tree(resolved.parent):
        raise PrivateMetricError("metric_store_in_repo")
    return resolved


def _check_key(run_id: str, artifact_id: str, field: str) -> None:
    if _ID.fullmatch(run_id) is None or _ID.fullmatch(artifact_id) is None:
        raise PrivateMetricError("metric_id_invalid")
    if field not in METRIC_NAMES:
        raise PrivateMetricError("field_not_allowlisted")


class PrivateMetricStore:
    """Exact private metric values for one deployment."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS hfp_private_metrics ("
                    " principal TEXT NOT NULL, run_id TEXT NOT NULL,"
                    " artifact_id TEXT NOT NULL, field TEXT NOT NULL,"
                    " value TEXT NOT NULL,"
                    " PRIMARY KEY (principal, run_id, artifact_id, field))"
                )
        except (OSError, sqlite3.Error) as exc:
            raise PrivateMetricError("metric_store_unavailable") from exc

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PrivateMetricStore:
        """Open the store named by :data:`STORE_ENV` (or the per-user default)."""
        return cls(resolve_store_path(env))

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def put(  # pylint: disable=too-many-arguments
        self,
        principal: str,
        run_id: str,
        artifact_id: str,
        field: str,
        value: str | float,
    ) -> None:
        """Write one exact value (deterministic local services only)."""
        if not principal:
            raise PrivateMetricError("principal_required")
        _check_key(run_id, artifact_id, field)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise PrivateMetricError("metric_value_invalid")
        text = value if isinstance(value, str) else repr(value)
        if _VALUE.fullmatch(text) is None:
            raise PrivateMetricError("metric_value_invalid")
        try:
            with self._connect() as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO hfp_private_metrics VALUES (?, ?, ?, ?, ?)",
                    (principal, run_id, artifact_id, field, text),
                )
        except sqlite3.Error as exc:
            raise PrivateMetricError("metric_store_unavailable") from exc

    def get(
        self, principal: str, run_id: str, artifact_id: str, field: str
    ) -> str | None:
        """Exact value of one metric of this principal, else ``None``."""
        _check_key(run_id, artifact_id, field)
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT value FROM hfp_private_metrics WHERE principal = ? AND run_id = ?"
                    " AND artifact_id = ? AND field = ?",
                    (principal, run_id, artifact_id, field),
                ).fetchone()
        except sqlite3.Error as exc:
            raise PrivateMetricError("metric_store_unavailable") from exc
        return None if row is None else str(row[0])

    def fields(self, principal: str, run_id: str) -> list[tuple[str, str]]:
        """``(artifact_id, field)`` pairs stored for one run (no values)."""
        if _ID.fullmatch(run_id) is None:
            return []
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT artifact_id, field FROM hfp_private_metrics"
                    " WHERE principal = ? AND run_id = ?"
                    " ORDER BY artifact_id, field",
                    (principal, run_id),
                ).fetchall()
        except sqlite3.Error as exc:
            raise PrivateMetricError("metric_store_unavailable") from exc
        return [(str(a), str(f)) for a, f in rows if str(f) in METRIC_NAMES]


__all__ = [
    "DEFAULT_FILE_NAME",
    "MAX_VALUE_CHARS",
    "PrivateMetricError",
    "PrivateMetricStore",
    "STORE_ENV",
    "default_store_path",
    "resolve_store_path",
]
