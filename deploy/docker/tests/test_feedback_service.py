"""Self-checks for the in-app feedback service wiring (#1490), no Docker needed.

python -m pytest deploy/docker/tests -q
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parent.parent
PATCHES = DOCKER_DIR / "workspace-patches"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        f"feedback_{name}", DOCKER_DIR / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"feedback_{name}"] = module
    spec.loader.exec_module(module)
    return module


init_secrets = _load("init_secrets")


def _service(compose: str, name: str) -> str:
    lines = compose.splitlines()
    start = lines.index(f"  {name}:")
    end = start + 1
    while end < len(lines) and (
        not lines[end].strip() or lines[end].startswith("    ")
    ):
        end += 1
    return "\n".join(lines[start:end])


def test_siteping_service_is_loopback_only_with_file_secrets_and_host_store():
    compose = (DOCKER_DIR / "compose.yaml").read_text(encoding="utf-8")
    block = _service(compose, "siteping")
    assert "container_name: openbb-siteping" in block
    assert "image: openbb-siteping:${OPENBB_RELEASE" in block
    assert '- "${OPENBB_HTTP_BIND:-127.0.0.1}:6150:6150"' in block
    assert "${OPENBB_FEEDBACK_DIR:-/mnt/data1/openbb-feedback}:/data" in block
    assert "GITEA_TOKEN_FILE: /run/secrets/gitea_feedback_token" in block
    assert "healthcheck:" in block and 'user: "1000:1000"' in block
    # The token is a file secret, never an environment value.
    assert "GITEA_TOKEN:" not in block and "env_file" not in block
    for name in ("gitea_feedback_token", "siteping_inbox_key"):
        assert f"file: ${{OPENBB_ENV_DIR:?set by compose.sh}}/secrets/{name}" in compose
        users = [
            svc
            for svc in ("siteping", "portfolio-api", "import-wizard", "gateway")
            if f"- {name}" in _service(compose, svc)
        ]
        assert users == ["siteping"], name


def test_gateway_routes_feedback_same_origin():
    caddyfile = (DOCKER_DIR / "gateway" / "Caddyfile").read_text(encoding="utf-8")
    block = caddyfile.split("handle_path /feedback/* {", 1)[1].split("\n\t}\n", 1)[0]
    assert "reverse_proxy siteping:6150" in block
    assert "redir /feedback /feedback/ 308" in caddyfile
    # case-insensitive matching: a /feedback* prefix would hijack Feedback*.js chunks
    assert "/feedback*" not in caddyfile


def test_backup_and_remote_cover_the_feedback_store():
    backup = (DOCKER_DIR / "backup.sh").read_text(encoding="utf-8")
    assert "OPENBB_FEEDBACK_DIR:-/mnt/data1/openbb-feedback" in backup
    assert 'tar -czf "$dest/openbb-feedback.tar.gz" -C "$feedback_dir" .' in backup
    remote = (DOCKER_DIR / "remote.sh").read_text(encoding="utf-8")
    ensure = remote[
        remote.index("ensure_dirs() {") : remote.index("# Extract a release")
    ]
    assert 'mkdir -p -m 700 "$FEEDBACK"' in ensure


def test_pr1491_tokens_are_file_secrets_of_one_service_each():
    """F1/F2: advisor-demo and siteping each mount only their own token."""
    compose = (DOCKER_DIR / "compose.yaml").read_text(encoding="utf-8")
    services = ("siteping", "advisor-demo", "portfolio-api", "import-wizard", "gateway")
    for name, owner, var in (
        ("advisor_demo_token", "advisor-demo", "ADVISOR_DEMO_TOKEN_FILE"),
        ("siteping_reporter_token", "siteping", "SITEPING_REPORTER_TOKEN_FILE"),
    ):
        assert f"file: ${{OPENBB_ENV_DIR:?set by compose.sh}}/secrets/{name}" in compose
        users = [svc for svc in services if f"- {name}" in _service(compose, svc)]
        assert users == [owner], name
        assert f"{var}: /run/secrets/{name}" in _service(compose, owner)


def test_pr1491_init_secrets_generates_both_tokens(tmp_path, monkeypatch):
    for name in ("advisor_demo_token", "siteping_reporter_token"):
        assert init_secrets.ensure_token_file(tmp_path, name)
        value = (tmp_path / "secrets" / name).read_text(encoding="utf-8")
        assert len(value) >= 40
        assert not init_secrets.ensure_token_file(tmp_path, name)
        assert (tmp_path / "secrets" / name).read_text(encoding="utf-8") == value
    main = init_secrets.main.__code__.co_names
    assert "ADVISOR_DEMO_TOKEN_FILE" in main and "SITEPING_REPORTER_TOKEN_FILE" in main


def test_pr1491_gateway_strips_reporter_token_and_sets_image_csp():
    caddyfile = (DOCKER_DIR / "gateway" / "Caddyfile").read_text(encoding="utf-8")
    advisor = caddyfile.split("handle_path /advisor-demo/* {", 1)[1].split(
        "\n\t}\n", 1
    )[0]
    assert "request_header -X-OpenBB-Feedback-Token" in advisor
    frontend = caddyfile.rsplit("\thandle {", 1)[1]
    assert (
        "header Content-Security-Policy \"img-src 'self' data: blob:; base-uri 'self'\""
        in frontend
    )
    assert "reverse_proxy workspace:80" in frontend


def test_pr1491_reporter_token_flows_from_connection_to_widget():
    overlay = (PATCHES / "overlay" / "src" / "advisor" / "feedback.tsx").read_text(
        encoding="utf-8"
    )
    assert 'REPORTER_HEADER = "X-OpenBB-Feedback-Token"' in overlay
    assert "reporterToken," in overlay
    entry = (DOCKER_DIR / "siteping" / "widget-entry.js").read_text(encoding="utf-8")
    assert "window.__openbbFeedbackHost?.reporterToken?.()" in entry
    assert entry.count("...reporterHeaders()") == 1
    assert "headers: reporterHeaders()," in entry
    server = (DOCKER_DIR / "siteping" / "server.mjs").read_text(encoding="utf-8")
    assert '(principal.role === "maintainer" || action === "create")' in server
    assert 'action === "list"' not in server


def test_pr1491_no_owner_network_values_in_committed_defaults():
    """F4: real host values live in the host's generated.env only."""
    # Split so this file itself stays clean for the same `git grep`.
    owner_values = [
        "10\\.0\\.0" + "\\.",
        "masters" + "lab",
        "daa" + "ji",
        "pra" + "joria",
    ]
    pattern = re.compile("|".join(owner_values))
    hits = [
        f"{path.relative_to(DOCKER_DIR)}:{n}"
        for path in DOCKER_DIR.rglob("*")
        if path.is_file()
        and path.suffix
        in {
            ".yaml",
            ".yml",
            ".sh",
            ".py",
            ".mjs",
            ".js",
            ".md",
            ".tsx",
            ".ts",
            ".patch",
            "",
        }
        and "tests" not in path.relative_to(DOCKER_DIR).parts
        for n, line in enumerate(
            path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1
        )
        if pattern.search(line)
    ]
    assert hits == []
    compose = (DOCKER_DIR / "compose.yaml").read_text(encoding="utf-8")
    assert "${OPENBB_GITEA_URL:-http://gitea.example:3000}/api/v1" in compose
    compose_sh = (DOCKER_DIR / "compose.sh").read_text(encoding="utf-8")
    assert "_envval OPENBB_GITEA_URL" in compose_sh
    assert "_envval OPENBB_GITEA_FEEDBACK_REPO" in compose_sh


def test_inbox_key_generated_and_owner_token_never_overwritten(tmp_path):
    assert init_secrets.ensure_token_file(tmp_path, "siteping_inbox_key")
    key = (tmp_path / "secrets" / "siteping_inbox_key").read_text(encoding="utf-8")
    assert len(key) >= 40
    token = tmp_path / "secrets" / "gitea_feedback_token"
    assert init_secrets.ensure_owner_file(tmp_path, "gitea_feedback_token") is True
    assert token.read_text(encoding="utf-8") == ""
    token.write_text("owner-value", encoding="utf-8")
    assert init_secrets.ensure_owner_file(tmp_path, "gitea_feedback_token") is False
    assert token.read_text(encoding="utf-8") == "owner-value"
    assert not init_secrets.ensure_token_file(tmp_path, "siteping_inbox_key")


def test_overlay_pins_every_patched_file_and_hides_shared_with_me():
    pinned = {
        line.split()[1]
        for line in (PATCHES / "PINNED.sha256").read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    touched = set()
    for patch in sorted(PATCHES.glob("0*.patch")):
        for line in patch.read_text(encoding="utf-8").splitlines():
            if line.startswith("+++ b/"):
                touched.add(line[len("+++ b/") :])
    assert touched == pinned
    hide = (PATCHES / "0003-hide-shared-with-me.patch").read_text(encoding="utf-8")
    assert "+        {SHOW_SHARED_WITH_ME && (" in hide
    assert "+const SHOW_SHARED_WITH_ME = false as boolean;" in hide
    apply_sh = (PATCHES / "apply.sh").read_text(encoding="utf-8")
    assert (
        'grep -q "SHOW_SHARED_WITH_ME && (" src/components/LayoutAuth/AuthSidebar.tsx'
        in apply_sh
    )
    assert (
        'grep -q "FeedbackButton dashboardId" src/advisor/AdvisorContextHeader.tsx'
        in apply_sh
    )


def test_feedback_overlay_tags_widgets_and_loads_same_origin_script():
    overlay = PATCHES / "overlay" / "src" / "advisor"
    feedback = (overlay / "feedback.tsx").read_text(encoding="utf-8")
    assert 'FEEDBACK_SCRIPT = "/feedback/widget.js"' in feedback
    assert 'el.setAttribute("data-feedback-anchor", `widget:${id}`)' in feedback
    assert 'el.setAttribute("data-siteping-ignore", "true")' in feedback
    header = (overlay / "AdvisorContextHeader.tsx").read_text(encoding="utf-8")
    assert "<FeedbackButton dashboardId={dashboardId} />" in header


def test_widget_entry_disables_capture_and_previews_before_sending():
    entry = (DOCKER_DIR / "siteping" / "widget-entry.js").read_text(encoding="utf-8")
    for setting in (
        "enableScreenshot: false",
        "captureDiagnostics: false",
        "beforeSubmit,",
        "confirmSend(report, context)",
    ):
        assert setting in entry, setting
    assert "Authorization" not in entry and "gitea_feedback_token" not in entry


def test_widget_entry_always_reaches_a_terminal_state():
    """Gitea openbb-feedback#2: success with the issue number, or a clear error."""
    entry = (DOCKER_DIR / "siteping" / "widget-entry.js").read_text(encoding="utf-8")
    for wiring in (
        "void followIssue(response);",
        "showStatus(submitStatus(null, { error }));",
        "fetch(`${BASE}/issue/${encodeURIComponent(response.id)}`",
        "armWatchdog();",
        "disarmWatchdog();",
    ):
        assert wiring in entry, wiring
    server = (DOCKER_DIR / "siteping" / "server.mjs").read_text(encoding="utf-8")
    assert "await Promise.race([" in server
    assert "issueWaitMs = 3000" in server


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_feedback_core_node_suite():
    suite = str(DOCKER_DIR / "siteping" / "tests" / "feedback.test.mjs")
    result = subprocess.run(  # noqa: S603
        ["node", "--test", "--test-timeout=30000", suite],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-2000:]


def test_pinned_hashes_are_lf_sha256():
    for line in (PATCHES / "PINNED.sha256").read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        assert len(digest) == 64 and int(digest, 16) >= 0 and name.startswith("src/")
