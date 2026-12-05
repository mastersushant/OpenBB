"""Self-checks for the Docker deploy helpers (no Docker needed).

python -m pytest deploy/docker/tests -q
"""

# ruff: noqa: S101, S603, S607, D103
# pylint: disable=import-error,wrong-import-position,missing-function-docstring,redefined-outer-name
from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parent.parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, DOCKER_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


stack_status = _load("stack_status")
init_secrets = _load("init_secrets")
healthcheck = _load("healthcheck")


def row(name: str, verdict: str, note: str = ""):
    return (name, "-", verdict, "0", note)


# --- F1: settle logic ---------------------------------------------------------
def test_waiting_ok_only_during_first_time_setup():
    rows = [row("a", "healthy"), row("b", "waiting", "WAITING for owner")]
    assert stack_status._settled(rows, allow_waiting=True)
    assert not stack_status._settled(rows, allow_waiting=False)
    assert [r[0] for r in stack_status._failures(rows, False)] == ["b"]


@pytest.mark.parametrize("bad", ["unhealthy", "auth-failed", "exited", "starting"])
def test_bad_states_never_settle(bad):
    rows = [row("a", "healthy"), row("b", bad)]
    assert not stack_status._settled(rows, True)
    assert not stack_status._settled(rows, False)


def test_empty_is_not_settled():
    assert not stack_status._settled([], True)


def _info(note: str, status: str = "unhealthy") -> dict:
    return {
        "Name": "/openbb-x",
        "State": {
            "Status": "running",
            "Health": {"Status": status, "Log": [{"Output": note}]},
        },
        "NetworkSettings": {"Ports": {}},
        "RestartCount": 0,
    }


def test_auth_failure_is_not_waiting():
    assert stack_status._row(_info("AUTH_FAILED: DB login failed"))[2] == "auth-failed"
    assert (
        stack_status._row(_info("WAITING for DB access: unreachable"))[2] == "waiting"
    )
    assert stack_status._row(_info("UNHEALTHY: x"))[2] == "unhealthy"


def test_placeholders_detection(tmp_path):
    assert stack_status.placeholders_present(tmp_path)  # missing file
    (tmp_path / "secrets.env").write_text("# CHANGE_ME in a comment\nA=ok\n")
    assert not stack_status.placeholders_present(tmp_path)
    (tmp_path / "secrets.env").write_text("A=ok\nDB_PASSWORD=CHANGE_ME\n")
    assert stack_status.placeholders_present(tmp_path)


# --- F1: healthcheck distinguishes unreachable from auth failure ---------------
def test_db_auth_failure_is_auth_failed_not_waiting(monkeypatch):
    env = {
        "DB_HOST": "h",
        "DB_USER": "u",
        "DB_PASSWORD": "p",
        "DB_NAME": "d",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    class Conn:
        def __init__(self, *a, **k):
            raise RuntimeError(1045, "denied")

    fake = type(sys)("pymysql")
    fake.connect = Conn
    monkeypatch.setitem(sys.modules, "pymysql", fake)
    monkeypatch.setattr(
        healthcheck.socket,
        "create_connection",
        lambda *a, **k: __import__("contextlib").nullcontext(),
    )
    assert healthcheck._check_db().startswith("AUTH_FAILED")

    def refuse(*a, **k):
        raise OSError("refused")

    monkeypatch.setattr(healthcheck.socket, "create_connection", refuse)
    assert healthcheck._check_db().startswith("WAITING")


def test_healthcheck_reads_secret_files(tmp_path, monkeypatch):
    f = tmp_path / "pw"
    f.write_text("s3cret")
    monkeypatch.setenv("DB_PASSWORD_FILE", str(f))
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    assert healthcheck._getenv("DB_PASSWORD") == "s3cret"
    f.write_text("CHANGE_ME")
    assert healthcheck._unfilled("DB_PASSWORD") == ["DB_PASSWORD"]


def test_llm_waiting_message_mentions_tunnel(monkeypatch):
    monkeypatch.setenv("LITELLM_BASE_URL", "http://192.168.48.1:14000")
    monkeypatch.setenv("LITELLM_API_KEY", "sk-test")
    monkeypatch.delenv("LITELLM_API_KEY_FILE", raising=False)

    def refuse(*a, **k):
        raise OSError("refused")

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", refuse)
    note = healthcheck._check_llm()
    assert note.startswith("WAITING")
    assert "LLM tunnel not connected (start the PC tunnel task)" in note
    assert "firewall" not in note
    # stack_status must still classify it as `waiting`
    assert stack_status._row(_info(note))[2] == "waiting"


def test_compose_points_llm_at_gateway_relay():
    text = (DOCKER_DIR / "compose.yaml").read_text(encoding="utf-8")
    assert not any(
        line.strip().startswith("<<") for line in text.splitlines()
    )  # repo validator rejects merge keys
    assert (
        text.count("LITELLM_BASE_URL: http://${OPENBB_NET_GATEWAY:-192.168.48.1}:14000")
        == 5  # x-openbb-env, 3 services, advisor-demo (#1489)
    )
    assert "OPENBB_NET_SUBNET:-192.168.48.0/20" in text
    assert "bind=${OPENBB_NET_GATEWAY:-192.168.48.1}" in text
    assert "network_mode: host" in text


def test_render_runtime_drops_compose_owned_base_urls(tmp_path):
    (tmp_path / "secrets.env").write_text(
        "DB_HOST=h\nLITELLM_BASE_URL=http://lan:4000\n"
        "COPILOT_PROXY_BASE_URL=http://lan:4000/v1\nLITELLM_API_KEY=l1\n"
    )
    init_secrets.render_runtime(tmp_path)
    runtime = (tmp_path / "runtime.env").read_text()
    assert "DB_HOST=h" in runtime
    assert "BASE_URL" not in runtime
    assert "BASE_URL" not in init_secrets.SECRETS_TEMPLATE.replace(
        "LITELLM_BASE_URL / COPILOT_PROXY_BASE_URL", ""
    )


# --- F3: secrets rendering------------------------------------------------------
def test_render_runtime_splits_secrets(tmp_path):
    (tmp_path / "secrets.env").write_text(
        "DB_HOST=h\nDB_PASSWORD='pw1'\nFMP_API_KEY=k1\nLITELLM_API_KEY=l1\n"
        "FMP_CACHED_API_KEY=k2\nCOPILOT_PROXY_API_KEY=l2\nOTHER_URL=http://x\n"
    )
    init_secrets.render_runtime(tmp_path)
    runtime = (tmp_path / "runtime.env").read_text()
    assert "DB_HOST=h" in runtime and "OTHER_URL=http://x" in runtime
    for secret in ("pw1", "k1", "l1", "k2", "l2", "PASSWORD", "API_KEY"):
        assert secret not in runtime
    assert (tmp_path / "secrets" / "db_password").read_text() == "pw1"
    if os.name == "posix":
        for p in (tmp_path / "secrets").iterdir():
            assert stat.S_IMODE(p.stat().st_mode) == 0o600
        assert stat.S_IMODE((tmp_path / "runtime.env").stat().st_mode) == 0o600
    # edits are picked up on the next run
    (tmp_path / "secrets.env").write_text("DB_PASSWORD=new\n")
    init_secrets.render_runtime(tmp_path)
    assert (tmp_path / "secrets" / "db_password").read_text() == "new"


def test_compose_has_no_secret_env_file():
    text = (DOCKER_DIR / "compose.yaml").read_text()
    assert "/secrets.env" not in text
    for name in ("db_password", "fmp_api_key", "litellm_api_key"):
        assert f"file: ${{OPENBB_ENV_DIR:?set by compose.sh}}/secrets/{name}" in text


# --- shell ----------------------------------------------------------------------
@pytest.mark.skipif(
    shutil.which("shellcheck") is None, reason="shellcheck not installed"
)
@pytest.mark.parametrize(
    "script", ["remote.sh", "entrypoint.sh", "deploy.sh", "compose.sh"]
)
def test_shellcheck_clean(script):
    result = subprocess.run(
        ["shellcheck", "-x", str(DOCKER_DIR / script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout


def test_remote_builds_before_flipping_current():
    body = (DOCKER_DIR / "remote.sh").read_text()
    install = body[body.index("cmd_install() {") : body.index("cmd_rollback() {")]
    assert install.index("build_release") < install.index("flip_current")
    assert "trap 'on_error" in body and "up -d --build\n" not in body


def test_jobs_worker_stops_fast_and_is_recreated_last():
    compose = (DOCKER_DIR / "compose.yaml").read_text()
    block = compose[compose.index("  jobs-worker:") : compose.index("  mcp-server:")]
    assert "stop_grace_period: 60s" in block and "init: true" in block
    body = (DOCKER_DIR / "remote.sh").read_text()
    start = body[body.index("start_stack() {") : body.index("# ERR trap")]
    last = "up -d --no-deps jobs-worker"
    assert start.index("grep -vx jobs-worker") < start.index(last)


# --- #1486: Portfolio API token and MYSQL_* mapping ---------------------------
def test_portfolio_api_token_generated_once_and_kept(tmp_path):
    assert init_secrets.ensure_portfolio_api_token(tmp_path) is True
    path = tmp_path / "secrets" / "portfolio_api_token"
    first = path.read_text()
    assert len(first) >= 40 and first == first.strip()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert init_secrets.ensure_portfolio_api_token(tmp_path) is False
    assert path.read_text() == first
    # render_runtime rewrites secrets/* from secrets.env but never this file
    (tmp_path / "secrets.env").write_text("DB_PASSWORD=x\n")
    init_secrets.render_runtime(tmp_path)
    assert path.read_text() == first
    path.write_text("")
    assert init_secrets.ensure_portfolio_api_token(tmp_path) is True
    assert path.read_text() and path.read_text() != first


def _service_block(compose: str, name: str) -> str:
    lines = compose.splitlines()
    start = lines.index(f"  {name}:")
    end = start + 1
    while end < len(lines) and (
        not lines[end].strip() or lines[end].startswith("    ")
    ):
        end += 1
    return "\n".join(lines[start:end])


def test_portfolio_api_token_mounted_only_into_portfolio_consumers():
    compose = (DOCKER_DIR / "compose.yaml").read_text()
    assert (
        "file: ${OPENBB_ENV_DIR:?set by compose.sh}/secrets/portfolio_api_token"
        in compose
    )
    block = _service_block(compose, "portfolio-api")
    assert "- portfolio_api_token" in block
    assert "PORTFOLIO_API_TOKEN_FILE: /run/secrets/portfolio_api_token" in block
    assert 'OPENBB_MAP_DB_TO_MYSQL: "1"' in block
    assert "PORTFOLIO_API_TOKEN:" not in compose  # never a plain env value
    # portfolio-intel-ux reads positions from portfolio-api (#1494): it gets
    # the token file, never DB credentials (no MYSQL mapping).
    pi = _service_block(compose, "portfolio-intel-ux")
    assert "- portfolio_api_token" in pi
    assert "PORTFOLIO_API_TOKEN_FILE: /run/secrets/portfolio_api_token" in pi
    assert "PI_PORTFOLIO_API_URL: http://portfolio-api:6902" in pi
    assert "MYSQL_" not in pi
    assert "OPENBB_MAP_DB_TO_MYSQL" not in pi
    for other in ("openbb-api", "jobs-worker", "mcp-server"):
        other_block = _service_block(compose, other)
        assert other_block.strip()
        assert "portfolio_api_token" not in other_block
        assert "OPENBB_MAP_DB_TO_MYSQL" not in other_block
    for other in ("openbb-api", "portfolio-intel-ux", "jobs-worker", "mcp-server"):
        assert "OPENBB_MAP_DB_TO_MYSQL" not in _service_block(compose, other)


def test_principal_accounts_file_is_an_optional_host_secret():
    compose = (DOCKER_DIR / "compose.yaml").read_text()
    pi = _service_block(compose, "portfolio-intel-ux")
    # unset host path: the env var is empty and /dev/null is mounted, so the
    # resolver sees no list and allows all of the owner's accounts
    assert (
        "PI_PRINCIPAL_ACCOUNTS_FILE: "
        "${PI_PRINCIPAL_ACCOUNTS_HOST_FILE:+/run/secrets/pi_principal_accounts}"
    ) in pi
    assert "source: ${PI_PRINCIPAL_ACCOUNTS_HOST_FILE:-/dev/null}" in pi
    assert "target: /run/secrets/pi_principal_accounts" in pi
    assert "pi_principal_accounts" not in _service_block(compose, "portfolio-api")


def _posix(path: Path) -> str:
    return path.as_posix()


@pytest.mark.skipif(shutil.which("sh") is None, reason="sh not available")
def test_entrypoint_maps_db_to_mysql_only_when_opted_in(tmp_path):
    secret = tmp_path / "db_password"
    secret.write_text("synthetic-pw")
    base = {
        "PATH": os.environ.get("PATH", ""),
        "DB_HOST": "db.example",
        "DB_PORT": "3306",
        "DB_USER": "u",
        "DB_NAME": "n",
        "DB_PASSWORD_FILE": _posix(secret),
        "MYSQL_PORT": "9",
    }
    probe = (
        'printf "%s|%s|%s|%s|%s" "${MYSQL_HOST:-}" "${MYSQL_PORT:-}" '
        '"${MYSQL_USER:-}" "${MYSQL_DATABASE:-}" "${MYSQL_PASSWORD:-}"'
    )
    entry = _posix(DOCKER_DIR / "entrypoint.sh")
    on = subprocess.run(
        ["sh", entry, "sh", "-c", probe],
        env={**base, "OPENBB_MAP_DB_TO_MYSQL": "1"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert on.stdout == "db.example|9|u|n|synthetic-pw"
    off = subprocess.run(
        ["sh", entry, "sh", "-c", probe],
        env=base,
        capture_output=True,
        text=True,
        check=True,
    )
    assert off.stdout == "|9|||"


# --- #1486 F2: no access logs carrying owner/account query values ------------
def test_api_services_run_without_access_log():
    compose = (DOCKER_DIR / "compose.yaml").read_text()
    for name in ("openbb-api", "portfolio-api"):
        block = _service_block(compose, name)
        flat = " ".join(
            block.replace('"', " ").replace(",", " ").replace("- ", " ").split()
        )
        assert "--access_log false" in flat, name
    for name in ("portfolio-intel-ux", "workspace-backend"):
        assert "--no-access-log" in _service_block(compose, name), name
    assert "LOG_LEVEL: WARNING" in _service_block(compose, "workspace-backend")
    caddyfile = (DOCKER_DIR / "gateway" / "Caddyfile").read_text()
    directives = [
        ln.strip() for ln in caddyfile.splitlines() if not ln.strip().startswith("#")
    ]
    assert not any(d == "log" or d.startswith("log ") for d in directives)


# --- #1486 F1: HTTPS gateway is the only LAN entry point ---------------------
def test_gateway_is_only_lan_listener():
    compose = (DOCKER_DIR / "compose.yaml").read_text()
    gateway = _service_block(compose, "gateway")
    assert "image: caddy:2." in gateway and "restart: unless-stopped" in gateway
    assert "healthcheck:" in gateway and '"0.0.0.0:443:443"' in gateway
    published = [
        ln.strip()
        for ln in compose.splitlines()
        if ln.strip().startswith('- "') and ln.count(":") >= 2
    ]
    lan = [p for p in published if "0.0.0.0" in p]  # noqa: S104
    assert lan == ['- "0.0.0.0:443:443"', '- "0.0.0.0:80:80"']
    for port in ("6900", "6902", "6120", "6130", "8001", "1420", "1421"):
        assert f'- "${{OPENBB_HTTP_BIND:-127.0.0.1}}:{port}:' in compose, port
    sh = (DOCKER_DIR / "compose.sh").read_text()
    assert "OPENBB_HTTP_BIND=127.0.0.1" in sh and 'OPENBB_EXPOSE_HTTP:-}" = "1"' in sh


def test_caddyfile_routes_every_backend_with_internal_tls():
    caddyfile = (DOCKER_DIR / "gateway" / "Caddyfile").read_text()
    assert "tls internal" in caddyfile
    for prefix, upstream in (
        ("/api/workspace/*", "workspace-backend:8000"),
        ("/portfolio-api/*", "portfolio-api:6902"),
        ("/intel/*", "portfolio-intel-ux:6120"),
        ("/openbb/*", "openbb-api:6900"),
        ("/advisor-demo/*", "advisor-demo:6130"),
    ):
        block = caddyfile.split(f"handle_path {prefix} {{", 1)[1]
        block = block.split("\n\t}\n", 1)[0]
        assert f"reverse_proxy {upstream}" in block, prefix
    # same-origin GETs carry no Origin; the backend needs one (browser only)
    ws = caddyfile.split("handle_path /api/workspace/* {", 1)[1].split("\n\t}\n")[0]
    assert "header Sec-Fetch-Site same-origin" in ws and "not header Origin *" in ws
    assert "request_header @sameorigin Origin https://{$OPENBB_PUBLIC_HOST}" in ws
    assert "reverse_proxy mcp-server:8001" in caddyfile
    # case-insensitive matching: a /mcp* prefix would hijack /McpTools*.js
    assert "@mcp path /mcp /mcp/*" in caddyfile and "handle @mcp {" in caddyfile
    assert "/mcp*" not in caddyfile
    assert "reverse_proxy workspace:80" in caddyfile


def test_backend_env_urls_use_gateway_and_resync_in_place(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENBB_PUBLIC_IP", "192.0.2.10")
    urls = init_secrets.backend_urls("lan.example", "1420")
    assert urls["FRONTENDURL"] == "https://lan.example"
    assert urls["SELFURL"] == "https://lan.example/api/workspace"
    assert urls["BACKEND_CORS_ORIGINS"].split(",")[0] == "https://lan.example"
    path = tmp_path / "backend.env"
    path.write_text(
        "JWT_SECRET=keep-me\nFRONTENDURL=http://lan.example:1420\n"
        "BACKEND_CORS_ORIGINS=http://lan.example:1420\n# FRONTENDURL=comment\n",
        encoding="utf-8",
    )
    assert init_secrets.sync_backend_urls(path, urls) is True
    text = path.read_text(encoding="utf-8")
    assert "JWT_SECRET=keep-me\n" in text and "# FRONTENDURL=comment\n" in text
    assert "FRONTENDURL=https://lan.example\n" in text
    assert "SELFURL=https://lan.example/api/workspace\n" in text
    assert (
        "http://lan.example:1420\n" not in text.split("BACKEND_CORS_ORIGINS=")[1][:30]
    )
    assert init_secrets.sync_backend_urls(path, urls) is False  # idempotent
    assert init_secrets.sync_backend_urls(tmp_path / "missing.env", urls) is False


def test_remote_exports_only_the_public_ca_certificate():
    body = (DOCKER_DIR / "remote.sh").read_text()
    fn = body[body.index("export_gateway_ca() {") : body.index("start_stack() {")]
    assert "/data/caddy/pki/authorities/local/root.crt" in fn
    assert ".key" not in fn
    start = body[body.index("start_stack() {") : body.index("# ERR trap")]
    assert "export_gateway_ca" in start
    assert "openbb-gateway-data" in (DOCKER_DIR / "backup.sh").read_text()


def test_init_secrets_takes_public_host_from_generated_env(tmp_path, monkeypatch):
    """remote.sh runs init_secrets without compose.sh's env (#1486 F1)."""
    release = tmp_path / "release"
    template = release / "third_party/workspace/backend-api/backend/envs"
    template.mkdir(parents=True)
    (template / ".env.sqlite.example").write_text("A=1\n", encoding="utf-8")
    env_dir = tmp_path / "env"
    ws = env_dir / "workspace"
    ws.mkdir(parents=True)
    (env_dir / "generated.env").write_text(
        "OPENBB_PUBLIC_HOST=lan.example\nOPENBB_PUBLIC_IP=192.0.2.7\n", encoding="utf-8"
    )
    (ws / "backend.env").write_text(
        "JWT_SECRET=keep\nFRONTENDURL=http://lan.example:1420\n", encoding="utf-8"
    )
    for key in ("OPENBB_PUBLIC_HOST", "OPENBB_PUBLIC_IP"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENBB_ENV_DIR", str(env_dir))
    monkeypatch.setenv("OPENBB_RELEASE_DIR", str(release))
    assert init_secrets.main() == 0
    text = (ws / "backend.env").read_text(encoding="utf-8")
    assert "FRONTENDURL=https://lan.example\n" in text
    assert "http://192.0.2.7:1420" in text and "JWT_SECRET=keep\n" in text
    # without any public host the placeholder never overwrites real URLs
    (env_dir / "generated.env").write_text("X=1\n", encoding="utf-8")
    assert init_secrets.main() == 0
    assert "FRONTENDURL=https://lan.example\n" in (ws / "backend.env").read_text()


def test_import_wizard_token_is_generated_once(tmp_path):
    """#1488: init_secrets creates secrets/import_wizard_token like #1486's."""
    assert init_secrets.ensure_token_file(tmp_path, "import_wizard_token")
    path = tmp_path / "secrets" / "import_wizard_token"
    first = path.read_text(encoding="utf-8")
    assert len(first) >= 40 and "\n" not in first
    assert not init_secrets.ensure_token_file(tmp_path, "import_wizard_token")
    assert path.read_text(encoding="utf-8") == first


# --- backup status folder (#1515) -------------------------------------------
def _bash() -> str | None:
    """Return a real bash, never Windows' WSL relay (System32 bash.exe)."""
    found = shutil.which("bash")
    if found and os.name == "nt":
        low = found.lower()
        if "system32" in low or "windowsapps" in low:
            return None
    return found


BASH = _bash()


def _record_status(tmp_path: Path, status_log_is_dir: bool):
    """Run backup.sh's own record_status() (sourced from the script)."""
    status = tmp_path / "status"
    status.mkdir()
    if status_log_is_dir:
        # Unwritable status log (stands in for a root-owned status/ dir that
        # Docker created first; a directory is unwritable even for root).
        (status / "backup-status.log").mkdir()
    script = _posix(DOCKER_DIR / "backup.sh")
    probe = (
        "set -euo pipefail\n"
        f"eval \"$(sed -n '/^record_status() {{/,/^}}/p' '{script}')\"\n"
        f"status_dir='{_posix(status)}'; kind=manual\n"
        "record_status ok\n"
        "echo survived\n"
    )
    result = subprocess.run(
        [str(BASH), "-c", probe],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return result, status / "backup-status.log"


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_backup_warns_loudly_when_status_log_unwritable(tmp_path):
    result, _ = _record_status(tmp_path, status_log_is_dir=True)
    # The backup itself carries on (set -e must not trip on the status line).
    assert result.returncode == 0 and "survived" in result.stdout, result.stderr
    assert "WARNING" in result.stderr and "backup-status.log" in result.stderr


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_backup_writes_status_line_without_warning(tmp_path):
    result, log = _record_status(tmp_path, status_log_is_dir=False)
    assert result.returncode == 0 and "survived" in result.stdout, result.stderr
    assert "WARNING" not in result.stderr
    assert log.read_text().strip().endswith(" ok manual")


def test_remote_up_precreates_backup_status_dir_before_compose():
    body = (DOCKER_DIR / "remote.sh").read_text()
    ensure = body.split("ensure_dirs() {", 1)[1].split("\n}\n", 1)[0]
    assert '"$BACKUPS/status"' in ensure
    up = body.split("cmd_up() {", 1)[1].split("\n}\n", 1)[0]
    assert "ensure_dirs" in up
    assert up.index("ensure_dirs") < up.index("start_stack")
