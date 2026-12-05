#!/usr/bin/env python3
"""Register the stack's widget backends in the self-hosted Workspace (idempotent).

Runs on the Docker host (stdlib only), from ``remote.sh`` after the stack is
healthy, or by hand: ``remote.sh seed``.

The pinned Workspace keeps backend connections ("custom backends") as
``ApiSource`` rows in its SQLite DB, written through
``POST /pro/data-connectors/api-source/{uuid}`` (an upsert) and listed by
``GET /pro/data-connectors/api-source``. The browser fetches each saved
backend's ``widgets.json`` and ``apps.json`` itself, so once a backend is
saved its widgets and app templates appear in the Apps page for that user.

For every backend this stack serves, the script:

* checks that its ``widgets.json`` loads (from this host);
* saves it under the URL the BROWSER uses, the HTTPS gateway path
  (``https://$OPENBB_PUBLIC_HOST/<prefix>``, #1486 F1), with any header it
  needs (the
  Portfolio Intelligence and Portfolio API bearer tokens; the latter is read
  from ``$OPENBB_ENV_DIR/secrets/portfolio_api_token``, #1486; the Document
  Import token from ``secrets/import_wizard_token``, #1488; the Advisor
  Demo token from ``secrets/advisor_demo_token`` plus the feedback reporter
  token from ``secrets/siteping_reporter_token``, PR #1491 F1/F2);
* leaves a connection that already has the same URL, name and headers alone,
  updates it in place when they differ, moves a connection still saved under
  the backend's old plain-HTTP URL (``http://$OPENBB_PUBLIC_HOST:<port>``) to
  the gateway URL in place (same UUID), and otherwise creates it with a
  stable UUID derived from the URL. Connections it does not manage are never
  touched.

It also registers each custom agent holder (``agents.json``) through
``PUT /pro/custom-copilot`` with its bearer header (the browser sends a
holder's headers on ``agents.json`` and every query), creating it when no
holder with that URL exists and updating its headers in place when they
differ, so the right-side copilot panel lists it. Finally it rewrites the admin's saved
dashboards that still reference a backend's old plain-HTTP URL to the
gateway URL (``POST /pro/dash/sync``), printing counts only.

It logs in as the Workspace admin from
``$OPENBB_ENV_DIR/workspace/admin-credentials.json`` with the ``excel`` login
source, so the owner's browser session is not invalidated. No credential or
token value is ever printed.
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

SEED_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "openbb-docker/workspace-seed")

# name, port env var, default port, header-token env var (or None), gateway
# path prefix (deploy/docker/gateway/Caddyfile)
BACKENDS: tuple[tuple[str, str, str, str | None, str], ...] = (
    ("OpenBB Platform", "OPENBB_API_PORT", "6900", None, "openbb"),
    (
        "Portfolio",
        "PORTFOLIO_API_PORT",
        "6902",
        "PORTFOLIO_API_TOKEN",
        "portfolio-api",
    ),
    (
        "Portfolio Intelligence",
        "PI_WIDGET_BACKEND_PORT",
        "6120",
        "PI_WIDGET_BACKEND_TOKEN",
        "intel",
    ),
    (
        "Advisor Demo (synthetic)",
        "ADVISOR_DEMO_PORT",
        "6130",
        "ADVISOR_DEMO_TOKEN",
        "advisor-demo",
    ),
    (
        "Document Import",
        "IMPORT_WIZARD_PORT",
        "6140",
        "IMPORT_WIZARD_TOKEN",
        "import",
    ),
)

# Extra headers per connection: (header, env var). The Advisor Demo connection
# carries the feedback reporter token (PR #1491 F2): the Workspace overlay reads
# it from the saved connection (an authenticated Workspace session only) and
# sends it to /feedback/api; the gateway strips it before advisor-demo.
EXTRA_HEADERS: dict[str, tuple[tuple[str, str], ...]] = {
    "Advisor Demo (synthetic)": (
        ("X-OpenBB-Feedback-Token", "SITEPING_REPORTER_TOKEN"),
    ),
}

# Custom agents (Workspace "custom copilots"): name, port env var, default port,
# gateway path prefix, header-token env var. The browser fetches each holder's
# agents.json itself (with the holder's headers) and refreshes the stored agent
# list on every load, so only the URL and headers are registered.
AGENTS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "Advisor Demo agent",
        "ADVISOR_DEMO_PORT",
        "6130",
        "advisor-demo",
        "ADVISOR_DEMO_TOKEN",
    ),
)

TIMEOUT = 30

# The apps the advisor-demo backend must publish (#1487). Workspace lists a
# saved backend's apps.json on the Apps page, which is where a login lands, so
# registering the backend is what makes them appear. The seed checks the list.
ADVISOR_BACKEND = "Advisor Demo (synthetic)"
EXPECTED_APPS = (
    "Personal Financial Advisor",
    "Trading Intelligence",
    "Portfolio Manager",
)


class SeedError(RuntimeError):
    """A seed step failed; the message never contains secret values."""


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines (no shell quoting), ignoring comments."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key, value = stripped.split("=", 1)
            values[key.strip()] = value.strip()
    return values


# Token files generated by init_secrets.py: env var name -> file under secrets/.
TOKEN_FILES = {
    "PORTFOLIO_API_TOKEN": "portfolio_api_token",
    "IMPORT_WIZARD_TOKEN": "import_wizard_token",  # noqa: S105  # nosec B105 (#1488)
    "ADVISOR_DEMO_TOKEN": "advisor_demo_token",  # noqa: S105  # nosec B105
    "SITEPING_REPORTER_TOKEN": "siteping_reporter_token",  # noqa: S105  # nosec B105
}


def _token(name: str, var: str, env: dict[str, str], generated: dict[str, str]) -> str:
    """Return a token value, or raise naming the variable (never the value)."""
    token = env.get(var) or generated.get(var) or ""
    if not token:
        raise SeedError(f"{name}: {var} is not set")
    return token


def read_token_files(env_dir: Path) -> dict[str, str]:
    """Read the generated token files that exist (values are never printed)."""
    values: dict[str, str] = {}
    for key, name in TOKEN_FILES.items():
        path = env_dir / "secrets" / name
        if path.is_file():
            token = path.read_text(encoding="utf-8").strip()
            if token:
                values[key] = token
    return values


def settings_from_env(env: dict[str, str], generated: dict[str, str]) -> dict[str, str]:
    """Resolve the public host and ports; the process env wins over generated.env."""

    def pick(key: str, default: str) -> str:
        return env.get(key) or generated.get(key) or default

    return {
        "public_host": pick("OPENBB_PUBLIC_HOST", "docker-host.example"),
        "frontend_port": pick("WORKSPACE_PORT", "1420"),
        "backend_url": pick("WORKSPACE_BACKEND_LOCAL_URL", "http://127.0.0.1:1421"),
    }


def frontend_origin(settings: dict[str, str]) -> str:
    """Return the Workspace origin the browser uses (the HTTPS gateway)."""
    return gateway_url(settings["public_host"])


def gateway_url(host: str, prefix: str = "") -> str:
    """Browser URL of a route on the HTTPS gateway (#1486 F1)."""
    return f"https://{host}/{prefix}" if prefix else f"https://{host}"


def legacy_url(host: str, port: str) -> str:
    """Return the plain-HTTP LAN URL a connection used before the gateway."""
    return f"http://{host}:{port}"


def build_backends(
    env: dict[str, str], generated: dict[str, str]
) -> list[dict[str, Any]]:
    """Return the desired connections, with browser-reachable URLs."""
    host = settings_from_env(env, generated)["public_host"]
    desired = []
    for name, port_var, default_port, token_var, prefix in BACKENDS:
        port = env.get(port_var) or generated.get(port_var) or default_port
        headers: list[dict[str, str]] = []
        if token_var:
            token = _token(name, token_var, env, generated)
            headers.append(
                {
                    "key": "Authorization",
                    "value": f"Bearer {token}",
                    "location": "headers",
                }
            )
        for header, var in EXTRA_HEADERS.get(name, ()):
            headers.append(
                {
                    "key": header,
                    "value": _token(name, var, env, generated),
                    "location": "headers",
                }
            )
        desired.append(
            {
                "name": name,
                "url": gateway_url(host, prefix),
                "legacy_url": legacy_url(host, port),
                "local_url": f"http://127.0.0.1:{port}",
                "endpointHeaders": headers,
            }
        )
    return desired


def source_uuid(url: str) -> str:
    """Stable UUID for a connection this script creates."""
    return str(uuid.uuid5(SEED_NAMESPACE, normalize_url(url)))


def normalize_url(url: str) -> str:
    """Compare URLs without a trailing slash or case differences in the host."""
    return url.strip().rstrip("/").lower()


def _headers_key(headers: list[dict[str, Any]] | None) -> list[tuple[str, str, str]]:
    return sorted(
        (
            str(h.get("key", "")),
            str(h.get("value", "")),
            str(h.get("location") or "headers"),
        )
        for h in (headers or [])
    )


def plan_changes(
    existing: list[dict[str, Any]], desired: list[dict[str, Any]]
) -> list[tuple[str, str, dict[str, Any]]]:
    """Return (action, uuid, payload) per desired backend.

    ``action`` is ``create``, ``update`` or ``unchanged``. An existing
    connection with the same URL is reused (its UUID kept), whoever created it.
    One saved under the backend's ``legacy_url`` (plain HTTP) is updated in
    place to the new URL, so dashboards that reference its UUID keep working.
    """
    by_url: dict[str, dict[str, Any]] = {}
    for source in existing:
        key = normalize_url(str(source.get("url", "")))
        by_url.setdefault(key, source)
    plan = []
    for backend in desired:
        payload = {
            "name": backend["name"],
            "url": backend["url"],
            "endpointHeaders": backend["endpointHeaders"],
        }
        current = by_url.get(normalize_url(backend["url"]))
        legacy = by_url.get(normalize_url(backend.get("legacy_url", "")))
        if current is None and legacy is not None:
            legacy_id = str(legacy.get("id") or legacy.get("uuid"))
            plan.append(("update", legacy_id, payload))
            continue
        if current is None:
            plan.append(("create", source_uuid(backend["url"]), payload))
            continue
        same = current.get("name") == payload["name"] and _headers_key(
            current.get("endpointHeaders")
        ) == _headers_key(payload["endpointHeaders"])
        current_id = str(current.get("id") or current.get("uuid"))
        plan.append(("unchanged" if same else "update", current_id, payload))
    return plan


def _request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: Any = None,
) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)  # noqa: S310
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        # Only http:// URLs built in this file reach here.
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise SeedError(f"{method} {_path(url)} returned HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise SeedError(f"{method} {_path(url)} failed: {reason}") from None
    return json.loads(raw) if raw else None


def _path(url: str) -> str:
    """URL without a query string, safe to log."""
    return url.split("?", 1)[0]


def probe_backend(backend: dict[str, Any], wait: int) -> tuple[int, int]:
    """Return (widget count, app count) from this host, waiting up to `wait` s."""
    headers = {h["key"]: h["value"] for h in backend["endpointHeaders"]}
    deadline = time.monotonic() + wait
    while True:
        try:
            widgets = _request("GET", f"{backend['local_url']}/widgets.json", headers)
            break
        except SeedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(5)
    if not isinstance(widgets, dict) or not widgets:
        raise SeedError(f"{backend['name']}: widgets.json is empty or not an object")
    try:
        apps = _request("GET", f"{backend['local_url']}/apps.json", headers)
    except SeedError:
        apps = []
    if isinstance(apps, dict):
        apps = [apps] if apps else []
    return len(widgets), len(apps or [])


def login(settings: dict[str, str], credentials_file: Path) -> str:
    """Log in as the Workspace admin and return a session token (never printed)."""
    try:
        creds = json.loads(credentials_file.read_text(encoding="utf-8"))
        email, password = creds["Email"], creds["Password"]
    except (OSError, ValueError, KeyError):
        raise SeedError(
            f"cannot read admin credentials from {credentials_file}"
        ) from None
    # source=excel: the backend then drops only earlier *excel* sessions, so the
    # owner's browser (pro) session stays logged in.
    result = _request(
        "POST",
        f"{settings['backend_url']}/pro/login",
        {"Origin": frontend_origin(settings)},
        {"email": email, "password": password, "remember": False, "source": "excel"},
    )
    token = (result or {}).get("access_token") if isinstance(result, dict) else None
    if not token:
        raise SeedError(
            "Workspace login returned no session (2FA or unconfirmed admin?)"
        )
    return str(token)


def build_agents(
    env: dict[str, str], generated: dict[str, str]
) -> list[dict[str, str]]:
    """Return the desired custom-agent holders, with browser-reachable URLs."""
    host = settings_from_env(env, generated)["public_host"]
    out = []
    for name, port_var, default_port, prefix, token_var in AGENTS:
        port = env.get(port_var) or generated.get(port_var) or default_port
        token = _token(name, token_var, env, generated)
        out.append(
            {
                "name": name,
                "url": gateway_url(host, prefix),
                "legacy_url": legacy_url(host, port),
                "local_url": f"http://127.0.0.1:{port}",
                "headers": {"Authorization": f"Bearer {token}"},
            }
        )
    return out


def plan_agents(
    existing: list[dict[str, Any]], desired: list[dict[str, str]]
) -> list[tuple[str, str, dict[str, Any]]]:
    """Return (action, uuid, payload) per desired agent holder.

    An existing holder with the same URL and headers is left alone (the
    browser keeps its agent list current); one with the same URL but other
    headers is ``update``d in place (same UUID); otherwise one is created
    with a stable UUID. A
    holder saved under the agent's ``legacy_url`` is ``replace``d: the
    Workspace upsert never changes a holder's URL, so the old one (its UUID
    is the returned uuid) is deleted and the new one created.
    """
    known = {normalize_url(str(c.get("url", ""))): c for c in existing}
    plan = []
    for agent in desired:
        headers = dict(agent.get("headers") or {})
        current = known.get(normalize_url(agent["url"]))
        if current is not None:
            cid = str(current.get("uuid"))
            if dict(current.get("headers") or {}) == headers:
                plan.append(("unchanged", cid, {"url": agent["url"]}))
            else:
                payload = {
                    "uuid": cid,
                    "url": agent["url"],
                    "headers": headers,
                    "copilots": [],
                }
                plan.append(("update", cid, payload))
            continue
        legacy = known.get(normalize_url(agent.get("legacy_url", "")))
        sid = source_uuid(agent["url"] + "#agent")
        payload = {
            "uuid": sid,
            "url": agent["url"],
            "headers": headers,
            "copilots": [],
        }
        if legacy is not None:
            plan.append(("replace", str(legacy.get("uuid")), payload))
            continue
        plan.append(("create", sid, payload))
    return plan


def seed_agents(
    api: dict[str, str], settings: dict[str, str], agents: list[dict[str, str]]
) -> int:
    """Register custom agents; return the number that failed."""
    failures = 0
    reachable = []
    for agent in agents:
        try:
            manifest = _request(
                "GET", f"{agent['local_url']}/agents.json", agent.get("headers")
            )
            if not isinstance(manifest, dict) or not manifest:
                raise SeedError("agents.json is empty or not an object")
            reachable.append(agent)
        except SeedError as exc:
            failures += 1
            print(f"seed: SKIP agent {agent['name']} ({agent['url']}): {exc}")
    url = f"{settings['backend_url']}/pro/custom-copilot"
    existing = _request("GET", url, api) or []
    for action, sid, payload in plan_agents(existing, reachable):
        if action == "replace":
            _request("DELETE", f"{url}/{sid}", api)
        if action in ("create", "replace", "update"):
            _request("PUT", url, api, payload)
        print(f"seed: {action:9} agent {payload['url']}")
    return failures


def seed(env: dict[str, str], env_dir: Path, wait: int) -> int:
    """Register every backend; return the number of backends that failed."""
    generated = {
        **read_env_file(env_dir / "generated.env"),
        **read_token_files(env_dir),
    }
    settings = settings_from_env(env, generated)
    desired = build_backends(env, generated)

    reachable = []
    failures = 0
    counts: dict[str, tuple[int, int]] = {}
    for backend in desired:
        try:
            counts[backend["url"]] = probe_backend(backend, wait)
            reachable.append(backend)
        except SeedError as exc:
            failures += 1
            print(f"seed: SKIP {backend['name']} ({backend['url']}): {exc}")

    token = login(settings, env_dir / "workspace" / "admin-credentials.json")
    api = {"Origin": frontend_origin(settings), "Authorization": f"Bearer {token}"}
    base = f"{settings['backend_url']}/pro/data-connectors/api-source"
    existing = _request("GET", base, api) or []

    for action, sid, payload in plan_changes(existing, reachable):
        if action != "unchanged":
            _request("POST", f"{base}/{sid}", api, payload)
        widgets, apps = counts[payload["url"]]
        print(
            f"seed: {action:9} {payload['name']} {payload['url']} "
            f"({widgets} widgets, {apps} apps)"
        )

    saved = {
        normalize_url(str(s.get("url", ""))) for s in _request("GET", base, api) or []
    }
    for backend in reachable:
        if normalize_url(backend["url"]) not in saved:
            failures += 1
            print(f"seed: ERROR {backend['name']} not listed after saving")
    failures += seed_agents(api, settings, build_agents(env, generated))
    failures += check_advisor_apps(reachable)
    migrate_dashboards(api, settings, {b["legacy_url"]: b["url"] for b in desired})
    sync_dashboard_headers(api, settings, reachable)
    report_demo_dashboards(api, settings, reachable)
    return failures


def workspace_slug(name: str) -> str:
    """Workspace's ``slugify`` (lib/utils/utils.ts) for an app name."""
    return re.sub(r"[^\w-]+", "", re.sub(r"\s", "-", name.lower().strip()))


def _advisor_apps(reachable: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    backend = next((b for b in reachable if b["name"] == ADVISOR_BACKEND), None)
    if backend is None:
        return None
    headers = {h["key"]: h["value"] for h in backend["endpointHeaders"]}
    apps = _request("GET", f"{backend['local_url']}/apps.json", headers)
    return apps if isinstance(apps, list) else []


def check_advisor_apps(reachable: list[dict[str, Any]]) -> int:
    """Check the advisor-demo backend publishes the three apps; 1 if not."""
    try:
        apps = _advisor_apps(reachable)
    except SeedError as exc:
        print(f"seed: ERROR advisor apps: {exc}")
        return 1
    if apps is None:
        return 0  # backend unreachable: already reported and counted
    names = [str(a.get("name")) for a in apps if isinstance(a, dict)]
    missing = [n for n in EXPECTED_APPS if n not in names]
    print(
        f"seed: advisor apps {len(EXPECTED_APPS) - len(missing)}/{len(EXPECTED_APPS)}"
    )
    if missing:
        print(f"seed: ERROR advisor apps missing: {', '.join(missing)}")
        return 1
    return 0


def _tab_ids(content: dict[str, Any]) -> set[str]:
    """Tab ids a saved dashboard holds (in its navigation widget's storage)."""
    data = content.get("data") if isinstance(content.get("data"), dict) else {}
    tabs: set[str] = set()
    for widget in data.get("widgets") or []:
        storage = (widget or {}).get("storage") or {}
        for tab in storage.get("tabs") or []:
            if isinstance(tab, dict) and tab.get("id"):
                tabs.add(str(tab["id"]))
    return tabs


def report_demo_dashboards(
    api: dict[str, str], settings: dict[str, str], reachable: list[dict[str, Any]]
) -> int:
    """Report dashboards made from an older layout of the advisor apps.

    The seed never creates dashboards, so every saved dashboard was made by a
    person opening an app and may hold their edits. None is deleted: the
    report prints counts only, and the header's app switcher opens the newest
    dashboard of each app. Returns the number of outdated dashboards.
    """
    try:
        apps = _advisor_apps(reachable) or []
    except SeedError:
        return 0
    current = {
        workspace_slug(str(a.get("name"))): set((a.get("tabs") or {}).keys())
        for a in apps
        if isinstance(a, dict)
    }
    url = f"{settings['backend_url']}/pro/dash/sync"
    owned = (_request("GET", url, api) or {}).get("owned") or {}
    outdated = 0
    for dash in owned.values():
        content = (dash or {}).get("content")
        if not isinstance(content, dict) or not isinstance(content.get("data"), dict):
            continue
        template = str(content["data"].get("templateId") or "")
        for slug, tabs in current.items():
            if template.startswith("custom-") and template.endswith(f"-{slug}"):
                held = _tab_ids(content)
                if held and held != tabs:
                    outdated += 1
    print(
        f"seed: {outdated} dashboard(s) hold an older advisor-app layout; left in "
        "place (made by a user, not by seeding). The header's 'Older layout: open "
        "current' button or App switcher opens the current layout."
    )
    return outdated


def rewrite_legacy_urls(content: Any, mapping: dict[str, str]) -> tuple[Any, int]:
    """Replace each legacy URL prefix in ``content`` with its gateway URL.

    Matches the exact ``http://host:port`` prefix (host case-insensitive),
    followed by ``/``, ``?``, ``#`` or the end of the string, so another port
    or host is never touched. Returns (new content, replacements).
    """
    text = json.dumps(content)
    total = 0
    for legacy, new in mapping.items():
        pattern = re.compile(re.escape(legacy) + r'(?=[/?#"])', re.IGNORECASE)
        text, count = pattern.subn(new.replace("\\", "\\\\"), text)
        total += count
    return (json.loads(text) if total else content), total


def migrate_dashboards(
    api: dict[str, str], settings: dict[str, str], mapping: dict[str, str]
) -> int:
    """Point the admin's saved dashboards at the gateway URLs (#1486 F1).

    A dashboard stores each widget's absolute backend URL, so dashboards
    created before the gateway kept calling the closed plain-HTTP ports.
    Only owned dashboards that contain a legacy URL are rewritten; nothing
    else in them changes. Prints counts only. Returns the number migrated.
    """
    url = f"{settings['backend_url']}/pro/dash/sync"
    owned = (_request("GET", url, api) or {}).get("owned") or {}
    items: dict[str, Any] = {}
    for dash_id, dash in owned.items():
        content = (dash or {}).get("content")
        if not isinstance(content, dict):
            continue
        new, count = rewrite_legacy_urls(content, mapping)
        if count:
            items[str(dash_id)] = new
    if items:
        _request("POST", url, api, {"items": items})
    print(f"seed: migrated {len(items)} dashboard(s) to the gateway URLs")
    return len(items)


def _managed_headers(
    backends: list[dict[str, Any]],
) -> list[tuple[str, dict[str, str]]]:
    """(gateway URL, header record) for each backend that sends headers."""
    out = []
    for backend in backends:
        record = {
            h["key"]: h["value"]
            for h in backend.get("endpointHeaders") or []
            if h.get("location", "headers") == "headers"
        }
        if record:
            out.append((normalize_url(backend["url"]), record))
    return out


def refresh_widget_headers(
    content: Any, managed: list[tuple[str, dict[str, str]]]
) -> tuple[Any, int]:
    """Give saved widgets of a header-gated backend that backend's headers.

    A dashboard keeps a copy of each widget's request headers
    (``endpoint.headers``) from when it was placed, so widgets placed before
    a backend was gated (PR #1491 F1: advisor-demo) keep calling it without
    the token. Only the managed header keys are set; others are kept.
    Returns (new content, widgets changed).
    """
    changed = 0

    def walk(node: Any) -> None:
        nonlocal changed
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        endpoint = node.get("endpoint")
        if isinstance(endpoint, dict) and isinstance(endpoint.get("url"), str):
            url = normalize_url(endpoint["url"])
            for base, record in managed:
                if url == base or url.startswith(base + "/"):
                    headers = endpoint.get("headers")
                    headers = dict(headers) if isinstance(headers, dict) else {}
                    if any(headers.get(k) != v for k, v in record.items()):
                        endpoint["headers"] = {**headers, **record}
                        changed += 1
                    break
        for value in node.values():
            walk(value)

    copy = json.loads(json.dumps(content))
    walk(copy)
    return (copy if changed else content), changed


def sync_dashboard_headers(
    api: dict[str, str], settings: dict[str, str], backends: list[dict[str, Any]]
) -> int:
    """Refresh stale widget headers in the admin's owned dashboards.

    Prints counts only (never a header value). Returns dashboards updated.
    """
    managed = _managed_headers(backends)
    url = f"{settings['backend_url']}/pro/dash/sync"
    owned = (_request("GET", url, api) or {}).get("owned") or {}
    items: dict[str, Any] = {}
    widgets = 0
    for dash_id, dash in owned.items():
        content = (dash or {}).get("content")
        if not isinstance(content, dict):
            continue
        new, count = refresh_widget_headers(content, managed)
        if count:
            items[str(dash_id)] = new
            widgets += count
    if items:
        _request("POST", url, api, {"items": items})
    print(
        f"seed: refreshed headers of {widgets} widget(s) in {len(items)} dashboard(s)"
    )
    return len(items)


def main(argv: list[str] | None = None) -> int:
    """Run the command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--wait", type=int, default=120, help="seconds to wait for each backend"
    )
    args = parser.parse_args(argv)
    env_dir = Path(os.environ.get("OPENBB_ENV_DIR") or Path.home() / "openbb-env")
    try:
        failures = seed(dict(os.environ), env_dir, args.wait)
    except SeedError as exc:
        print(f"seed: ERROR {exc}", file=sys.stderr)
        return 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
