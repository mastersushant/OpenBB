#!/usr/bin/env python3
"""Generate the stack's internal secrets on the Docker host (never printed).

Run by remote.sh on every deploy; it only creates files that are missing,
so existing secrets (and therefore Workspace logins, stored data
encrypted with the AES key, and widget tokens) survive redeploys.

Creates, all mode 600 under OPENBB_ENV_DIR:

* ``secrets.env``: owner TEMPLATE with placeholder values only (FMP key,
  MySQL ``fmp_user`` password, LiteLLM URL and key). The owner fills it in.
* ``generated.env``: ``PI_WIDGET_BACKEND_TOKEN`` (as the Windows installer
  does when absent).
* ``secrets/portfolio_api_token``: the Portfolio API bearer token (#1486),
  generated the same way when missing or empty. compose mounts it only into
  portfolio-api; seed_workspace.py puts it in the Portfolio connection's
  headers. It is not derived from ``secrets.env``.
* ``secrets/import_wizard_token``: the import wizard's bearer token (#1488),
  generated the same way; mounted only into import-wizard and added by
  seed_workspace.py to the Document Import connection's headers.
* ``secrets/advisor_demo_token``: the advisor demo's bearer token (PR #1491
  F1), generated the same way; mounted only into advisor-demo and added by
  seed_workspace.py to the Advisor Demo connection and custom agent headers.
* ``secrets/siteping_reporter_token``: the feedback reporter token (PR #1491
  F2), generated the same way; mounted only into siteping and saved by
  seed_workspace.py on the Advisor Demo connection, where the Workspace
  overlay (logged-in sessions only) reads it.
* ``secrets/siteping_inbox_key``: the feedback triage inbox key (#1490),
  generated the same way; mounted only into siteping. ``secrets/
  gitea_feedback_token`` is the owner's Gitea token: created EMPTY when
  missing (so compose can start) and never written otherwise.
* ``workspace/backend.env``: Workspace backend settings with the same
  overrides as scripts/setup_self_hosted_workspace.ps1 (#1261), adapted to
  the HTTPS gateway origin, with freshly generated JWT/AES/storage secrets.
  Its browser-facing URL keys are re-synced on every run (#1486 F1).
* ``workspace/admin-config.toml`` and ``workspace/admin-credentials.json``:
  the local Workspace admin login (read it on the Docker host; never copy it).

* ``runtime.env`` and ``secrets/<name>``: derived from ``secrets.env`` on
  EVERY run (the owner edits only ``secrets.env``). Secret values go to
  mode-600 files that compose mounts at ``/run/secrets/<name>``; everything
  else goes to ``runtime.env``. Containers therefore never carry the secret
  values in their environment (``docker inspect``).

The Workspace template (``backend/envs/.env.sqlite.example``) is read from
the release tree; the submodule itself is not modified.
"""

# Operator CLI: prints are its output, docker is resolved from PATH.
# ruff: noqa: T201, S603, S607

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
from pathlib import Path

SECRETS_TEMPLATE = """\
# OpenBB the Docker host stack secrets: TEMPLATE (placeholders only).
# The owner fills in every CHANGE_ME value on the Docker host. Keep mode 600.
# Never commit, print or copy this file. After editing, run:
#   ~/openbb-env/current/deploy/docker/remote.sh up

# FMP data provider key (read as fmp_api_key / fmp_cached_api_key credentials)
FMP_API_KEY=CHANGE_ME
FMP_CACHED_API_KEY=CHANGE_ME

# MySQL fmp_cached database on the owner's PC (LAN, firewall scoped to the Docker host)
DB_HOST=CHANGE_ME_DB_HOST
DB_PORT=3306
DB_USER=fmp_user
DB_PASSWORD=CHANGE_ME
DB_NAME=openbb_fmp_cache_test

# LiteLLM proxy on the owner's PC (loopback-only there). It is reached through
# a reverse ssh tunnel + the openbb-llm-relay container; the base URLs are set
# by compose.yaml (LITELLM_BASE_URL / COPILOT_PROXY_BASE_URL), not here.
LITELLM_API_KEY=CHANGE_ME
# portfolio-api custom copilot reads this name; keep it equal to the above
COPILOT_PROXY_API_KEY=CHANGE_ME
"""


# secrets.env key -> file name under ~/openbb-env/secrets/ (and compose secret)
SECRET_FILES = {
    "DB_PASSWORD": "db_password",
    "FMP_API_KEY": "fmp_api_key",
    "FMP_CACHED_API_KEY": "fmp_cached_api_key",
    "LITELLM_API_KEY": "litellm_api_key",
    "COPILOT_PROXY_API_KEY": "copilot_proxy_api_key",
}


# Generated (not derived from secrets.env), so render_runtime never rewrites it.
PORTFOLIO_API_TOKEN_FILE = "portfolio_api_token"  # noqa: S105  # nosec B105
IMPORT_WIZARD_TOKEN_FILE = "import_wizard_token"  # noqa: S105  # nosec B105
# Feedback service (#1490): generated inbox key; the Gitea token is the owner's.
SITEPING_INBOX_KEY_FILE = "siteping_inbox_key"
# PR #1491: advisor-demo bearer token and the feedback reporter token.
ADVISOR_DEMO_TOKEN_FILE = "advisor_demo_token"  # noqa: S105  # nosec B105
SITEPING_REPORTER_TOKEN_FILE = "siteping_reporter_token"  # noqa: S105  # nosec B105
GITEA_FEEDBACK_TOKEN_FILE = "gitea_feedback_token"  # noqa: S105  # nosec B105

# Owned by compose.yaml (tunnel relay on the network gateway); a stale value in
# secrets.env must not reach runtime.env.
COMPOSE_OWNED = frozenset({"LITELLM_BASE_URL", "COPILOT_PROXY_BASE_URL"})


def parse_env(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines like compose's env_file (comments, quotes)."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _replace_private(path: Path, text: str) -> None:
    """Atomically (re)write ``path`` with mode 600."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    tmp.chmod(0o600)
    os.replace(tmp, path)


def render_runtime(env_dir: Path) -> None:
    """Split secrets.env into ``secrets/*`` files and ``runtime.env``."""
    values = parse_env((env_dir / "secrets.env").read_text(encoding="utf-8"))
    secrets_dir = env_dir / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    secrets_dir.chmod(0o700)
    for key, name in SECRET_FILES.items():
        # No trailing newline: the value is read verbatim.
        _replace_private(secrets_dir / name, values.get(key, ""))
    runtime = "".join(
        f"{key}={value}\n"
        for key, value in values.items()
        if key not in SECRET_FILES and key not in COMPOSE_OWNED
    )
    _replace_private(env_dir / "runtime.env", runtime)


def _token(nbytes: int) -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(nbytes)).rstrip(b"=").decode()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _service_token(signing_secret: str) -> str:
    header = _b64url(b'{"alg":"HS256","typ":"JWT"}')
    payload = _b64url(b'{"sub":"pro"}')
    unsigned = f"{header}.{payload}"
    signature = hmac.new(signing_secret.encode(), unsigned.encode(), hashlib.sha256)
    return f"{unsigned}.{_b64url(signature.digest())}"


def _write_private(path: Path, text: str) -> bool:
    """Create ``path`` with mode 600; return False when it already exists."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return True


def ensure_portfolio_api_token(env_dir: Path) -> bool:
    """Create ``secrets/portfolio_api_token`` when missing or empty (#1486)."""
    return ensure_token_file(env_dir, PORTFOLIO_API_TOKEN_FILE)


def ensure_token_file(env_dir: Path, name: str) -> bool:
    """Create ``secrets/<name>`` with a fresh token when missing or empty."""
    path = env_dir / "secrets" / name
    if path.is_file() and path.read_text(encoding="utf-8").strip():
        path.chmod(0o600)
        return False
    # No trailing newline: the value is read verbatim.
    _replace_private(path, _token(32))
    return True


PLACEHOLDER_HOST = "docker-host.example"


def ensure_owner_file(env_dir: Path, name: str) -> bool:
    """Create an EMPTY ``secrets/<name>`` (mode 600) when missing; never touch content.

    Compose needs the file to exist to start the service; the owner writes
    the value (the feedback service runs without Gitea while it is empty).
    """
    path = env_dir / "secrets" / name
    if path.is_file():
        path.chmod(0o600)
        return False
    _replace_private(path, "")
    return True


def public_address(env_dir: Path, key: str, default: str = "") -> str:
    """``key`` from the process env, else from ``generated.env`` (as compose.sh)."""
    value = os.environ.get(key, "")
    if not value:
        path = env_dir / "generated.env"
        if path.is_file():
            value = parse_env(path.read_text(encoding="utf-8")).get(key, "")
    return value or default


def backend_urls(
    public_host: str, frontend_port: str, public_ip: str = ""
) -> dict[str, str]:
    """Browser-facing Workspace URLs: the HTTPS gateway origin (#1486 F1).

    The plain-HTTP frontend origins stay in the CORS list for the
    ``OPENBB_EXPOSE_HTTP=1`` escape hatch.
    """
    frontend = f"https://{public_host}"
    origins = ",".join(
        dict.fromkeys(
            [
                frontend,
                f"http://{public_host}:{frontend_port}",
                *(
                    f"http://{host}:{frontend_port}"
                    for host in (public_ip or os.environ.get("OPENBB_PUBLIC_IP"),)
                    if host
                ),
            ]
        )
    )
    return {
        "FRONTENDURL": frontend,
        "SELFURL": f"{frontend}/api/workspace",
        "PROURL": frontend,
        "BACKEND_CORS_ORIGINS": origins,
    }


def sync_backend_urls(path: Path, urls: dict[str, str]) -> bool:
    """Rewrite only the URL keys of an existing ``backend.env``.

    ``backend.env`` is created once (it holds the JWT/AES secrets), so a
    change of the browser-facing origin must be applied in place. Every other
    line is kept verbatim. Returns True when the file changed.
    """
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    seen: set[str] = set()
    lines = []
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in urls and not line.lstrip().startswith("#"):
            lines.append(f"{key}={urls[key]}")
            seen.add(key)
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in urls.items() if key not in seen)
    new = "\n".join(lines) + "\n"
    if new == text:
        return False
    _replace_private(path, new)
    return True


def _backend_env(
    template: Path, public_host: str, frontend_port: str, public_ip: str = ""
) -> str:
    values: dict[str, str] = {}
    for line in template.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key, value = stripped.split("=", 1)
            values[key.strip()] = value
    jwt_secret = _token(64)
    urls = backend_urls(public_host, frontend_port, public_ip)
    values.update(
        {
            "DATABASE_TYPE": "sqlite",
            "DB_PATH": "/opt/code/local_storage/workspace.db",
            "REDIS_HOST": "workspace-redis",
            "REDIS_PASS": "",
            "MODE": "onprem",
            "JWT_SECRET": jwt_secret,
            "OPENBB_AUTH_TOKEN": _service_token(jwt_secret),
            "OPENBB_AES_KEY": _token(32),
            "FRONTENDURL": urls["FRONTENDURL"],
            "SELFURL": urls["SELFURL"],
            "PROURL": urls["PROURL"],
            "OPENBB_FRONTEND_USER_AGENT": "workspace-docker-host",
            "OPENBB_AI_USER_AGENT": "workspace-docker-host",
            "STORAGE_PROVIDER": "folder",
            "FOLDER_STORAGE_PATH": "/opt/code/local_storage",
            "LOCAL_STORAGE_SECRET_KEY": _token(48),
            "DISABLE_REGISTRATION": "1",
            "DISABLE_CORS": "0",
            "BACKEND_CORS_ORIGINS": urls["BACKEND_CORS_ORIGINS"],
            "HUBSPOT": "0",
            "PROMETHEUS": "0",
            "WORKERS": "1",
        }
    )
    return "".join(f"{key}={value}\n" for key, value in values.items())


def main() -> int:
    """Run the command-line entry point."""
    env_dir = Path(os.environ["OPENBB_ENV_DIR"])
    release = Path(os.environ["OPENBB_RELEASE_DIR"])
    # remote.sh runs this without compose.sh's environment, so fall back to
    # generated.env like compose.sh does (#1486 F1).
    public_host = public_address(env_dir, "OPENBB_PUBLIC_HOST", PLACEHOLDER_HOST)
    public_ip = public_address(env_dir, "OPENBB_PUBLIC_IP")
    frontend_port = os.environ.get("WORKSPACE_PORT", "1420")
    created: list[str] = []

    if _write_private(env_dir / "secrets.env", SECRETS_TEMPLATE):
        created.append("secrets.env (template)")
    if _write_private(
        env_dir / "generated.env", f"PI_WIDGET_BACKEND_TOKEN={_token(32)}\n"
    ):
        created.append("generated.env")

    if ensure_portfolio_api_token(env_dir):
        created.append("secrets/portfolio_api_token")
    if ensure_token_file(env_dir, IMPORT_WIZARD_TOKEN_FILE):
        created.append("secrets/import_wizard_token")
    if ensure_token_file(env_dir, SITEPING_INBOX_KEY_FILE):
        created.append("secrets/siteping_inbox_key")
    for name in (ADVISOR_DEMO_TOKEN_FILE, SITEPING_REPORTER_TOKEN_FILE):
        if ensure_token_file(env_dir, name):
            created.append(f"secrets/{name}")
    if ensure_owner_file(env_dir, GITEA_FEEDBACK_TOKEN_FILE):
        created.append("secrets/gitea_feedback_token (EMPTY: owner must fill it)")

    template = (
        release / "third_party/workspace/backend-api/backend/envs/.env.sqlite.example"
    )
    if not template.is_file():
        print("Workspace env template missing from the release tree", file=sys.stderr)
        return 1
    ws_dir = env_dir / "workspace"
    if _write_private(
        ws_dir / "backend.env",
        _backend_env(template, public_host, frontend_port, public_ip),
    ):
        created.append("workspace/backend.env")
    elif public_host != PLACEHOLDER_HOST and sync_backend_urls(
        ws_dir / "backend.env", backend_urls(public_host, frontend_port, public_ip)
    ):
        created.append("workspace/backend.env URLs (updated)")

    config = ws_dir / "admin-config.toml"
    if not config.exists():
        email = "workspace-admin@example.com"
        password = f"{_token(24)}A1!"
        _write_private(
            config,
            "[entity]\n"
            'name = "openbb-docker"\nseats = 10\naum = 0\n'
            'company_type = "CORPORATION"\norganization_size = "SMALL"\ncountry = "DOM"\n\n'
            "[[admins]]\n"
            f'email = "{email}"\nfirst_name = "Local"\nlast_name = "Admin"\n'
            f'password = "{password}"\n',
        )
        _write_private(
            ws_dir / "admin-credentials.json",
            json.dumps({"Email": email, "Password": password}, indent=2) + "\n",
        )
        created.append("workspace/admin-config.toml")

    render_runtime(env_dir)

    for path in [env_dir / "secrets.env", env_dir / "generated.env", *ws_dir.glob("*")]:
        if path.is_file():
            path.chmod(0o600)
    print(
        "secrets: created "
        + (", ".join(created) if created else "nothing (all present)")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
