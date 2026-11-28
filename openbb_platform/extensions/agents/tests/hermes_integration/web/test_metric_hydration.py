"""Metric tokens, private metric store and sidecar hydration (#1343 T02).

Synthetic sentinel values only, over the real stores (see ``metric_stack``).
"""

# pylint: disable=redefined-outer-name

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

pytest.importorskip("openbb_portfolio_intel")

from openbb_agents.hermes_integration import projection  # noqa: E402
from openbb_agents.hermes_integration.web import metric_tokens  # noqa: E402
from openbb_agents.hermes_integration.web.private_metrics import (  # noqa: E402
    STORE_ENV,
    PrivateMetricError,
    PrivateMetricStore,
    resolve_store_path,
)
from openbb_mcp_server.story_adapters.artifacts import ArtifactStore  # noqa: E402

from . import metric_stack  # noqa: E402
from .metric_stack import FIELD, OTHER, PRINCIPAL, SENTINEL  # noqa: E402

KEY = b"k" * 48
RUN = "a" * 32
ART = "b" * 32


@pytest.fixture
def stack(tmp_path, monkeypatch):
    return metric_stack.build(tmp_path, monkeypatch)


# ---- tokens -----------------------------------------------------------------------


def _issue(principal=PRINCIPAL, field=FIELD, now=1_000_000, ttl=300, key=KEY):
    return metric_tokens.issue(principal, RUN, ART, field, key=key, now=now, ttl=ttl)


def _code(token, principal=PRINCIPAL, now=1_000_000, key=KEY):
    with pytest.raises(metric_tokens.TokenDenied) as info:
        metric_tokens.verify(token, principal, key=key, now=now)
    return info.value.code


def test_token_round_trip_binds_run_artifact_field():
    token = _issue()
    assert token.startswith("mt1." + RUN + "." + ART + ".total_value.")
    claim = metric_tokens.verify(token, PRINCIPAL, key=KEY, now=1_000_100)
    assert (claim.run_id, claim.artifact_id, claim.field) == (RUN, ART, FIELD)
    assert PRINCIPAL not in token


def test_token_denials():
    token = _issue()
    assert _code(token, principal=OTHER) == "token_invalid"
    assert _code(token, key=b"z" * 48) == "token_invalid"
    assert _code(token, now=1_000_300) == "token_expired"
    forged = token[:-1] + ("0" if token[-1] != "0" else "1")
    assert _code(forged) == "token_invalid"
    swapped = token.replace("total_value", "market_value")
    assert _code(swapped) == "token_invalid"
    assert _code(token.replace("total_value", "account_number")) == (
        "field_not_allowlisted"
    )
    for bad in ("", "mt1", "mt2" + token[3:], token + ".x", "../" + token, None, 7):
        assert _code(bad) == "token_malformed"
    # A long-lived token (exp beyond the 900 s cap) is refused even with a valid MAC.
    exp = 1_000_000 + 5000
    mac = metric_tokens._mac(  # pylint: disable=protected-access
        KEY, PRINCIPAL, RUN, ART, FIELD, exp
    )
    assert _code(f"mt1.{RUN}.{ART}.{FIELD}.{exp}.{mac}") == "token_invalid"


def test_token_issue_limits():
    with pytest.raises(ValueError):
        _issue(ttl=901)
    with pytest.raises(ValueError):
        _issue(field="account_number")
    with pytest.raises(metric_tokens.TokenDenied):
        _issue(key=b"short")


# ---- store path -------------------------------------------------------------------


def test_store_path_must_be_outside_repo(tmp_path):
    repo_file = Path(projection.__file__).resolve().parent / "x.sqlite"
    with pytest.raises(PrivateMetricError) as info:
        resolve_store_path({STORE_ENV: str(repo_file)})
    assert info.value.code == "metric_store_in_repo"
    assert str(repo_file) not in str(info.value)
    with pytest.raises(PrivateMetricError) as info:
        resolve_store_path({STORE_ENV: "relative.sqlite"})
    assert info.value.code == "metric_store_unconfigured"
    ok = tmp_path / "outside" / "m.sqlite"
    assert resolve_store_path({STORE_ENV: str(ok)}) == ok.resolve()
    default = resolve_store_path({})
    assert default.name == "hfp_private_metrics.sqlite"
    assert default.is_relative_to(Path.home())


def test_store_rejects_unknown_fields_and_bad_values(tmp_path):
    store = PrivateMetricStore(tmp_path / "m.sqlite")
    for args, code in [
        ((RUN, ART, "account_number", "1"), "field_not_allowlisted"),
        (("../x", ART, FIELD, "1"), "metric_id_invalid"),
        ((RUN, ART, FIELD, "x" * 65), "metric_value_invalid"),
        ((RUN, ART, FIELD, "a\nb"), "metric_value_invalid"),
    ]:
        with pytest.raises(PrivateMetricError) as info:
            store.put(PRINCIPAL, *args)
        assert info.value.code == code
    store.put(PRINCIPAL, RUN, ART, FIELD, 12.5)
    assert store.get(PRINCIPAL, RUN, ART, FIELD) == "12.5"
    assert store.get(OTHER, RUN, ART, FIELD) is None


# ---- sidecar ----------------------------------------------------------------------


def test_run_card_lists_refs_and_handles_without_values(stack):
    card = stack["side"].get(f"/runs/{stack['run_id']}").json()
    assert "metrics_state" not in card
    [entry] = card["metrics"]
    assert set(entry) == {"artifact_id", "field", "ref", "handle"}
    assert entry["artifact_id"] == stack["artifact_id"] and entry["field"] == FIELD
    run_ref = projection.opaque_id("run", stack["run_id"], stack["key"])
    art_ref = projection.opaque_id("art", stack["artifact_id"], stack["key"])
    assert entry["ref"] == f"[[metric:{run_ref}:{art_ref}:{FIELD}]]"
    assert projection.METRIC_REF_RE.fullmatch(entry["ref"])
    assert entry["handle"].split(".")[1] == stack["run_id"]
    assert SENTINEL not in str(card)


def test_hydrate_returns_exact_value_for_valid_handle(stack):
    card = stack["side"].get(f"/runs/{stack['run_id']}").json()
    handle = card["metrics"][0]["handle"]
    resp = stack["side"].post("/metrics/hydrate", json={"handles": [handle]})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json()["results"] == [
        {
            "status": "ok",
            "run_id": stack["run_id"],
            "artifact_id": stack["artifact_id"],
            "field": FIELD,
            "value": SENTINEL,
        }
    ]


def _mint(stack, principal=PRINCIPAL, run=None, art=None, field=FIELD):
    return metric_tokens.issue(
        principal,
        run or stack["run_id"],
        art or stack["artifact_id"],
        field,
        key=stack["key"],
        now=int(time.time()),
    )


def _flip(handle):
    return handle[:-1] + ("0" if handle[-1] != "0" else "1")


def _hydrate_codes(client, handles):
    resp = client.post("/metrics/hydrate", json={"handles": handles})
    assert resp.status_code == 200, resp.text
    return [r.get("code", r["status"]) for r in resp.json()["results"]]


def test_hydrate_denials(stack):
    other_art = next((a for a in stack["artifacts"] if a != stack["artifact_id"]), None)
    handles = [
        _mint(stack, principal=OTHER),  # minted for another principal
        _mint(stack, run="c" * 32),  # not this principal's run
        _mint(stack, art="d" * 32),  # artifact not in the run
        _mint(stack, field="beta"),  # no stored value
        "mt1.../etc/passwd",
        _flip(_mint(stack)),
    ]
    codes = _hydrate_codes(stack["side"], handles)
    assert codes[:4] == [
        "token_invalid",
        "run_not_found",
        "artifact_missing",
        "metric_unavailable",
    ]
    assert codes[4] == "token_malformed"
    assert codes[5] == "token_invalid"
    if other_art:
        assert _hydrate_codes(stack["side"], [_mint(stack, art=other_art)]) == [
            "metric_unavailable"
        ]


def test_other_principal_cannot_hydrate_this_run(stack):
    other = metric_stack.sidecar_client(
        principal=OTHER,
        backend=stack["backend_for"](OTHER),
        metrics=stack["metrics"],
        token_file=stack["token_file"],
        token=stack["token"],
    )
    # A valid token for OTHER naming PRINCIPAL's run: the run is not OTHER's.
    assert _hydrate_codes(other, [_mint(stack, principal=OTHER)]) == ["run_not_found"]
    # PRINCIPAL's own handle presented to OTHER's sidecar: MAC binds the principal.
    assert _hydrate_codes(other, [_mint(stack)]) == ["token_invalid"]
    assert other.get(f"/runs/{stack['run_id']}").status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"handles": []},
        {"handles": ["x"] * 33},
        {"handles": ["x"], "path": "/etc/passwd"},
        {"handles": ["x" * 201]},
        {"tokens": ["x"]},
    ],
)
def test_hydrate_body_is_closed(stack, body):
    assert stack["side"].post("/metrics/hydrate", json=body).status_code == 422


def test_hydrate_guard_rejects_external_callers(stack):
    handle = _mint(stack)
    side = stack["side"]
    for headers, code in [
        ({"Origin": "https://pro.openbb.co"}, "origin_rejected"),
        ({"Referer": "https://pro.openbb.co/"}, "origin_rejected"),
        ({"Sec-Fetch-Site": "cross-site"}, "fetch_metadata_rejected"),
        ({"X-Hermes-Sidecar-Token": "wrong-token-value-123456"}, "token_mismatch"),
    ]:
        resp = side.post(
            "/metrics/hydrate", json={"handles": [handle]}, headers=headers
        )
        assert resp.status_code in (401, 403)
        assert resp.json()["error"] == code
        assert SENTINEL not in resp.text


def test_states_without_store_or_key(stack, monkeypatch):
    bare = metric_stack.sidecar_client(
        principal=PRINCIPAL,
        backend=stack["backend_for"](PRINCIPAL),
        metrics=None,
        token_file=stack["token_file"],
        token=stack["token"],
    )
    card = bare.get(f"/runs/{stack['run_id']}").json()
    assert (
        card["metrics_state"] == "metric_store_unconfigured" and "metrics" not in card
    )
    resp = bare.post("/metrics/hydrate", json={"handles": [_mint(stack)]})
    assert (resp.status_code, resp.json()) == (
        503,
        {"error": "metric_store_unconfigured"},
    )
    monkeypatch.delenv(projection.PROJECTION_KEY_ENV)
    card = stack["side"].get(f"/runs/{stack['run_id']}").json()
    assert card["metrics_state"] == "projection_key_unconfigured"
    resp = stack["side"].post("/metrics/hydrate", json={"handles": ["x"]})
    assert (resp.status_code, resp.json()) == (
        503,
        {"error": "projection_key_unconfigured"},
    )


def test_no_mcp_route_reads_private_metrics():
    """The MCP server package never touches the private table or module."""
    import openbb_mcp_server  # pylint: disable=import-outside-toplevel

    root = Path(openbb_mcp_server.__file__).resolve().parent
    offenders = [
        p.name
        for p in root.rglob("*.py")
        if any(
            word in p.read_text(encoding="utf-8", errors="ignore")
            for word in ("hfp_private_metrics", "private_metrics", "metric_hydration")
        )
    ]
    assert offenders == []


def test_hydrate_artifact_store_failure_is_distinct_and_fails_closed(
    stack, monkeypatch
):
    """An unreadable artifact store is not `artifact_missing`, and shows no value."""
    handle = (
        stack["side"].get(f"/runs/{stack['run_id']}").json()["metrics"][0]["handle"]
    )

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ArtifactStore, "list", broken)
    assert _hydrate_codes(stack["side"], [handle]) == ["metric_store_unavailable"]
