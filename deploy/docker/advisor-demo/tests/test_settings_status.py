# ruff: noqa: D102, D103, S105  (test functions; sentinel secret strings)
"""Settings & Health status views (#1515 AC-24): stubs only, no live calls."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from advisor_demo import settings_status as ss  # noqa: E402
from advisor_demo.app import app  # noqa: E402
from advisor_demo.widgets import REGISTRY  # noqa: E402

TOKEN = "test-advisor-token"  # noqa: S105  # nosec B105 - test value
# Sentinel secret values: none of them may appear in any response.
LITELLM_KEY = "sk-sentinel-litellm-key-777"  # pragma: allowlist secret
GITEA_TOKEN = "gitea-sentinel-token-888"  # nosec B105  # pragma: allowlist secret
SECRET_HOST = "relay-secret-host.example"
GITEA_HOST = "gitea-secret-host.example"
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


class StubHttp:
    """Records requests; answers by URL substring (status, body) or raises."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str], timeout: float):
        self.calls.append((url, dict(headers)))
        for key, answer in self.routes.items():
            if key in url:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise OSError("connection refused")


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    for var in ("ADVISOR_DEMO_TOKEN_FILE", "LITELLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ADVISOR_DEMO_TOKEN", TOKEN)
    key = tmp_path / "litellm_api_key"
    key.write_text(LITELLM_KEY, encoding="utf-8")
    monkeypatch.setenv("LITELLM_API_KEY_FILE", str(key))
    monkeypatch.setenv("LITELLM_BASE_URL", f"http://user:pw@{SECRET_HOST}:14000")
    monkeypatch.setenv("ADVISOR_AGENT_MODEL", "claude-sonnet-5.5")
    monkeypatch.setenv("ADVISOR_AGENT_MODE", "live")
    gitea = tmp_path / "gitea_feedback_token"
    gitea.write_text(GITEA_TOKEN, encoding="utf-8")
    monkeypatch.setenv("GITEA_TOKEN_FILE", str(gitea))
    monkeypatch.setenv("GITEA_API_URL", f"http://{GITEA_HOST}:3000/api/v1")
    monkeypatch.setenv("GITEA_REPOSITORY", "owner/openbb-feedback")
    monkeypatch.setenv("ADVISOR_BACKUP_STATUS_DIR", str(tmp_path / "backup-status"))
    monkeypatch.setattr(ss, "HTTP_GET", StubHttp({}))


@pytest.fixture()
def client():
    return TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})


def _no_secrets(payload: object) -> None:
    text = json.dumps(payload)
    for secret in (LITELLM_KEY, GITEA_TOKEN, TOKEN, SECRET_HOST, GITEA_HOST, "user:pw"):
        assert secret not in text, secret
    assert "http://" not in text and "https://" not in text


# --- masking ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("Card 4111-1111-1111-1234 wrong", "Card ****-****-****-1234 wrong"),
        ("acct 1234 5678", "acct **** 5678"),
        ("value 1.234.567", "value *.**4.567"),
        ("acct 123456789", "acct *****6789"),
        ("Page 2 broken", "Page 2 broken"),
        ("Page 2 broken in 2026", "Page * broken in 2026"),
        ("", ""),
    ],
)
def test_mask_digits_counts_every_numeral(raw, masked):
    assert ss.mask_digits(raw) == masked


# --- access ------------------------------------------------------------------
def test_access_reports_presence_only(monkeypatch):
    stub = StubHttp(
        {
            "portfolio-api": (403, b'{"detail": "x"}'),
            "portfolio-intel-ux": (401, b""),
            "import-wizard": (503, b'{"detail": "not configured"}'),
            "siteping": (200, b'{"service": "openbb-siteping", "gitea": true}'),
        }
    )
    monkeypatch.setattr(ss, "HTTP_GET", stub)
    rows = {r["connection"]: r for r in ss.access_rows()}
    _no_secrets(rows)
    assert rows["Advisor Demo (this service)"]["token"] == "yes"
    assert rows["LiteLLM proxy key"]["token"] == "yes"
    assert rows["Gitea feedback token"]["token"] == "yes"
    assert rows["Portfolio"]["anonymous"] == "rejected"
    assert rows["Portfolio"]["token"] == "unknown"
    assert rows["Portfolio Intelligence"]["anonymous"] == "rejected"
    assert rows["Document Import"]["token"] == "no"
    assert rows["Document Import"]["anonymous"] == "fails closed"
    assert rows["SitePing → Gitea"]["token"] == "yes"
    # Probes never carry credentials.
    assert all("Authorization" not in h for _, h in stub.calls)


def test_access_missing_tokens_and_down_services(monkeypatch, tmp_path):
    monkeypatch.delenv("ADVISOR_DEMO_TOKEN", raising=False)
    monkeypatch.setenv("LITELLM_API_KEY_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("GITEA_TOKEN_FILE", str(tmp_path / "absent"))
    rows = {r["connection"]: r for r in ss.access_rows()}
    assert rows["Advisor Demo (this service)"]["token"] == "no"
    assert rows["LiteLLM proxy key"]["token"] == "no"
    assert rows["Gitea feedback token"]["token"] == "no"
    for name in ("Portfolio", "Portfolio Intelligence", "Document Import"):
        assert rows[name]["state"] == "unavailable", name
        assert rows[name]["token"] == "unknown", name
        assert rows[name]["reason"], name
    assert rows["SitePing → Gitea"]["state"] == "unavailable"


# --- models ------------------------------------------------------------------
def test_models_reports_alias_and_reachable_proxy(monkeypatch):
    stub = StubHttp({"/health/liveliness": (200, b"I'm alive!")})
    monkeypatch.setattr(ss, "HTTP_GET", stub)
    (row,) = ss.model_rows()
    _no_secrets(row)
    assert row["route"] == "claude-sonnet-5.5"
    assert row["mode"] == "live"
    assert row["proxy"] == "reachable"
    assert row["state"] == "ok"
    (url, headers), *_ = stub.calls
    assert "Authorization" not in headers  # the key never leaves for a probe
    assert url.endswith("/health/liveliness")


def test_models_proxy_down_or_unset(monkeypatch):
    (row,) = ss.model_rows()
    assert row["proxy"] == "unreachable" and row["state"] == "unavailable"
    assert row["reason"]
    _no_secrets(row)
    monkeypatch.setenv("LITELLM_BASE_URL", "")
    (row,) = ss.model_rows()
    assert row["proxy"] == "not configured" and row["state"] == "unavailable"


def test_models_rejects_odd_alias(monkeypatch):
    monkeypatch.setenv("ADVISOR_AGENT_MODEL", "http://evil.example/x?key=1")
    (row,) = ss.model_rows()
    assert row["route"] == "invalid alias"
    _no_secrets(row)


# --- backup ------------------------------------------------------------------
def _status_log(tmp_path, lines):
    folder = tmp_path / "backup-status"
    folder.mkdir(exist_ok=True)
    (folder / ss.BACKUP_STATUS_FILE).write_text("\n".join(lines) + "\n", "utf-8")


def test_synthetic_backup_log_parses_to_last_success(tmp_path):
    _status_log(
        tmp_path,
        [
            "2026-12-03T03:17:40Z ok nightly",
            "2026-12-04T03:17:41Z ok nightly",
            "2026-12-04T15:02:00Z ok pre-deploy",
            "garbage line",
            "2026-12-05T03:17:42Z failed nightly",
            "2026-11-02T10:00:00Z ok restore-drill",
        ],
    )
    rows = {r["target"]: r for r in ss.backup_rows(now=NOW)}
    snap = rows["Stack snapshot"]
    assert snap["last"] == "2026-12-04 15:02 UTC"
    assert snap["location"] == "data1 backups / pre-deploy"
    assert snap["state"] == "failed"  # the newest run failed after that success
    drill = rows["Restore drill"]
    assert drill["last"] == "2026-11-02 10:00 UTC"
    assert drill["state"] == "ok"


def test_backup_stale_and_unknown(tmp_path):
    rows = {r["target"]: r for r in ss.backup_rows(now=NOW)}
    assert rows["Stack snapshot"]["state"] == "unknown"
    assert rows["Stack snapshot"]["last"] == "unknown"
    assert rows["Restore drill"]["state"] == "unknown"
    _status_log(tmp_path, ["2026-12-01T03:17:40Z ok nightly"])
    rows = {r["target"]: r for r in ss.backup_rows(now=NOW)}
    assert rows["Stack snapshot"]["state"] == "stale"
    assert rows["Restore drill"]["last"] == "unknown"


# --- feedback ----------------------------------------------------------------
GITEA_ISSUES = [
    {
        "number": 41,
        "title": "Card 4111-1111-1111-1234 shows on Accounts",
        "body": "free text that must not leave",
        "user": {"login": "reporter", "email": "someone@example.com"},
        "labels": [{"name": "feedback"}, {"name": "triage"}],
        "state": "open",
        "created_at": "2026-12-04T10:11:12Z",
    },
    {
        "number": 40,
        "title": "Need keyboard accept",
        "body": "x",
        "user": {"email": "other@example.com"},
        "labels": [],
        "state": "closed",
        "created_at": "2026-12-01T09:00:00+01:00",
    },
]


def test_feedback_returns_only_title_labels_state_created(monkeypatch):
    stub = StubHttp(
        {
            "/repos/owner/openbb-feedback/issues": (
                200,
                json.dumps(GITEA_ISSUES).encode(),
            )
        }
    )
    monkeypatch.setattr(ss, "HTTP_GET", stub)
    rows = ss.feedback_rows()
    _no_secrets(rows)
    assert rows == [
        {
            "title": "Card ****-****-****-1234 shows on Accounts",
            "labels": "feedback, triage",
            "state": "open",
            "created": "2026-12-04",
        },
        {
            "title": "Need keyboard accept",
            "labels": "",
            "state": "closed",
            "created": "2026-12-01",
        },
    ]
    text = json.dumps(rows)
    assert "example.com" not in text and "free text" not in text
    ((url, headers),) = stub.calls
    assert headers["Authorization"] == f"token {GITEA_TOKEN}"


@pytest.mark.parametrize(
    "answer",
    [(500, b"boom"), (200, b"not json"), (200, b'{"a": 1}'), OSError("down")],
)
def test_feedback_unavailable_when_gitea_fails(monkeypatch, answer):
    monkeypatch.setattr(ss, "HTTP_GET", StubHttp({"/issues": answer}))
    (row,) = ss.feedback_rows()
    assert row["state"] == "unavailable" and row["reason"]
    _no_secrets(row)


def test_feedback_unavailable_when_not_configured(monkeypatch, tmp_path):
    monkeypatch.setenv("GITEA_TOKEN_FILE", str(tmp_path / "absent"))
    (row,) = ss.feedback_rows()
    assert row["state"] == "unavailable"
    monkeypatch.setenv("GITEA_TOKEN_FILE", "")
    monkeypatch.setenv("GITEA_REPOSITORY", "../../admin")
    (row,) = ss.feedback_rows()
    assert row["state"] == "unavailable"


# --- routes ------------------------------------------------------------------
SECTIONS = ("access", "models", "backup", "feedback")


@pytest.mark.parametrize("section", SECTIONS)
def test_routes_are_token_gated(section, monkeypatch):
    path = f"/ops/settings/{section}"
    anon = TestClient(app)
    assert anon.get(path).status_code == 401
    assert anon.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 403
    authed = anon.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
    assert authed.status_code == 200
    _no_secrets(authed.json())
    monkeypatch.delenv("ADVISOR_DEMO_TOKEN")
    blocked = anon.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
    assert blocked.status_code == 503  # blocked: no server token configured


def test_unknown_section_is_404(client):
    assert client.get("/ops/settings/secrets").status_code == 404


def test_source_crash_is_unavailable_not_500(client, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError(f"leaky {GITEA_TOKEN}")

    monkeypatch.setattr(ss, "_read_backup_log", boom)
    response = client.get("/ops/settings/backup")
    assert response.status_code == 200
    (row,) = response.json()
    assert row["state"] == "unavailable"
    _no_secrets(row)


WIDGETS = {
    "adv_set_access": "access",
    "adv_set_models": "models",
    "adv_set_backup": "backup",
    "ops_feedback": "feedback",
}


def test_widgets_are_real_and_point_at_the_routes(client):
    manifest = client.get("/widgets.json").json()
    for wid, section in WIDGETS.items():
        entry = manifest[wid]
        assert "MOCK" not in entry["name"], wid
        assert "placeholder" not in entry["name"].lower(), wid
        assert entry["endpoint"] == f"ops/settings/{section}", wid
        assert entry["type"] == "table", wid
        # Data served through the widget id too (the agent's get_widget_data).
        assert isinstance(REGISTRY[wid].render({}), list)


def test_backup_sh_writes_the_line_format_the_parser_reads():
    script = (Path(__file__).resolve().parents[2] / "backup.sh").read_text("utf-8")
    assert "$(date -u +%Y-%m-%dT%H:%M:%SZ) $1 $kind" in script
    assert "record_status ok" in script and "record_status failed" in script
    for kind in ("nightly", "pre-deploy", "manual", "restore-drill"):
        assert ss._LINE.match(f"2026-12-05T03:17:42Z ok {kind}"), kind
