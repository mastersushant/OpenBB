"""Reusable client for the import-wizard HTTP API (#1519).

The CLI (:mod:`openbb_import_client.cli`) and the MCP server (#1520) share
this module. It talks to the HTTPS gateway path (``.../import``) with the
same bearer token as the Workspace wizard.

Security rules kept here, not in the callers:

* The token is read from the file named by ``OPENBB_IMPORT_TOKEN_FILE``. It
  is never accepted from argv or a plain environment variable, never shown by
  ``repr``, and scrubbed from every error message.
* Plain ``http`` is allowed only for a loopback host. URLs with userinfo, a
  query or a fragment are refused, and errors name only the request path.
* Proxies are never used: ``HTTP(S)_PROXY`` is ignored (an empty
  ``ProxyHandler``), so the bearer token cannot be sent to a proxy in
  cleartext. Reach the gateway directly or through a trusted tunnel.
* Redirects are never followed, so the ``Authorization`` header cannot be
  forwarded to another host.
* Account labels are masked with the shared all-digits rule before they leave
  this module; summaries carry counts, hashes and reasons, never row content.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

LOG = logging.getLogger("openbb_import_client")

ENV_URL = "OPENBB_IMPORT_URL"
ENV_TOKEN_FILE = "OPENBB_IMPORT_TOKEN_FILE"  # noqa: S105  # nosec B105
ENV_CA_BUNDLE = "OPENBB_IMPORT_CA_BUNDLE"

EXIT_OK = 0
EXIT_VALIDATION = 2
EXIT_AUTH = 3
EXIT_UNAVAILABLE = 4

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_TOKEN_BYTES = 4096
MAX_MESSAGE_LEN = 200

SOURCES = {
    "fidelity-positions": "fidelity:positions",
    "fidelity-lots": "fidelity:lots",
    "fidelity-history": "fidelity:activity",
    "bofa-checking": "bofa:checking",
    "bofa-card": "bofa:credit_card",
}
TEMPLATE_PREFIX = "template:"
PENDING_STATES = frozenset({"queued", "running"})
QUARANTINE_STATES = frozenset({"failed", "rejected"})

_DIGIT = re.compile(r"\d")
_KIND = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DOCUMENT = re.compile(r"^[a-z]+:[a-z0-9_]{1,64}$")
_UPLOAD_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


# ---- errors ------------------------------------------------------------------


class ImportClientError(Exception):
    """Base error; ``exit_code`` is the CLI exit code."""

    exit_code = EXIT_VALIDATION


class ValidationError(ImportClientError):
    """Bad input, validation failure, quarantine or unknown upload (exit 2)."""

    exit_code = EXIT_VALIDATION


class AuthError(ImportClientError):
    """Missing or rejected token (exit 3)."""

    exit_code = EXIT_AUTH


class UnavailableError(ImportClientError):
    """Gateway, service or evidence store unreachable or not ready (exit 4)."""

    exit_code = EXIT_UNAVAILABLE


# ---- masking (mirrors portfolio_utils.import_wizard.masking) -----------------


def mask_label(label: str) -> str:
    """Return ``label`` when it has at most 4 numerals, else ``Account (****NNNN)``.

    Numerals are counted over the whole label, so separators cannot hide a
    number (``4111-1111-1111-1111``, ``1234 5678``, ``1.234.567``).
    """
    nums = "".join(_DIGIT.findall(label or ""))
    if len(nums) <= 4:
        return label or ""
    return f"Account (****{nums[-4:]})"


def resolve_source(source: str) -> str:
    """Map a CLI ``--source`` to the wizard's ``institution:doc_type``."""
    text = (source or "").strip()
    if text in SOURCES:
        return SOURCES[text]
    if text.startswith(TEMPLATE_PREFIX):
        kind = text[len(TEMPLATE_PREFIX) :]
        if _KIND.match(kind):
            return f"owner:{kind}"
        raise ValidationError(
            "template source needs a kind, e.g. template:holding_map_csv"
        )
    if _DOCUMENT.match(text):
        return text  # explicit institution:doc_type (e.g. bofa:savings)
    choices = ", ".join([*SOURCES, "template:<kind>"])
    raise ValidationError(f"unknown source; choose one of: {choices}")


# ---- configuration -----------------------------------------------------------


@dataclass(frozen=True)
class ClientConfig:
    """Connection settings. The token is excluded from ``repr``."""

    base_url: str
    token: str = field(repr=False)
    ca_bundle: str | None = None
    timeout: float = 30.0


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_base_url(url: str) -> str:
    text = (url or "").strip().rstrip("/")
    if not text:
        raise ValidationError(f"set {ENV_URL} or pass --url (e.g. https://host/import)")
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in {"https", "http"} or not parts.hostname:
        raise ValidationError("base URL must be https://host/path")
    if parts.username or parts.password or "@" in parts.netloc:
        raise ValidationError("base URL must not carry credentials")
    if parts.query or parts.fragment:
        raise ValidationError("base URL must not carry a query or fragment")
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise ValidationError("plain http is allowed only for a loopback host")
    return text


def read_token(path: str) -> str:
    """Read the bearer token from ``path`` (stripped; never logged)."""
    if not path:
        raise AuthError(f"set {ENV_TOKEN_FILE} to the token file path")
    try:
        raw = Path(path).read_bytes()[: MAX_TOKEN_BYTES + 1]
    except OSError:
        raise AuthError("token file is not readable") from None
    if len(raw) > MAX_TOKEN_BYTES:
        raise AuthError("token file is too large")
    try:
        token = raw.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        raise AuthError("token file is not valid UTF-8 text") from None
    if not token or any(c.isspace() for c in token):
        raise AuthError("token file is empty or malformed")
    return token


def load_config(
    base_url: str | None = None,
    ca_bundle: str | None = None,
    timeout: float = 30.0,
    env: Mapping[str, str] | None = None,
) -> ClientConfig:
    """Build a :class:`ClientConfig` from flags, falling back to the environment."""
    env = os.environ if env is None else env
    url = _check_base_url(base_url or env.get(ENV_URL, ""))
    token = read_token(env.get(ENV_TOKEN_FILE, ""))
    ca = ca_bundle or env.get(ENV_CA_BUNDLE) or None
    if ca and not Path(ca).is_file():
        raise ValidationError("CA bundle file not found")
    return ClientConfig(base_url=url, token=token, ca_bundle=ca, timeout=timeout)


# ---- HTTP --------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(  # type: ignore[no-untyped-def]  # noqa: PLR0913
        self, req, fp, code, msg, headers, newurl
    ):  # pylint: disable=too-many-positional-arguments,too-many-arguments
        return None  # never follow: the Authorization header must stay put


class ImportClient:
    """Thin, typed client for the import-wizard API."""

    def __init__(self, config: ClientConfig) -> None:
        """Create a client; no request is made until a method is called."""
        self.config = config
        context = None
        if config.base_url.startswith("https"):
            try:
                context = ssl.create_default_context(cafile=config.ca_bundle)
            except (ssl.SSLError, OSError, ValueError, UnicodeError):
                raise ValidationError("CA bundle is not a readable PEM file") from None
        # Empty ProxyHandler: never route the bearer token through a proxy.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
            _NoRedirect(),
        )

    # -- plumbing ----------------------------------------------------------

    def _clean(self, text: Any) -> str:
        out = str(text or "")[:MAX_MESSAGE_LEN]
        if self.config.token:
            out = out.replace(self.config.token, "***")
        return out.replace(self.config.base_url, "<gateway>")

    def _server_message(self, raw: bytes) -> str:
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return ""
        if not isinstance(body, dict):
            return ""
        msg = body.get("message")
        if not msg:
            detail = body.get("detail")
            msg = detail.get("message") if isinstance(detail, dict) else detail
        return self._clean(msg if isinstance(msg, str) else "")

    def _request(
        self, method: str, path: str, payload: Any = None, *, text: bool = False
    ) -> Any:
        url = self.config.base_url + path
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)  # noqa: S310
        req.add_header("Authorization", f"Bearer {self.config.token}")
        req.add_header("Accept", "application/json, text/plain, */*")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        LOG.debug("%s %s", method, path)
        try:
            with self._opener.open(req, timeout=self.config.timeout) as res:
                raw = res.read()
                status = res.status
        except urllib.error.HTTPError as exc:
            self._raise_for(exc.code, exc.read() if exc.fp else b"", method, path)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            kind = type(getattr(exc, "reason", exc)).__name__
            LOG.debug("%s %s failed: %s", method, path, kind)
            raise UnavailableError(
                f"cannot reach the import gateway ({kind})"
            ) from None
        LOG.debug("%s %s -> %d", method, path, status)
        if text:
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                raise UnavailableError(
                    "gateway answered with a non-UTF-8 body"
                ) from None
        try:
            return json.loads(raw or b"null")
        except ValueError:
            raise UnavailableError("gateway answered with a non-JSON body") from None

    def _raise_for(self, code: int, raw: bytes, method: str, path: str) -> NoReturn:
        LOG.debug("%s %s -> %d", method, path, code)
        msg = self._server_message(raw)
        if code in (401, 403):
            raise AuthError("the import gateway rejected the token")
        if 300 <= code < 400:
            raise UnavailableError("the import gateway answered with a redirect")
        if code in (502, 503, 504) or code >= 500:
            raise UnavailableError(
                f"import service unavailable ({code}){': ' + msg if msg else ''}"
            )
        if code == 404:
            raise ValidationError(msg or f"not found: {path}")
        raise ValidationError(msg or f"request refused ({code})")

    # -- API ---------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """``GET /health`` (open path; 503 when the evidence store is down)."""
        return self._request("GET", "/health")

    def upload(
        self,
        path: str | Path,
        source: str,
        owner: str = "",
        account_label: str = "",
        as_of: str = "",
    ) -> str:
        """Upload ``path`` for ``source``; return the new upload id."""
        document = resolve_source(source)
        file_path = Path(path)
        if not file_path.is_file():
            raise ValidationError("file not found")
        size = file_path.stat().st_size
        if size > MAX_UPLOAD_BYTES:
            raise ValidationError(f"file larger than the {MAX_UPLOAD_BYTES} byte limit")
        data = file_path.read_bytes()
        body = {
            "document": document,
            "owner": owner,
            "account_label": account_label,
            "as_of": as_of,
            "file": {
                "name": file_path.name,
                "size": len(data),
                "data": base64.b64encode(data).decode("ascii"),
            },
        }
        res = self._request("POST", "/upload", body)
        upload_id = str((res or {}).get("upload_id") or "")
        if not _UPLOAD_ID.match(upload_id):
            raise UnavailableError("gateway did not return an upload id")
        LOG.info("uploaded %s (%d bytes)", upload_id, len(data))
        return upload_id

    def summary(self, upload_id: str) -> dict[str, Any]:
        """Return counts, hashes, masked label and reasons for one upload."""
        uid = _check_upload_id(upload_id)
        body = self._request("GET", f"/api/uploads/{uid}/summary")
        if not isinstance(body, dict):
            raise UnavailableError("unexpected summary shape")
        return mask_summary(body)

    def wait(
        self, upload_id: str, timeout: float = 60.0, interval: float = 0.5
    ) -> dict[str, Any]:
        """Poll :meth:`summary` until validation has finished (or ``timeout``)."""
        deadline = time.monotonic() + timeout
        while True:
            body = self.summary(upload_id)
            if body.get("state") not in PENDING_STATES or time.monotonic() >= deadline:
                return body
            time.sleep(interval)

    def status(self) -> list[dict[str, Any]]:
        """Every upload, newest first (masked accounts, no file contents)."""
        rows = self._request("GET", "/w/queue")
        if not isinstance(rows, list):
            raise UnavailableError("unexpected status shape")
        return [mask_row(r) for r in rows if isinstance(r, dict)]

    def accept(self, upload_id: str) -> dict[str, Any]:
        """Accept a validated upload; refuses anything not awaiting review."""
        current = self.summary(upload_id)
        state = current.get("state", "")
        if not current.get("ready_to_accept"):
            if state in PENDING_STATES:
                raise ValidationError(
                    f"upload is {state}: wait for validation, then run preview"
                )
            if state == "completed":
                raise ValidationError("upload is already accepted (see receipts)")
            raise ValidationError(
                f"upload is {state or 'unknown'}, not awaiting review; "
                "only a previewed upload that passed validation can be accepted"
            )
        res = self._request(
            "POST", "/decide", {"upload_id": current["upload_id"], "accept": True}
        )
        message = self._clean((res or {}).get("message", ""))
        return {
            "upload_id": current["upload_id"],
            "message": message,
            "sha256": current.get("sha256", ""),
        }

    def receipts(self) -> list[dict[str, Any]]:
        """Accepted-upload receipts (counts and hash prefixes only)."""
        rows = self._request("GET", "/w/history")
        if not isinstance(rows, list):
            raise UnavailableError("unexpected receipts shape")
        return [r for r in rows if isinstance(r, dict)]

    def templates(self) -> list[dict[str, str]]:
        """Owner-input templates the wizard accepts (``template:<kind>``)."""
        rows = self._request("GET", "/api/templates")
        if not isinstance(rows, list):
            raise UnavailableError("unexpected templates shape")
        return [
            r
            for r in rows
            if isinstance(r, dict) and _KIND.match(str(r.get("kind", "")))
        ]

    def template(self, kind: str) -> str:
        """Blank copy of one template."""
        if not _KIND.match(kind or ""):
            raise ValidationError("invalid template kind")
        return self._request("GET", f"/api/templates/{kind}", text=True)


def _check_upload_id(upload_id: str) -> str:
    uid = (upload_id or "").strip()
    if not _UPLOAD_ID.match(uid):
        raise ValidationError("invalid upload id")
    return uid


def mask_row(row: dict[str, Any]) -> dict[str, Any]:
    """Copy of a status row with the account label masked."""
    out = dict(row)
    if "account" in out:
        out["account"] = mask_label(str(out["account"] or ""))
    return out


def mask_summary(body: dict[str, Any]) -> dict[str, Any]:
    """Copy of a summary with labels and reasons masked (defence in depth)."""
    out = mask_row(body)
    out.pop("records", None)
    out.pop("source", None)
    reasons = out.get("reasons") or {}
    out["reasons"] = (
        {mask_label(str(k)): v for k, v in reasons.items()}
        if isinstance(reasons, dict)
        else {}
    )
    out["reason"] = mask_label(str(out.get("reason") or ""))
    out["messages"] = [mask_label(str(m)) for m in out.get("messages") or []]
    return out
