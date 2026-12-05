"""Self-checks for seed_workspace.py (no Docker, no network).

python -m pytest deploy/docker/tests -q
"""

# ruff: noqa: S101, D102, D103
# pylint: disable=import-error,missing-function-docstring,redefined-outer-name,protected-access
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "seed_workspace", DOCKER_DIR / "seed_workspace.py"
)
seed_workspace = importlib.util.module_from_spec(_spec)
sys.modules["seed_workspace"] = seed_workspace
_spec.loader.exec_module(seed_workspace)

FAKE_TOKEN = "fake-pi-token"  # noqa: S105
FAKE_PORTFOLIO_TOKEN = "fake-portfolio-token"  # noqa: S105
FAKE_IMPORT_TOKEN = "fake-import-token"  # noqa: S105
FAKE_ADVISOR_TOKEN = "fake-advisor-token"  # noqa: S105
FAKE_REPORTER_TOKEN = "fake-reporter-token"  # noqa: S105


def _generated(**extra: str) -> dict[str, str]:
    return {
        "OPENBB_PUBLIC_HOST": "lanhost.example",
        "PI_WIDGET_BACKEND_TOKEN": FAKE_TOKEN,
        "PORTFOLIO_API_TOKEN": FAKE_PORTFOLIO_TOKEN,
        "IMPORT_WIZARD_TOKEN": FAKE_IMPORT_TOKEN,
        "ADVISOR_DEMO_TOKEN": FAKE_ADVISOR_TOKEN,
        "SITEPING_REPORTER_TOKEN": FAKE_REPORTER_TOKEN,
        **extra,
    }


# --- URL building from env -------------------------------------------------
def test_urls_use_public_host_from_generated_env():
    backends = seed_workspace.build_backends({}, _generated())
    assert [b["url"] for b in backends] == [
        "https://lanhost.example/openbb",
        "https://lanhost.example/portfolio-api",
        "https://lanhost.example/intel",
        "https://lanhost.example/advisor-demo",
        "https://lanhost.example/import",
    ]
    # the plain-HTTP URL each backend used before the gateway (#1486 F1)
    assert backends[1]["legacy_url"] == "http://lanhost.example:6902"
    # probes go to this host, never to the public name
    assert all(b["local_url"].startswith("http://127.0.0.1:") for b in backends)


def test_process_env_overrides_generated_env_and_ports():
    env = {"OPENBB_PUBLIC_HOST": "other.lan", "PORTFOLIO_API_PORT": "7000"}
    urls = [b["url"] for b in seed_workspace.build_backends(env, _generated())]
    assert "https://other.lan/portfolio-api" in urls
    backends = seed_workspace.build_backends(env, _generated())
    assert backends[1]["local_url"] == "http://127.0.0.1:7000"
    assert backends[1]["legacy_url"] == "http://other.lan:7000"
    assert not any("lanhost.example" in u for u in urls)


def test_missing_public_host_falls_back_to_placeholder():
    gen = _generated()
    del gen["OPENBB_PUBLIC_HOST"]
    urls = [b["url"] for b in seed_workspace.build_backends({}, gen)]
    assert urls[0] == "https://docker-host.example/openbb"


def test_frontend_origin_from_env():
    settings = seed_workspace.settings_from_env({}, _generated(WORKSPACE_PORT="1500"))
    assert seed_workspace.frontend_origin(settings) == "https://lanhost.example"


def test_pi_and_portfolio_backends_get_bearer_header_others_none():
    backends = {b["name"]: b for b in seed_workspace.build_backends({}, _generated())}
    assert backends["OpenBB Platform"]["endpointHeaders"] == []
    # PR #1491 F1/F2: the advisor demo is gated, and its connection also
    # carries the feedback reporter token the Workspace overlay sends.
    assert backends["Advisor Demo (synthetic)"]["endpointHeaders"] == [
        {
            "key": "Authorization",
            "value": f"Bearer {FAKE_ADVISOR_TOKEN}",
            "location": "headers",
        },
        {
            "key": "X-OpenBB-Feedback-Token",
            "value": FAKE_REPORTER_TOKEN,
            "location": "headers",
        },
    ]
    assert backends["Portfolio"]["endpointHeaders"] == [
        {
            "key": "Authorization",
            "value": f"Bearer {FAKE_PORTFOLIO_TOKEN}",
            "location": "headers",
        }
    ]
    assert backends["Portfolio Intelligence"]["endpointHeaders"] == [
        {"key": "Authorization", "value": f"Bearer {FAKE_TOKEN}", "location": "headers"}
    ]
    # #1488: the Document Import connection carries its own token.
    assert backends["Document Import"]["endpointHeaders"] == [
        {
            "key": "Authorization",
            "value": f"Bearer {FAKE_IMPORT_TOKEN}",
            "location": "headers",
        }
    ]


def test_missing_portfolio_token_is_an_error_without_value():
    gen = _generated()
    del gen["PORTFOLIO_API_TOKEN"]
    with pytest.raises(seed_workspace.SeedError, match="PORTFOLIO_API_TOKEN") as exc:
        seed_workspace.build_backends({}, gen)
    assert FAKE_TOKEN not in str(exc.value)


def test_read_token_files(tmp_path):
    assert not seed_workspace.read_token_files(tmp_path)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "portfolio_api_token").write_text("", encoding="utf-8")
    assert not seed_workspace.read_token_files(tmp_path)
    (tmp_path / "secrets" / "portfolio_api_token").write_text(
        FAKE_PORTFOLIO_TOKEN + "\n", encoding="utf-8"
    )
    assert seed_workspace.read_token_files(tmp_path) == {
        "PORTFOLIO_API_TOKEN": FAKE_PORTFOLIO_TOKEN
    }


def test_missing_pi_token_is_an_error_without_value():
    gen = _generated()
    del gen["PI_WIDGET_BACKEND_TOKEN"]
    with pytest.raises(seed_workspace.SeedError, match="PI_WIDGET_BACKEND_TOKEN"):
        seed_workspace.build_backends({}, gen)


def test_read_env_file(tmp_path):
    path = tmp_path / "generated.env"
    path.write_text("# c\nA=1\nB = two=2\n\n", encoding="utf-8")
    assert seed_workspace.read_env_file(path) == {"A": "1", "B": "two=2"}
    assert not seed_workspace.read_env_file(tmp_path / "missing.env")


# --- planning / idempotency -----------------------------------------------
def test_plan_creates_with_stable_uuid():
    desired = seed_workspace.build_backends({}, _generated())
    first = seed_workspace.plan_changes([], desired)
    second = seed_workspace.plan_changes([], desired)
    assert [a for a, _, _ in first] == ["create"] * 5
    assert [u for _, u, _ in first] == [u for _, u, _ in second]
    assert len({u for _, u, _ in first}) == 5


def test_plan_reuses_existing_url_and_detects_changes():
    desired = seed_workspace.build_backends({}, _generated())
    existing = [
        {
            "id": "u-1",
            "name": "OpenBB Platform",
            "url": "https://LANHOST.example/openbb/",
            "endpointHeaders": [],
        },
        {
            "id": "u-2",
            "name": "My portfolio",
            "url": "https://lanhost.example/portfolio-api",
            "endpointHeaders": [],
        },
        {
            "id": "u-3",
            "name": "Portfolio Intelligence",
            "url": "https://lanhost.example/intel",
            "endpointHeaders": [{"key": "Authorization", "value": "Bearer stale"}],
        },
        {
            "id": "u-9",
            "name": "Owner's own",
            "url": "http://elsewhere:5050",
            "endpointHeaders": [],
        },
    ]
    plan = seed_workspace.plan_changes(existing, desired)
    assert [(a, u) for a, u, _ in plan] == [
        ("unchanged", "u-1"),
        ("update", "u-2"),
        ("update", "u-3"),
        ("create", seed_workspace.source_uuid("https://lanhost.example/advisor-demo")),
        ("create", seed_workspace.source_uuid("https://lanhost.example/import")),
    ]


def test_plan_moves_legacy_http_connection_to_gateway_url_in_place():
    desired = seed_workspace.build_backends({}, _generated())
    existing = [
        {
            "id": "u-2",
            "name": "Portfolio",
            "url": "http://lanhost.example:6902",
            "endpointHeaders": desired[1]["endpointHeaders"],
        },
        {"id": "u-9", "name": "other", "url": "http://elsewhere:6902"},
    ]
    plan = seed_workspace.plan_changes(existing, desired)
    assert plan[1][:2] == ("update", "u-2")
    assert plan[1][2]["url"] == "https://lanhost.example/portfolio-api"
    # an unrelated connection on another host is never adopted
    assert [a for a, _, _ in plan].count("update") == 1


class FakeWorkspace:
    """In-memory stand-in for the Workspace backend and the widget backends."""

    def __init__(self):
        self.sources: dict[str, dict] = {}
        self.copilots: list[dict] = []
        self.posts = 0
        self.logins = []
        self.dashboards: dict[str, dict] = {}
        self.dashboard_posts: list[list[str]] = []
        self.advisor_apps = list(seed_workspace.EXPECTED_APPS)

    def __call__(self, method, url, headers=None, body=None):  # noqa: PLR0911
        if url.endswith("/widgets.json"):
            return {"w1": {}, "w2": {}}
        if url.endswith("/apps.json"):
            if ":6130/" in url:  # the advisor-demo backend (local URL)
                return [
                    {"name": n, "tabs": {f"{n[:2].lower()}-t": {}}}
                    for n in self.advisor_apps
                ]
            return [{"name": "App"}]
        if url.endswith("/agents.json"):
            # PR #1491 F1: agents.json is gated; the probe sends the token.
            assert (headers or {}).get(
                "Authorization"
            ) == f"Bearer {FAKE_ADVISOR_TOKEN}"
            return {"demo_agent": {"name": "Demo"}}
        if url.endswith("/pro/login"):
            self.logins.append((headers or {}).get("Origin"))
            assert body["source"] == "excel"  # keeps the browser session alive
            return {"access_token": "session"}
        assert headers["Authorization"] == "Bearer session"
        if url.endswith("/pro/dash/sync"):
            if method == "GET":
                owned = {
                    k: {"creator": True, "content": json.loads(json.dumps(v))}
                    for k, v in self.dashboards.items()
                }
                return {"owned": owned, "shared": {}, "entity_shared": {}}
            assert method == "POST" and set(body) == {"items"}
            self.dashboard_posts.append(sorted(body["items"]))
            self.dashboards.update(body["items"])
            return {"success": True}
        if "/pro/custom-copilot/" in url:
            assert method == "DELETE"
            self.posts += 1
            gone = url.rsplit("/", 1)[1]
            self.copilots = [c for c in self.copilots if c["uuid"] != gone]
            return {"success": True}
        if url.endswith("/pro/custom-copilot"):
            if method == "GET":
                return list(self.copilots)
            assert method == "PUT" and body["copilots"] == []
            assert body["headers"] == {"Authorization": f"Bearer {FAKE_ADVISOR_TOKEN}"}
            self.posts += 1
            # like insert_or_update_custom_copilot: an update by uuid keeps the
            # stored URL (only headers/copilots change); otherwise insert.
            for c in self.copilots:
                if c["uuid"] == body["uuid"]:
                    c.update(headers=body["headers"], copilots=body["copilots"])
                    return {"success": True}
            self.copilots.append(body)
            return {"success": True}
        if method == "GET":
            return [{"id": k, **v} for k, v in self.sources.items()]
        self.posts += 1
        self.sources[url.rsplit("/", 1)[1]] = body
        return {"success": True}


@pytest.fixture
def env_dir(tmp_path):
    (tmp_path / "workspace").mkdir()
    generated = _generated()
    # The Portfolio API token lives in its own file, as init_secrets.py writes it.
    portfolio_token = generated.pop("PORTFOLIO_API_TOKEN")
    import_token = generated.pop("IMPORT_WIZARD_TOKEN")
    advisor_token = generated.pop("ADVISOR_DEMO_TOKEN")
    reporter_token = generated.pop("SITEPING_REPORTER_TOKEN")
    (tmp_path / "generated.env").write_text(
        "".join(f"{k}={v}\n" for k, v in generated.items()), encoding="utf-8"
    )
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "portfolio_api_token").write_text(
        portfolio_token, encoding="utf-8"
    )
    (tmp_path / "secrets" / "import_wizard_token").write_text(
        import_token, encoding="utf-8"
    )
    (tmp_path / "secrets" / "advisor_demo_token").write_text(
        advisor_token, encoding="utf-8"
    )
    (tmp_path / "secrets" / "siteping_reporter_token").write_text(
        reporter_token, encoding="utf-8"
    )
    (tmp_path / "workspace" / "admin-credentials.json").write_text(
        json.dumps({"Email": "a@example.com", "Password": "x"}), encoding="utf-8"
    )
    return tmp_path


def test_seed_twice_is_idempotent(env_dir, monkeypatch, capsys):
    fake = FakeWorkspace()
    monkeypatch.setattr(seed_workspace, "_request", fake)
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert fake.posts == 6 and len(fake.sources) == 5
    assert [c["url"] for c in fake.copilots] == ["https://lanhost.example/advisor-demo"]
    assert fake.logins == ["https://lanhost.example"]
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert fake.posts == 6, "second run must not write"
    out = capsys.readouterr().out
    assert out.count("unchanged") == 6
    assert FAKE_TOKEN not in out and "session" not in out
    assert FAKE_PORTFOLIO_TOKEN not in out and FAKE_IMPORT_TOKEN not in out
    assert FAKE_ADVISOR_TOKEN not in out and FAKE_REPORTER_TOKEN not in out
    portfolio = next(s for s in fake.sources.values() if s["name"] == "Portfolio")
    assert portfolio["endpointHeaders"][0]["value"] == f"Bearer {FAKE_PORTFOLIO_TOKEN}"


def test_unreachable_backend_is_skipped_and_reported(env_dir, monkeypatch):
    fake = FakeWorkspace()

    def flaky(method, url, headers=None, body=None):
        if ":6902/" in url:
            raise seed_workspace.SeedError("GET widgets.json failed: refused")
        return fake(method, url, headers, body)

    monkeypatch.setattr(seed_workspace, "_request", flaky)
    assert seed_workspace.seed({}, env_dir, wait=0) == 1
    assert {s["url"] for s in fake.sources.values()} == {
        "https://lanhost.example/openbb",
        "https://lanhost.example/intel",
        "https://lanhost.example/advisor-demo",
        "https://lanhost.example/import",
    }


def test_main_returns_1_on_bad_credentials(env_dir, monkeypatch):
    (env_dir / "workspace" / "admin-credentials.json").write_text(
        "{}", encoding="utf-8"
    )
    monkeypatch.setattr(seed_workspace, "_request", FakeWorkspace())
    monkeypatch.setenv("OPENBB_ENV_DIR", str(env_dir))
    assert seed_workspace.main(["--wait", "0"]) == 1


def test_remote_seeds_after_health_in_install_up_and_rollback():
    text = (DOCKER_DIR / "remote.sh").read_text(encoding="utf-8")
    for cmd in ("cmd_install", "cmd_rollback", "cmd_up"):
        body = text.split(f"{cmd}() {{", 1)[1].split("\n}\n", 1)[0]
        assert body.index("cmd_health 600") < body.index("seed_workspace"), cmd
    assert "seed) seed_workspace ;;" in text


def test_agent_plan_reuses_existing_holder_and_creates_stable_uuid():
    desired = seed_workspace.build_agents({}, _generated())
    assert [a["url"] for a in desired] == ["https://lanhost.example/advisor-demo"]
    plan = seed_workspace.plan_agents([], desired)
    assert plan[0][0] == "create"
    assert plan == seed_workspace.plan_agents([], desired), "uuid must be stable"
    assert plan[0][2]["headers"] == {"Authorization": f"Bearer {FAKE_ADVISOR_TOKEN}"}
    existing = [
        {
            "uuid": "c-1",
            "url": "https://LANHOST.example/advisor-demo/",
            "headers": {"Authorization": f"Bearer {FAKE_ADVISOR_TOKEN}"},
        }
    ]
    assert seed_workspace.plan_agents(existing, desired)[0][:2] == ("unchanged", "c-1")


def test_agent_holder_without_the_token_is_updated_in_place():
    """PR #1491 F1: a holder saved before the gate gets the bearer header."""
    desired = seed_workspace.build_agents({}, _generated())
    existing = [
        {"uuid": "c-1", "url": "https://lanhost.example/advisor-demo", "headers": {}}
    ]
    ((action, uid, payload),) = seed_workspace.plan_agents(existing, desired)
    assert (action, uid, payload["uuid"]) == ("update", "c-1", "c-1")
    assert payload["headers"] == {"Authorization": f"Bearer {FAKE_ADVISOR_TOKEN}"}


def test_seed_adds_the_token_to_an_existing_agent_holder(env_dir, monkeypatch):
    fake = FakeWorkspace()
    url = "https://lanhost.example/advisor-demo"
    fake.copilots = [{"uuid": "c-1", "url": url, "headers": {}}]
    monkeypatch.setattr(seed_workspace, "_request", fake)
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert fake.copilots == [
        {
            "uuid": "c-1",
            "url": url,
            "headers": {"Authorization": f"Bearer {FAKE_ADVISOR_TOKEN}"},
            "copilots": [],
        }
    ]
    posts = fake.posts
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert fake.posts == posts, "second run must not write"


def test_missing_advisor_or_reporter_token_is_an_error_without_value():
    for var in ("ADVISOR_DEMO_TOKEN", "SITEPING_REPORTER_TOKEN"):
        gen = _generated()
        del gen[var]
        with pytest.raises(seed_workspace.SeedError, match=var) as exc:
            seed_workspace.build_backends({}, gen)
        assert FAKE_ADVISOR_TOKEN not in str(exc.value)
        assert FAKE_REPORTER_TOKEN not in str(exc.value)


def test_seed_moves_legacy_agent_holder_to_gateway_url(env_dir, monkeypatch):
    fake = FakeWorkspace()
    fake.copilots = [
        {"uuid": "c-1", "url": "http://lanhost.example:6130", "headers": {}}
    ]
    monkeypatch.setattr(seed_workspace, "_request", fake)
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    new_url = "https://lanhost.example/advisor-demo"
    assert [(c["uuid"], c["url"]) for c in fake.copilots] == [
        (seed_workspace.source_uuid(new_url + "#agent"), new_url)
    ]
    posts = fake.posts
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert fake.posts == posts, "second run must not write"


def test_unreachable_agent_is_skipped_and_counted(env_dir, monkeypatch):
    fake = FakeWorkspace()

    def no_agent(method, url, headers=None, body=None):
        if url.endswith("/agents.json"):
            raise seed_workspace.SeedError("GET agents.json failed: refused")
        return fake(method, url, headers, body)

    monkeypatch.setattr(seed_workspace, "_request", no_agent)
    assert seed_workspace.seed({}, env_dir, wait=0) == 1
    assert not fake.copilots


# --- #1486 F1: saved dashboards kept pointing at the closed http ports --------
def test_rewrite_legacy_urls_only_exact_prefixes():
    mapping = {
        "http://lanhost.example:6902": "https://lanhost.example/portfolio-api",
        "http://lanhost.example:6130": "https://lanhost.example/advisor-demo",
    }
    content = {
        "widgets": [
            {"url": "http://lanhost.example:6902/portfolio/positions?x=1"},
            {"url": "http://lanhost.example:6902"},
            {"url": "http://LANHOST.example:6130/w/adv"},
            {"url": "http://lanhost.example:69020/other"},
            {"url": "http://elsewhere:6902/x"},
        ]
    }
    new, n = seed_workspace.rewrite_legacy_urls(content, mapping)
    assert n == 3
    assert [w["url"] for w in new["widgets"]] == [
        "https://lanhost.example/portfolio-api/portfolio/positions?x=1",
        "https://lanhost.example/portfolio-api",
        "https://lanhost.example/advisor-demo/w/adv",
        "http://lanhost.example:69020/other",
        "http://elsewhere:6902/x",
    ]
    assert seed_workspace.rewrite_legacy_urls(new, mapping)[1] == 0


def test_seed_migrates_owned_dashboards_once(env_dir, monkeypatch, capsys):
    fake = FakeWorkspace()
    fake.dashboards = {
        "d-1": {"data": {"src": "http://lanhost.example:6902/portfolio/tax_summary"}},
        "d-2": {"data": {"src": "https://lanhost.example/openbb/x"}},
    }
    monkeypatch.setattr(seed_workspace, "_request", fake)
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert fake.dashboards["d-1"]["data"]["src"] == (
        "https://lanhost.example/portfolio-api/portfolio/tax_summary"
    )
    assert fake.dashboard_posts == [["d-1"]]
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert fake.dashboard_posts == [["d-1"]], "second run must not write"
    assert "migrated 1 dashboard" in capsys.readouterr().out


def test_seed_checks_the_three_advisor_apps(env_dir, monkeypatch, capsys):
    fake = FakeWorkspace()
    monkeypatch.setattr(seed_workspace, "_request", fake)
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert "advisor apps 3/3" in capsys.readouterr().out
    fake.advisor_apps = ["Personal Financial Advisor"]
    assert seed_workspace.seed({}, env_dir, wait=0) == 1
    out = capsys.readouterr().out
    assert "missing: Trading Intelligence, Portfolio Manager" in out


def _tabs(*ids):
    return [{"storage": {"tabs": [{"id": i} for i in ids]}}]


def test_seed_reports_outdated_app_dashboards_and_never_deletes(
    env_dir, monkeypatch, capsys
):
    fake = FakeWorkspace()
    src = "custom-0f7519f8-474d-5827-b254-95f48c33cd94"
    fake.dashboards = {
        # Made from an older Personal Financial Advisor layout (other tab ids).
        "d-old": {
            "data": {
                "templateId": f"{src}-personal-financial-advisor",
                "widgets": _tabs("overview", "pfa-adv-techtrade"),
            }
        },
        # Current layout of another app: not outdated.
        "d-new": {
            "data": {
                "templateId": f"{src}-portfolio-manager",
                "widgets": _tabs("po-t"),
            }
        },
        # A dashboard the user built: never touched.
        "d-user": {"data": {"name": "Mine", "widgets": _tabs("x")}},
    }
    before = json.loads(json.dumps(fake.dashboards))
    monkeypatch.setattr(seed_workspace, "_request", fake)
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    out = capsys.readouterr().out
    assert "1 dashboard(s) hold an older advisor-app layout" in out
    assert fake.dashboards == before and fake.dashboard_posts == []


def test_workspace_slug_matches_the_frontend():
    assert seed_workspace.workspace_slug("Personal Financial Advisor") == (
        "personal-financial-advisor"
    )
    assert seed_workspace.workspace_slug(" Trading & Intel ") == "trading--intel"


# --- PR #1491 F1: dashboards keep a copy of each widget's request headers ----
def _dash_widget(url: str, headers: dict) -> dict:
    return {"id": "w", "endpoint": {"url": url, "method": "GET", "headers": headers}}


def test_refresh_widget_headers_sets_only_gated_backend_widgets():
    backends = seed_workspace.build_backends({}, _generated())
    managed = seed_workspace._managed_headers(
        backends
    )  # pylint: disable=protected-access
    content = {
        "data": {
            "widgets": [
                _dash_widget("https://lanhost.example/advisor-demo/w/a", {}),
                _dash_widget("https://lanhost.example/openbb/api/x", {}),
                _dash_widget("https://lanhost.example/advisor-demoX/w/a", {}),
                _dash_widget("https://elsewhere.example/advisor-demo/w", {}),
                _dash_widget(
                    "https://lanhost.example/portfolio-api/p",
                    {"Authorization": f"Bearer {FAKE_PORTFOLIO_TOKEN}", "X-Keep": "1"},
                ),
            ]
        }
    }
    new, changed = seed_workspace.refresh_widget_headers(content, managed)
    assert changed == 1
    widgets = new["data"]["widgets"]
    assert widgets[0]["endpoint"]["headers"] == {
        "Authorization": f"Bearer {FAKE_ADVISOR_TOKEN}",
        "X-OpenBB-Feedback-Token": FAKE_REPORTER_TOKEN,
    }
    assert [w["endpoint"]["headers"] for w in widgets[1:4]] == [{}, {}, {}]
    assert widgets[4]["endpoint"]["headers"]["X-Keep"] == "1"
    assert content["data"]["widgets"][0]["endpoint"]["headers"] == {}, "no mutation"
    again, changed = seed_workspace.refresh_widget_headers(new, managed)
    assert changed == 0 and again is new


def test_seed_refreshes_stale_widget_headers_once_and_prints_no_value(
    env_dir, monkeypatch, capsys
):
    fake = FakeWorkspace()
    fake.dashboards = {
        "d-1": {
            "data": {
                "widgets": [
                    _dash_widget("https://lanhost.example/advisor-demo/w/adv_x", {})
                ]
            }
        }
    }
    monkeypatch.setattr(seed_workspace, "_request", fake)
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    headers = fake.dashboards["d-1"]["data"]["widgets"][0]["endpoint"]["headers"]
    assert headers["Authorization"] == f"Bearer {FAKE_ADVISOR_TOKEN}"
    out = capsys.readouterr().out
    assert "refreshed headers of 1 widget(s) in 1 dashboard(s)" in out
    assert FAKE_ADVISOR_TOKEN not in out and FAKE_REPORTER_TOKEN not in out
    posts = len(fake.dashboard_posts)
    assert seed_workspace.seed({}, env_dir, wait=0) == 0
    assert len(fake.dashboard_posts) == posts, "second run must not write"
