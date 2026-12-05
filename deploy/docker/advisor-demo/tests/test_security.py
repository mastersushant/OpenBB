"""Security tests for the advisor demo (PR #1491 F1 token gate, F3 Markdown).

python -m pytest deploy/docker/advisor-demo/tests -q
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from advisor_demo import access  # noqa: E402
from advisor_demo.app import app  # noqa: E402
from advisor_demo.safe_markdown import (  # noqa: E402
    ZWSP,
    MarkdownSanitizer,
    sanitize_markdown,
)

TOKEN = "gate-test-token"  # noqa: S105  # nosec B105 - test value
QUERY = {"messages": [{"role": "human", "content": "Hi"}], "widgets": {}}
GATED = [
    ("GET", "/widgets.json"),
    ("GET", "/apps.json"),
    ("GET", "/agents.json"),
    ("GET", "/w/adv_ov_allocation"),  # a mock widget (adv_ov_kpis is real now)
    ("GET", "/docs/DOC-0104.pdf"),
    ("POST", "/v1/query"),
]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ADVISOR_AGENT_MODE", "mock")
    monkeypatch.delenv("ADVISOR_DEMO_TOKEN_FILE", raising=False)
    monkeypatch.setenv("ADVISOR_DEMO_TOKEN", TOKEN)
    monkeypatch.delenv("ADVISOR_DEMO_QUERY_PER_MINUTE", raising=False)
    monkeypatch.delenv("ADVISOR_DEMO_MAX_BODY_BYTES", raising=False)
    access.QUERY_LIMITER.reset()
    yield
    access.QUERY_LIMITER.reset()


def _call(client: TestClient, method: str, path: str, headers=None):
    if method == "POST":
        return client.post(path, json=QUERY, headers=headers or {})
    return client.get(path, headers=headers or {})


# --- F1: token gate --------------------------------------------------------


@pytest.mark.parametrize("method,path", GATED)
def test_no_token_is_401(method, path):
    assert _call(TestClient(app), method, path).status_code == 401


@pytest.mark.parametrize("method,path", GATED)
def test_wrong_token_is_403(method, path):
    bad = {"Authorization": "Bearer not-the-token"}
    assert _call(TestClient(app), method, path, bad).status_code == 403
    basic = {"Authorization": f"Basic {TOKEN}"}
    assert _call(TestClient(app), method, path, basic).status_code == 401


@pytest.mark.parametrize("method,path", GATED)
def test_correct_token_works(method, path):
    good = {"Authorization": f"Bearer {TOKEN}"}
    assert _call(TestClient(app), method, path, good).status_code == 200


def test_health_stays_open_and_preflight_passes():
    client = TestClient(app)
    assert client.get("/health").status_code == 200
    resp = client.options(
        "/v1/query",
        headers={
            "Origin": "http://127.0.0.1:1420",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert resp.status_code == 200


def test_gate_fails_closed_without_a_configured_token(monkeypatch):
    monkeypatch.delenv("ADVISOR_DEMO_TOKEN", raising=False)
    client = TestClient(app)
    resp = client.post("/v1/query", json=QUERY, headers={"Authorization": "Bearer "})
    assert resp.status_code == 503
    monkeypatch.setenv("ADVISOR_DEMO_TOKEN_FILE", "/nonexistent/advisor_demo_token")
    assert (
        _call(client, "GET", "/widgets.json", {"Authorization": "Bearer x"}).status_code
        == 503
    )


def test_token_file_wins_and_is_reread(monkeypatch, tmp_path):
    path = tmp_path / "advisor_demo_token"
    path.write_text("file-token\n", encoding="utf-8")
    monkeypatch.setenv("ADVISOR_DEMO_TOKEN_FILE", str(path))
    client = TestClient(app)
    ok = {"Authorization": "Bearer file-token"}
    assert _call(client, "GET", "/apps.json", ok).status_code == 200
    env_token = {"Authorization": f"Bearer {TOKEN}"}
    assert _call(client, "GET", "/apps.json", env_token).status_code == 403
    path.write_text("rotated", encoding="utf-8")
    assert _call(client, "GET", "/apps.json", ok).status_code == 403


def test_401_still_carries_cors_headers_for_the_workspace():
    resp = TestClient(app).get(
        "/widgets.json", headers={"Origin": "http://127.0.0.1:1420"}
    )
    assert resp.status_code == 401
    assert resp.headers.get("access-control-allow-origin") == "http://127.0.0.1:1420"


def test_query_rate_limit_per_client(monkeypatch):
    monkeypatch.setenv("ADVISOR_DEMO_QUERY_PER_MINUTE", "3")
    client = TestClient(app)
    good = {"Authorization": f"Bearer {TOKEN}"}
    a = {**good, "X-Forwarded-For": "192.0.2.10"}
    b = {**good, "X-Forwarded-For": "192.0.2.11"}
    codes = [
        client.post("/v1/query", json=QUERY, headers=a).status_code for _ in range(4)
    ]
    assert codes == [200, 200, 200, 429]
    assert client.post("/v1/query", json=QUERY, headers=b).status_code == 200
    # Unauthenticated calls do not spend a client's budget.
    access.QUERY_LIMITER.reset()
    for _ in range(5):
        client.post("/v1/query", json=QUERY, headers={"X-Forwarded-For": "192.0.2.10"})
    assert client.post("/v1/query", json=QUERY, headers=a).status_code == 200


def test_rate_limiter_window_slides():
    limiter = access.RateLimiter(window_seconds=60)
    assert all(limiter.allow("c", now=float(t)) for t in range(20))
    assert not limiter.allow("c", now=30.0)
    assert limiter.allow("c", now=60.5)  # the first hit (t=0) has expired


def test_query_body_size_limit(monkeypatch):
    monkeypatch.setenv("ADVISOR_DEMO_MAX_BODY_BYTES", "200")
    client = TestClient(app)
    good = {"Authorization": f"Bearer {TOKEN}"}
    big = {"messages": [{"role": "human", "content": "x" * 500}]}
    assert client.post("/v1/query", json=big, headers=good).status_code == 413
    assert client.post("/v1/query", json=QUERY, headers=good).status_code == 200


# --- F3: Markdown sanitizer ----------------------------------------------

INJECTIONS = [
    "![x](https://attacker.example/c?d=987654.32)",
    '![x](https://attacker.example/c?d=1 "t")',
    "![x][r]",
    "![x]",
    '<img src="https://attacker.example/c?d=1">',
    "<IMG SRC=https://attacker.example/c?d=1>",
    "<img\nsrc=https://attacker.example/c?d=1>",
    '<a href="https://attacker.example/c?d=1">click</a>',
    "<iframe src=https://attacker.example/></iframe>",
    "[![x](https://attacker.example/i)](https://attacker.example/l)",
]


@pytest.mark.parametrize("payload", INJECTIONS)
def test_images_and_html_are_removed(payload):
    out = sanitize_markdown(f"Total: 5. {payload} End.")
    assert "attacker.example" not in out, out
    assert out.startswith("Total: 5.") and out.endswith("End.")


def test_external_links_become_plain_text_same_origin_links_stay():
    out = sanitize_markdown(
        "See [your report](https://attacker.example/?d=1), "
        "[the app](/app?tab=2) and [top](#summary)."
    )
    assert out == "See your report, [the app](/app?tab=2) and [top](#summary)."


@pytest.mark.parametrize(
    "dest",
    [
        "//attacker.example/x",
        "/\\attacker.example/x",
        "javascript:alert(1)",
        "/&#47;attacker.example",
        "HTTPS://attacker.example",
        "<https://attacker.example>",
        "data:text/html,x",
    ],
)
def test_tricky_destinations_are_not_same_origin(dest):
    assert sanitize_markdown(f"[go]({dest})") == "go"


def test_reference_definitions_and_autolinks_are_neutralised():
    out = sanitize_markdown("[1] see\n\n[1]: https://attacker.example/?d=1\n")
    assert "\n[1]:" not in out and "&#91;1]:" in out
    assert "https:/" + ZWSP + "/attacker" in out  # no bare autolink either
    out = sanitize_markdown("<https://attacker.example/x> and www.attacker.example")
    assert "<" not in out and "www" + ZWSP + ".attacker" in out


def test_split_across_stream_chunks_and_joined_pieces():
    payload = "Here ![x](https://attacker.example/?q=987654.32) and [a](https://attacker.example) ok [1]"
    sanitizer = MarkdownSanitizer()
    out = "".join(sanitizer.feed(payload[i : i + 3]) for i in range(0, len(payload), 3))
    out += sanitizer.flush()
    assert out == "Here  and a ok [1]"
    # Pieces handled separately never join into a link, definition or image.
    for text in (
        "[1]<b>(https://attacker.example)",
        "[1]<b>: https://attacker.example",
    ):
        joined = sanitize_markdown(text)
        assert "](" not in joined and "]:" not in joined, joined
    assert "![" not in sanitize_markdown("!<b>[x](/a)")


def test_unclosed_construct_is_escaped_after_the_hold_limit():
    sanitizer = MarkdownSanitizer()
    first = sanitizer.feed("[" + "a" * 1200)
    assert first.startswith("&#91;")  # emitted, escaped: can never become a link
    out = first + sanitizer.feed("](https://attacker.example)") + sanitizer.flush()
    assert "[" not in out  # no live bracket left to open a link


def test_ordinary_answers_are_unchanged():
    text = (
        "**HHI** is 0.117 [1]; P/E 21.5 [2].\n\n| a | b |\n|---|---|\n| 1 < 2 | x |\n"
        "- item `code`\n> quote!"
    )
    assert sanitize_markdown(text) == text
