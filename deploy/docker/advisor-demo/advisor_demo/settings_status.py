"""Read-only Settings & Health status views (#1515 AC-24).

Served at ``GET /ops/settings/{access,models,backup,feedback}`` behind the
advisor-demo bearer token (see :mod:`.access`) and used by the widgets
``adv_set_access``, ``adv_set_models``, ``adv_set_backup`` and
``ops_feedback``.

Hard rules:

* Secrets are reported as present (``yes``) or absent (``no``) only. No token,
  key, URL, hostname or credential ever leaves this module, including in
  ``reason`` strings.
* A down dependency yields a row with ``state="unavailable"`` and a fixed
  reason; nothing here raises to the route (never a 500).
* Every free-text string that leaves the module goes through
  :func:`mask_digits` (more than 4 numerals in total: all but the last 4 are
  masked, separators ignored).

Sources:

* access: this service's own token, the LiteLLM key file and the Gitea
  feedback token (presence only), plus an anonymous probe of each other
  stack backend (the status code alone: gated, open or failing closed) and
  SitePing's ``/health`` ``gitea`` flag.
* models: ``ADVISOR_AGENT_MODEL`` / ``ADVISOR_AGENT_MODE`` and an
  unauthenticated LiteLLM ``/health/liveliness`` probe through the relay
  (``LITELLM_BASE_URL``).
* backup: ``backup-status.log`` written by ``deploy/docker/backup.sh`` in
  ``ADVISOR_BACKUP_STATUS_DIR`` (mounted read-only). Lines are
  ``<UTC ISO time> <ok|failed> <kind>``; ``restore-drill`` lines record drills.
* feedback: the Gitea issues of the SitePing feedback repository, read with
  the SitePing bridge token (``GITEA_TOKEN_FILE``): title, labels, state and
  created date only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import access, llm

LOG = logging.getLogger("advisor_demo.settings")

Row = dict[str, Any]
HttpGet = Callable[[str, dict[str, str], float], tuple[int, bytes]]

TIMEOUT = 4.0
MAX_BODY = 1024 * 1024
UNAVAILABLE = "unavailable"
MAX_LABEL_DIGITS = 4
_DIGIT = re.compile(r"\d")


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would forward ``Authorization`` to it.

    Returning ``None`` makes urllib raise ``HTTPError`` with the 3xx code,
    which ``_default_http_get`` reports as that status (body dropped).
    """

    def redirect_request(  # type: ignore[override]
        self, req, fp, code, msg, headers, newurl
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        return None


def _default_http_get(
    url: str, headers: dict[str, str], timeout: float
) -> tuple[int, bytes]:
    """GET ``url``; (status, body prefix). Raises OSError when unreachable.

    Redirects are refused (a 3xx is returned as-is), so a token never
    travels to another host.
    """
    req = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _RefuseRedirects()
    )
    try:
        with opener.open(
            req, timeout=timeout
        ) as resp:  # nosec B310 - fixed internal URLs
            return int(resp.status), resp.read(MAX_BODY)
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""


# Tests replace this seam; production probes go through urllib.
HTTP_GET: HttpGet = _default_http_get


def _is_redirect(status: int) -> bool:
    return 300 <= status < 400


REDIRECT_REFUSED = "redirected; redirect refused"


def mask_digits(text: str) -> str:
    """Mask all but the last 4 numerals when ``text`` holds more than 4.

    Numerals are counted over the whole string, so separators cannot hide a
    number (``4111-1111-1111-1234`` -> ``****-****-****-1234``).
    """
    total = len(_DIGIT.findall(text or ""))
    if total <= MAX_LABEL_DIGITS:
        return text or ""
    keep_from = total - MAX_LABEL_DIGITS
    out: list[str] = []
    seen = 0
    for char in text:
        if char.isdigit():
            out.append(char if seen >= keep_from else "*")
            seen += 1
        else:
            out.append(char)
    return "".join(out)


def _file_has_value(env_var: str) -> bool:
    """Return True when ``env_var`` names a non-empty file (never read)."""
    path = os.environ.get(env_var, "").strip()
    if not path:
        return False
    try:
        return Path(path).stat().st_size > 0
    except OSError:
        return False


def _yes_no(flag: bool) -> str:
    return "yes" if flag else "no"


# --- access ------------------------------------------------------------------
# name, internal URL (compose service names on openbb-net; never returned),
# whether a 401/403 proves a token is configured (False when the backend
# also rejects anonymous calls without one, e.g. Portfolio's raw positions).
PROBES: tuple[tuple[str, str, bool], ...] = (
    ("Portfolio", "http://portfolio-api:6902/portfolio/positions", False),
    ("Portfolio Intelligence", "http://portfolio-intel-ux:6120/health/details", False),
    ("Document Import", "http://import-wizard:6140/widgets.json", True),
)
SITEPING_HEALTH = "http://siteping:6150/health"


def _probe_row(name: str, url: str, exact: bool) -> Row:
    row: Row = {"connection": name, "token": "unknown", "anonymous": "unknown"}
    try:
        status, _ = HTTP_GET(url, {}, TIMEOUT)
    except (OSError, ValueError):
        return {**row, "state": UNAVAILABLE, "reason": f"{name} unreachable"}
    if status in (401, 403):
        token = "yes" if exact else "unknown"
        return {
            **row,
            "token": token,
            "anonymous": "rejected",
            "state": "ok",
            "reason": "",
        }
    if status == 503:
        return {
            **row,
            "token": "no",
            "anonymous": "fails closed",
            "state": "blocked",
            "reason": "no token configured; the backend refuses every call",
        }
    if 200 <= status < 300:
        return {
            **row,
            "token": "no",
            "anonymous": "allowed",
            "state": "open",
            "reason": "answers without a token",
        }
    if _is_redirect(status):
        return {**row, "state": UNAVAILABLE, "reason": f"{name} {REDIRECT_REFUSED}"}
    return {**row, "state": UNAVAILABLE, "reason": f"{name} answered HTTP {status}"}


def _siteping_row() -> Row:
    row: Row = {
        "connection": "SitePing → Gitea",
        "token": "unknown",
        "anonymous": "n/a",
    }
    try:
        status, body = HTTP_GET(SITEPING_HEALTH, {}, TIMEOUT)
        payload = json.loads(body) if status == 200 else None
    except (OSError, ValueError):
        return {**row, "state": UNAVAILABLE, "reason": "feedback service unreachable"}
    if not isinstance(payload, dict) or not isinstance(payload.get("gitea"), bool):
        return {
            **row,
            "state": UNAVAILABLE,
            "reason": f"feedback service answered HTTP {status}",
        }
    gitea = payload["gitea"]
    return {
        **row,
        "token": _yes_no(gitea),
        "state": "ok" if gitea else "degraded",
        "reason": "" if gitea else "reports are stored but no Gitea issue is opened",
    }


def access_rows() -> list[Row]:
    """Which credentials are configured (yes/no) and how each backend gates."""
    own = bool(access.configured_token())
    key = bool(os.environ.get("LITELLM_API_KEY", "").strip()) or _file_has_value(
        "LITELLM_API_KEY_FILE"
    )
    gitea = _file_has_value("GITEA_TOKEN_FILE")
    rows: list[Row] = [
        {
            "connection": "Advisor Demo (this service)",
            "token": _yes_no(own),
            "anonymous": "rejected" if own else "fails closed",
            "state": "ok" if own else "blocked",
            "reason": "" if own else "no token configured; every route answers 503",
        },
        {
            "connection": "LiteLLM proxy key",
            "token": _yes_no(key),
            "anonymous": "n/a",
            "state": "ok" if key else "missing",
            "reason": "" if key else "the sidebar agent cannot call the model",
        },
        {
            "connection": "Gitea feedback token",
            "token": _yes_no(gitea),
            "anonymous": "n/a",
            "state": "ok" if gitea else "missing",
            "reason": "" if gitea else "the feedback inbox cannot be read",
        },
    ]
    rows.extend(_probe_row(name, url, exact) for name, url, exact in PROBES)
    rows.append(_siteping_row())
    return rows


# --- models ------------------------------------------------------------------
def _agent_mode() -> str:
    """Mirror ``agent.agent_mode`` (not imported: agent imports widgets)."""
    mode = os.environ.get("ADVISOR_AGENT_MODE", "").strip().lower()
    return "mock" if mode == "mock" else "live"


_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,79}$")


def model_rows() -> list[Row]:
    """Report the sidebar agent's LiteLLM alias and whether the proxy is reachable."""
    cfg = llm.load_config()
    alias = cfg.model if _ALIAS.match(cfg.model) else "invalid alias"
    row: Row = {
        "task": "Advisor sidebar chat",
        "route": mask_digits(alias),
        "mode": _agent_mode(),
        "key": _yes_no(bool(cfg.api_key)),
        "fallback": "none (fails closed)",
    }
    base = cfg.base_url.rstrip("/")
    if not base:
        return [
            {
                **row,
                "proxy": "not configured",
                "state": UNAVAILABLE,
                "reason": "LITELLM_BASE_URL is not set",
            }
        ]
    try:
        status, _ = HTTP_GET(base + "/health/liveliness", {}, TIMEOUT)
    except (OSError, ValueError):
        return [
            {
                **row,
                "proxy": "unreachable",
                "state": UNAVAILABLE,
                "reason": "the LiteLLM relay did not answer",
            }
        ]
    if 200 <= status < 300:
        state = "ok" if row["key"] == "yes" and alias != "invalid alias" else "degraded"
        return [{**row, "proxy": "reachable", "state": state, "reason": ""}]
    return [
        {
            **row,
            "proxy": "unreachable",
            "state": UNAVAILABLE,
            "reason": f"the LiteLLM relay answered HTTP {status}",
        }
    ]


# --- backup ------------------------------------------------------------------
BACKUP_STATUS_FILE = "backup-status.log"
BACKUP_STALE = timedelta(hours=36)
DEFAULT_DRILL_DAYS = 90
_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) (ok|failed) ([a-z][a-z-]{0,30})$"
)


def _read_backup_log() -> list[str] | None:
    """Last lines of the status log, or None when it does not exist."""
    folder = os.environ.get("ADVISOR_BACKUP_STATUS_DIR", "").strip()
    if not folder:
        return None
    path = Path(folder) / BACKUP_STATUS_FILE
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 64 * 1024))
            data = handle.read()
    except OSError:
        return None
    return data.decode("utf-8", "replace").splitlines()


def _fmt(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M UTC")


def _drill_days() -> int:
    try:
        days = int(
            os.environ.get("ADVISOR_RESTORE_DRILL_DAYS", "") or DEFAULT_DRILL_DAYS
        )
    except ValueError:
        return DEFAULT_DRILL_DAYS
    return days if days > 0 else DEFAULT_DRILL_DAYS


def backup_rows(now: datetime | None = None) -> list[Row]:
    """Last successful snapshot and restore drill from the backup status log."""
    now = now or datetime.now(timezone.utc)
    location = (
        os.environ.get("ADVISOR_BACKUP_LOCATION_LABEL", "").strip() or "data1 backups"
    )
    lines = _read_backup_log()
    snap: Row = {"target": "Stack snapshot", "last": "unknown", "location": "unknown"}
    drill: Row = {"target": "Restore drill", "last": "unknown", "location": "unknown"}
    if lines is None:
        reason = "no backup status file yet"
        return [
            {**snap, "state": "unknown", "reason": reason},
            {**drill, "state": "unknown", "reason": reason},
        ]
    last_ok: tuple[datetime, str] | None = None
    last_failed: datetime | None = None
    last_drill: datetime | None = None
    for line in lines:
        match = _LINE.match(line.strip())
        if not match:
            continue
        when = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        result, kind = match.group(2), match.group(3)
        if kind == "restore-drill":
            if result == "ok" and (last_drill is None or when > last_drill):
                last_drill = when
        elif result == "ok":
            if last_ok is None or when > last_ok[0]:
                last_ok = (when, kind)
        elif last_failed is None or when > last_failed:
            last_failed = when
    rows: list[Row] = []
    if last_ok is None:
        state = "failed" if last_failed else "unknown"
        rows.append({**snap, "state": state, "reason": "no successful backup recorded"})
    else:
        when, kind = last_ok
        loc = mask_digits(f"{location} / {kind}")
        if last_failed and last_failed > when:
            state, reason = "failed", f"the run at {_fmt(last_failed)} failed"
        elif now - when > BACKUP_STALE:
            state, reason = "stale", "older than 36 hours"
        else:
            state, reason = "ok", ""
        rows.append(
            {
                **snap,
                "last": _fmt(when),
                "location": loc,
                "state": state,
                "reason": reason,
            }
        )
    if last_drill is None:
        rows.append(
            {**drill, "state": "unknown", "reason": "no restore drill recorded"}
        )
    else:
        overdue = now - last_drill > timedelta(days=_drill_days())
        rows.append(
            {
                **drill,
                "last": _fmt(last_drill),
                "location": mask_digits(location),
                "state": "overdue" if overdue else "ok",
                "reason": f"cadence {_drill_days()} days" if overdue else "",
            }
        )
    return rows


# --- feedback ----------------------------------------------------------------
_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
FEEDBACK_LIMIT = 20
MAX_TITLE = 200


def _feedback_unavailable(reason: str) -> list[Row]:
    return [
        {
            "title": "Feedback inbox unavailable",
            "labels": "",
            "state": UNAVAILABLE,
            "created": None,
            "reason": reason,
        }
    ]


def _read_gitea_token() -> str:
    path = os.environ.get("GITEA_TOKEN_FILE", "").strip()
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _issue_row(issue: dict[str, Any]) -> Row | None:
    title = issue.get("title")
    state = issue.get("state")
    created = issue.get("created_at")
    if not isinstance(title, str) or state not in ("open", "closed"):
        return None
    labels = [
        mask_digits(str(lab.get("name", ""))[:40])
        for lab in issue.get("labels") or []
        if isinstance(lab, dict) and lab.get("name")
    ]
    day = (
        created[:10]
        if isinstance(created, str) and re.match(r"^\d{4}-\d{2}-\d{2}", created)
        else None
    )
    return {
        "title": mask_digits(title.strip()[:MAX_TITLE]),
        "labels": ", ".join(labels),
        "state": state,
        "created": day,
    }


def _fetch_issues(
    repo_url: str, state: str, limit: int, auth: dict[str, str]
) -> list[Row] | str:
    """Rows for one issue state, newest first; a ``str`` is a failure reason."""
    url = f"{repo_url}/issues?state={state}&type=issues&limit={limit}"
    try:
        status, body = HTTP_GET(url, auth, TIMEOUT)
    except (OSError, ValueError):
        return "Gitea unreachable"
    if _is_redirect(status):
        return f"Gitea {REDIRECT_REFUSED}"
    if status != 200:
        return f"Gitea answered HTTP {status}"
    try:
        issues = json.loads(body)
    except ValueError:
        return "Gitea answered with invalid JSON"
    if not isinstance(issues, list):
        return "Gitea answered with an unexpected shape"
    rows = [
        r
        for r in (_issue_row(i) for i in issues[:limit] if isinstance(i, dict))
        if r and r["state"] == state
    ]
    return sorted(rows, key=lambda r: r["created"] or "", reverse=True)


def feedback_rows() -> list[Row]:
    """Open and recent SitePing feedback issues (title, labels, state, created)."""
    api = os.environ.get("GITEA_API_URL", "").strip().rstrip("/")
    repo = os.environ.get("GITEA_REPOSITORY", "").strip()
    token = _read_gitea_token()
    if not api or not _REPO.match(repo) or ".." in repo:
        return _feedback_unavailable("Gitea feedback repository not configured")
    if not token:
        return _feedback_unavailable("Gitea feedback token not configured")
    auth = {"Authorization": f"token {token}"}
    # Open issues first (up to the limit); closed ones only fill the rest, so
    # an older open issue is never hidden behind newer closed ones.
    opened = _fetch_issues(f"{api}/repos/{repo}", "open", FEEDBACK_LIMIT, auth)
    if isinstance(opened, str):
        return _feedback_unavailable(opened)
    closed: list[Row] = []
    if len(opened) < FEEDBACK_LIMIT:
        got = _fetch_issues(
            f"{api}/repos/{repo}", "closed", FEEDBACK_LIMIT - len(opened), auth
        )
        if isinstance(got, str):
            return _feedback_unavailable(got)
        closed = got
    LOG.info("feedback inbox: %d open, %d closed", len(opened), len(closed))
    return opened + closed


# --- dispatch ------------------------------------------------------------------
SECTIONS: dict[str, Callable[[], list[Row]]] = {
    "access": access_rows,
    "models": model_rows,
    "backup": backup_rows,
    "feedback": feedback_rows,
}


def section(name: str) -> list[Row]:
    """Rows for one section; an internal error becomes an ``unavailable`` row."""
    try:
        return SECTIONS[name]()
    except Exception:  # pylint: disable=broad-except  # never a 500, never a leak
        LOG.warning("settings section %s failed", name)
        return [{"state": UNAVAILABLE, "reason": "status source failed"}]
