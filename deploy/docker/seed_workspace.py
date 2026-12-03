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
* saves it under the URL the BROWSER uses
  (``http://$OPENBB_PUBLIC_HOST:<port>``), with any header it needs (the
  Portfolio Intelligence bearer token);
* leaves a connection that already has the same URL, name and headers alone,
  updates it in place when they differ, and otherwise creates it with a
  stable UUID derived from the URL. Connections it does not manage are never
  touched.

It also registers each custom agent holder (``agents.json``) through
``PUT /pro/custom-copilot`` when no holder with that URL exists, so the
right-side copilot panel lists it.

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
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

SEED_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "openbb-docker/workspace-seed")

# name, port env var, default port, header-token env var (or None)
BACKENDS: tuple[tuple[str, str, str, str | None], ...] = (
    ("OpenBB Platform", "OPENBB_API_PORT", "6900", None),
    ("Portfolio", "PORTFOLIO_API_PORT", "6902", None),
    (
        "Portfolio Intelligence",
        "PI_WIDGET_BACKEND_PORT",
        "6120",
        "PI_WIDGET_BACKEND_TOKEN",
    ),
    ("Advisor Demo (synthetic)", "ADVISOR_DEMO_PORT", "6130", None),
)

# Custom agents (Workspace "custom copilots"): name, port env var, default port.
# The browser fetches each holder's agents.json itself and refreshes the
# stored agent list on every load, so only the URL is registered here.
AGENTS: tuple[tuple[str, str, str], ...] = (
    ("Advisor Demo agent", "ADVISOR_DEMO_PORT", "6130"),
)

TIMEOUT = 30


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
    """Return the Workspace origin the browser uses."""
    return f"http://{settings['public_host']}:{settings['frontend_port']}"


def build_backends(
    env: dict[str, str], generated: dict[str, str]
) -> list[dict[str, Any]]:
    """Return the desired connections, with browser-reachable URLs."""
    host = settings_from_env(env, generated)["public_host"]
    desired = []
    for name, port_var, default_port, token_var in BACKENDS:
        port = env.get(port_var) or generated.get(port_var) or default_port
        headers: list[dict[str, str]] = []
        if token_var:
            token = env.get(token_var) or generated.get(token_var) or ""
            if not token:
                raise SeedError(f"{name}: {token_var} is not set")
            headers.append(
                {
                    "key": "Authorization",
                    "value": f"Bearer {token}",
                    "location": "headers",
                }
            )
        desired.append(
            {
                "name": name,
                "url": f"http://{host}:{port}",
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
    for name, port_var, default_port in AGENTS:
        port = env.get(port_var) or generated.get(port_var) or default_port
        out.append(
            {
                "name": name,
                "url": f"http://{host}:{port}",
                "local_url": f"http://127.0.0.1:{port}",
            }
        )
    return out


def plan_agents(
    existing: list[dict[str, Any]], desired: list[dict[str, str]]
) -> list[tuple[str, str, dict[str, Any]]]:
    """Return (action, uuid, payload) per desired agent holder.

    An existing holder with the same URL is left alone (the browser keeps its
    agent list current); otherwise one is created with a stable UUID.
    """
    known = {normalize_url(str(c.get("url", ""))): c for c in existing}
    plan = []
    for agent in desired:
        current = known.get(normalize_url(agent["url"]))
        if current is not None:
            plan.append(("unchanged", str(current.get("uuid")), {"url": agent["url"]}))
            continue
        sid = source_uuid(agent["url"] + "#agent")
        payload = {"uuid": sid, "url": agent["url"], "headers": {}, "copilots": []}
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
            manifest = _request("GET", f"{agent['local_url']}/agents.json")
            if not isinstance(manifest, dict) or not manifest:
                raise SeedError("agents.json is empty or not an object")
            reachable.append(agent)
        except SeedError as exc:
            failures += 1
            print(f"seed: SKIP agent {agent['name']} ({agent['url']}): {exc}")
    url = f"{settings['backend_url']}/pro/custom-copilot"
    existing = _request("GET", url, api) or []
    for action, _sid, payload in plan_agents(existing, reachable):
        if action == "create":
            _request("PUT", url, api, payload)
        print(f"seed: {action:9} agent {payload['url']}")
    return failures


def seed(env: dict[str, str], env_dir: Path, wait: int) -> int:
    """Register every backend; return the number of backends that failed."""
    generated = read_env_file(env_dir / "generated.env")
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
    return failures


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
