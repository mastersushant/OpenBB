"""Principal-bound metric tokens for private value hydration (#1343 T02).

Token grammar: ``mt1.<run_id>.<artifact_id>.<field>.<exp>.<mac>`` where
``run_id`` / ``artifact_id`` are the 32-hex server IDs, ``field`` is one of
:data:`~..projection.METRIC_NAMES`, ``exp`` is unix seconds and ``mac`` is
HMAC-SHA256 over ``principal, run_id, artifact_id, field, exp`` under a subkey
derived from the projection key (:func:`~..projection.load_projection_key`,
domain-separated; no new secret source). The principal is bound by the MAC,
never carried in the token, so a token minted for one principal is
``token_invalid`` for every other.

Verification order: grammar (``token_malformed``) -> field vocabulary
(``field_not_allowlisted``) -> MAC (``token_invalid``) -> expiry
(``token_expired``) -> TTL bound (``token_invalid``). A token carries IDs and a
field name only, never a value.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass

from ..projection import METRIC_NAMES, MIN_KEY_BYTES

PREFIX = "mt1"
DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 900
MAX_TOKEN_CHARS = 200
_DOMAIN = b"hfp-metric-token-v1"
_TOKEN_RE = re.compile(
    r"mt1\.(?P<run>[0-9a-f]{32})\.(?P<art>[0-9a-f]{32})"
    r"\.(?P<field>[a-z]+(?:_[a-z]+)*)\.(?P<exp>[0-9]{1,12})\.(?P<mac>[0-9a-f]{64})"
)
_ID_RE = re.compile(r"[0-9a-f]{32}")


class TokenDenied(Exception):
    """Closed-vocabulary denial; ``code`` never names the token or a value."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class MetricClaim:
    """What a verified token grants: one metric of one run artifact."""

    run_id: str
    artifact_id: str
    field: str
    exp: int


def _subkey(key: bytes) -> bytes:
    if len(key) < MIN_KEY_BYTES:
        raise TokenDenied("projection_key_unconfigured")
    return hmac.new(key, _DOMAIN, hashlib.sha256).digest()


def _mac(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    key: bytes, principal: str, run_id: str, artifact_id: str, field: str, exp: int
) -> str:
    message = "\x00".join((principal, run_id, artifact_id, field, str(exp)))
    return hmac.new(_subkey(key), message.encode(), hashlib.sha256).hexdigest()


def issue(  # pylint: disable=too-many-arguments
    principal: str,
    run_id: str,
    artifact_id: str,
    field: str,
    *,
    key: bytes,
    now: int,
    ttl: int = DEFAULT_TTL_SECONDS,
) -> str:
    """Mint a token for one metric of one run artifact of ``principal``."""
    if not principal:
        raise ValueError("principal required")
    if _ID_RE.fullmatch(run_id) is None or _ID_RE.fullmatch(artifact_id) is None:
        raise ValueError("ids must be 32-hex server ids")
    if field not in METRIC_NAMES:
        raise ValueError("field not allowlisted")
    if not 0 < ttl <= MAX_TTL_SECONDS:
        raise ValueError("ttl out of range")
    exp = int(now) + int(ttl)
    mac = _mac(key, principal, run_id, artifact_id, field, exp)
    return f"{PREFIX}.{run_id}.{artifact_id}.{field}.{exp}.{mac}"


def verify(token: object, principal: str, *, key: bytes, now: int) -> MetricClaim:
    """Return the claim of a valid token for ``principal`` or raise :class:`TokenDenied`."""
    if not isinstance(token, str) or len(token) > MAX_TOKEN_CHARS:
        raise TokenDenied("token_malformed")
    match = _TOKEN_RE.fullmatch(token)
    if match is None:
        raise TokenDenied("token_malformed")
    field = match["field"]
    if field not in METRIC_NAMES:
        raise TokenDenied("field_not_allowlisted")
    exp = int(match["exp"])
    expected = _mac(key, principal, match["run"], match["art"], field, exp)
    if not principal or not hmac.compare_digest(expected, match["mac"]):
        raise TokenDenied("token_invalid")
    if exp <= int(now):
        raise TokenDenied("token_expired")
    if exp - int(now) > MAX_TTL_SECONDS:
        raise TokenDenied("token_invalid")
    return MetricClaim(
        run_id=match["run"], artifact_id=match["art"], field=field, exp=exp
    )


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "MAX_TTL_SECONDS",
    "MetricClaim",
    "PREFIX",
    "TokenDenied",
    "issue",
    "verify",
]
