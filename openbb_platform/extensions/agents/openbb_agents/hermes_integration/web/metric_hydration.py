"""Metric references and private value hydration for the sidecar (#1343 T02).

``run_metrics`` lists, for one owned run, the private metrics that exist as
``{artifact_id, field, ref, handle}``: ``ref`` is the evidence projection's
``[[metric:run_…:art_…:field]]`` for the same run (so a model reference maps
to a handle) and ``handle`` is a short-lived metric token
(:mod:`.metric_tokens`). Neither carries a value.

``hydrate`` resolves handles to exact values for the configured principal
only: token checks first, then run ownership (``run_not_found``), artifact
membership (``artifact_missing``) and the value (``metric_unavailable``).
Values leave only in the hydrate response body; nothing here logs.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from ..projection import ProjectionDenied, load_projection_key, opaque_id
from . import metric_tokens
from .private_metrics import PrivateMetricError, PrivateMetricStore

if TYPE_CHECKING:
    from .backend import StoryBackend

MAX_HANDLES = 32


def _key() -> bytes:
    try:
        return load_projection_key()
    except ProjectionDenied as exc:
        raise PrivateMetricError(exc.reason) from exc


def run_metrics(
    *,
    principal: str,
    run_id: str,
    artifact_ids: Iterable[str],
    store: PrivateMetricStore | None,
    now: int,
) -> dict[str, Any]:
    """``{"metrics": [...]}`` for the run card, or ``{"metrics_state": code}``."""
    if store is None:
        return {"metrics_state": "metric_store_unconfigured"}
    try:
        key = _key()
        stored = store.fields(principal, run_id)
    except PrivateMetricError as exc:
        return {"metrics_state": exc.code}
    owned = set(artifact_ids)
    run_ref = opaque_id("run", run_id, key)
    metrics = [
        {
            "artifact_id": artifact_id,
            "field": field,
            "ref": f"[[metric:{run_ref}:{opaque_id('art', artifact_id, key)}:{field}]]",
            "handle": metric_tokens.issue(
                principal, run_id, artifact_id, field, key=key, now=now
            ),
        }
        for artifact_id, field in stored
        if artifact_id in owned
    ]
    return {"metrics": metrics}


def _denied(code: str) -> dict[str, str]:
    return {"status": "denied", "code": code}


def hydrate(
    handles: Iterable[str],
    *,
    principal: str,
    backend: StoryBackend,
    store: PrivateMetricStore,
    now: int,
) -> list[dict[str, str]]:
    """Resolve each handle to ``ok`` + exact value or ``denied`` + code."""
    key = _key()
    owned: dict[str, set[str] | None] = {}
    results: list[dict[str, str]] = []
    for handle in handles:
        try:
            claim = metric_tokens.verify(handle, principal, key=key, now=now)
        except metric_tokens.TokenDenied as exc:
            results.append(_denied(exc.code))
            continue
        if claim.run_id not in owned:
            try:
                owned[claim.run_id] = backend.owned_artifacts(claim.run_id)
            except PrivateMetricError as exc:
                results.append(_denied(exc.code))
                continue
        artifacts = owned[claim.run_id]
        if artifacts is None:
            results.append(_denied("run_not_found"))
            continue
        if claim.artifact_id not in artifacts:
            results.append(_denied("artifact_missing"))
            continue
        try:
            value = store.get(principal, claim.run_id, claim.artifact_id, claim.field)
        except PrivateMetricError as exc:
            results.append(_denied(exc.code))
            continue
        if value is None:
            results.append(_denied("metric_unavailable"))
            continue
        results.append(
            {
                "status": "ok",
                "run_id": claim.run_id,
                "artifact_id": claim.artifact_id,
                "field": claim.field,
                "value": value,
            }
        )
    return results


__all__ = ["MAX_HANDLES", "hydrate", "run_metrics"]
