"""openbb-import client and CLI against a stub import-wizard server (#1519)."""

# ruff: noqa: D103

from __future__ import annotations

import base64
import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from openbb_import_client import cli
from openbb_import_client.client import (
    AuthError,
    ImportClient,
    UnavailableError,
    ValidationError,
    load_config,
    mask_label,
    resolve_source,
)

TOKEN = "stub-secret-token-1519"  # noqa: S105  # nosec B105
UPLOAD_ID = "20261205T101010Z-abcd1234"
SHA = "a" * 64
ROW_CELL = "ZZROWCELL-SECRET"  # would only appear if row contents leaked


def _summary(state: str = "blocked") -> dict[str, Any]:
    return {
        "upload_id": UPLOAD_ID,
        "state": state,
        "institution": "fidelity",
        "doc_type": "positions",
        # A server bug that forgot to mask must still be masked client-side.
        "account": "Brokerage 1234-5678-9012",
        "sha256": SHA,
        "importer": "fidelity-positions",
        "rows": 3,
        "clean_rows": 2,
        "flag_counts": {"correction": 1},
        "reasons": {"cost basis not provided by the broker": 1},
        "counts": {"staged": 3},
        "reason": "" if state != "failed" else "header not recognised",
        "messages": [],
        "ready_to_accept": state == "blocked",
    }


class Stub:
    """Shared state for the stub server."""

    def __init__(self) -> None:
        self.state = "blocked"
        self.down = False
        self.requests: list[dict[str, Any]] = []
        self.echo_auth = False


def _handler(stub: Stub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:  # silence stderr
            return

        def _send(self, code: int, body: Any, ctype: str = "application/json"):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _route(self, method: str) -> None:  # noqa: PLR0911
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            auth = self.headers.get("Authorization", "")
            stub.requests.append(
                {"method": method, "path": self.path, "body": body, "auth": auth}
            )
            if stub.down:
                return self._send(503, {"message": "evidence store is not configured"})
            if auth != f"Bearer {TOKEN}":
                msg = (
                    f"bad header {auth}"
                    if stub.echo_auth
                    else "authorized connection required"
                )
                return self._send(403, {"detail": msg})
            path = self.path.split("?")[0]
            if method == "GET" and path == "/import/redirect":
                self.send_response(302)
                self.send_header("Location", "/import/health")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            if method == "GET" and path == "/import/health":
                return self._send(200, {"status": "ok"})
            if method == "POST" and path == "/import/upload":
                if body.get("document") == "fidelity:echo":
                    return self._send(
                        422, {"message": f"bad request {auth} at {self.path}"}
                    )
                if body.get("document") == "fidelity:bad":
                    return self._send(422, {"message": "choose a document type"})
                return self._send(
                    200, {"message": f"{UPLOAD_ID} queued", "upload_id": UPLOAD_ID}
                )
            if method == "GET" and path == f"/import/api/uploads/{UPLOAD_ID}/summary":
                return self._send(200, _summary(stub.state))
            if method == "GET" and path.startswith("/import/api/uploads/"):
                return self._send(404, {"message": "unknown upload"})
            if method == "GET" and path == "/import/w/queue":
                return self._send(
                    200,
                    [
                        {
                            "upload_id": UPLOAD_ID,
                            "institution": "Fidelity",
                            "doc_type": "positions",
                            "account": "Joint 98765432",
                            "period": "unknown",
                            "status": "waiting",
                            "received": "2026-12-05T10:10:10Z",
                            "note": "",
                        },
                        {
                            "upload_id": "20261204T000000Z-ffff0000",
                            "institution": "Bank of America",
                            "doc_type": "checking",
                            "account": "Checking 1234",
                            "period": "2026-11-01 – 2026-11-30",
                            "status": "published",
                            "received": "2026-12-04T00:00:00Z",
                            "note": "",
                        },
                    ],
                )
            if method == "POST" and path == "/import/decide":
                if stub.state != "blocked":
                    return self._send(409, {"message": "upload is failed"})
                stub.state = "completed"
                return self._send(200, {"message": f"{UPLOAD_ID} accepted: 3 rows"})
            if method == "GET" and path == "/import/w/history":
                return self._send(
                    200,
                    [
                        {
                            "accepted_at": "2026-12-05T10:11:00Z",
                            "document": "Fidelity · positions",
                            "period": "",
                            "published": 3,
                            "skipped": 0,
                            "target": "sandbox",
                            "importer": "fidelity-positions 1",
                            "file_sha256": "aaaaaaaaaaaaaaaa…",
                            "receipt_id": "bbbbbbbbbbbbbbbb…",
                        }
                    ],
                )
            if method == "GET" and path == "/import/api/templates":
                return self._send(
                    200,
                    [
                        {
                            "kind": "holding_map_csv",
                            "source": "template:holding_map_csv",
                            "label": "Holding map (CSV)",
                            "filename": "holding_map.csv",
                        },
                        {
                            "kind": "config_yaml",
                            "source": "template:config_yaml",
                            "label": "Household configuration (YAML)",
                            "filename": "household_config.yaml",
                        },
                    ],
                )
            if method == "GET" and path == "/import/api/templates/holding_map_csv":
                return self._send(200, b"symbol,account\n", "text/csv")
            if method == "GET" and path == "/import/api/templates/config_yaml":
                return self._send(200, b"schema_version: 1\n", "application/yaml")
            return self._send(404, {"message": "not found"})

        def do_GET(self) -> None:  # noqa: N802
            self._route("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._route("POST")

    return Handler


@pytest.fixture
def stub(tmp_path: Path, monkeypatch) -> Any:
    state = Stub()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")
    monkeypatch.setenv(
        "OPENBB_IMPORT_URL", f"http://127.0.0.1:{server.server_port}/import"
    )
    monkeypatch.setenv("OPENBB_IMPORT_TOKEN_FILE", str(token_file))
    monkeypatch.delenv("OPENBB_IMPORT_CA_BUNDLE", raising=False)
    state.port = server.server_port
    state.token_file = token_file
    yield state
    server.shutdown()
    server.server_close()
    thread.join(5)


@pytest.fixture
def csv_file(tmp_path: Path) -> Path:
    path = tmp_path / "positions_synthetic.csv"
    path.write_text(f"Symbol,Quantity\n{ROW_CELL},10\n", encoding="utf-8")
    return path


def run(capsys, caplog, *argv: str) -> tuple[int, str]:
    caplog.set_level(logging.DEBUG)
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    text = out + err + caplog.text
    assert TOKEN not in text, "token leaked to output or logs"
    assert ROW_CELL not in text, "row contents leaked"
    return code, out


# ---- library ---------------------------------------------------------------


def test_mask_label_counts_all_digits() -> None:
    assert mask_label("Checking 1234") == "Checking 1234"
    assert mask_label("4111-1111-1111-1111") == "Account (****1111)"
    assert mask_label("1234 5678") == "Account (****5678)"
    assert mask_label("1.234.567") == "Account (****4567)"
    assert mask_label("") == ""


def test_resolve_source() -> None:
    assert resolve_source("fidelity-positions") == "fidelity:positions"
    assert resolve_source("fidelity-lots") == "fidelity:lots"
    assert resolve_source("fidelity-history") == "fidelity:activity"
    assert resolve_source("bofa-checking") == "bofa:checking"
    assert resolve_source("bofa-card") == "bofa:credit_card"
    assert resolve_source("template:holding_map_csv") == "owner:holding_map_csv"
    with pytest.raises(ValidationError):
        resolve_source("schwab-positions")
    with pytest.raises(ValidationError):
        resolve_source("template:")


def test_config_token_from_file_only(tmp_path: Path) -> None:
    tok = tmp_path / "t"
    tok.write_text("  abc  \n", encoding="utf-8")
    cfg = load_config(
        env={
            "OPENBB_IMPORT_URL": "https://h/import",
            "OPENBB_IMPORT_TOKEN_FILE": str(tok),
        }
    )
    assert cfg.token == "abc"  # noqa: S105
    assert "abc" not in repr(cfg)
    with pytest.raises(AuthError):
        load_config(
            env={"OPENBB_IMPORT_URL": "https://h/import", "OPENBB_IMPORT_TOKEN": "abc"}
        )
    with pytest.raises(AuthError):
        load_config(
            env={
                "OPENBB_IMPORT_URL": "https://h/import",
                "OPENBB_IMPORT_TOKEN_FILE": str(tmp_path / "none"),
            }
        )


def test_config_rejects_unsafe_urls(tmp_path: Path) -> None:
    tok = tmp_path / "t"
    tok.write_text("abc", encoding="utf-8")
    env = {"OPENBB_IMPORT_TOKEN_FILE": str(tok)}
    for url in (
        "http://example.com/import",
        "https://u:p@h/import",
        "https://h/import?k=v",
        "ftp://h/",
    ):
        with pytest.raises(ValidationError) as exc:
            load_config(base_url=url, env=env)
        assert "p@h" not in str(exc.value) and "k=v" not in str(exc.value)
    assert load_config(
        base_url="http://127.0.0.1:9/import", env=env
    ).base_url.startswith("http://127.0.0.1")


def test_ca_bundle_is_used(tmp_path: Path) -> None:
    tok = tmp_path / "t"
    tok.write_text("abc", encoding="utf-8")
    env = {
        "OPENBB_IMPORT_TOKEN_FILE": str(tok),
        "OPENBB_IMPORT_URL": "https://h/import",
    }
    with pytest.raises(ValidationError):
        load_config(ca_bundle=str(tmp_path / "missing.pem"), env=env)
    ca = tmp_path / "ca.pem"
    ca.write_text("x", encoding="utf-8")
    assert load_config(
        env={**env, "OPENBB_IMPORT_CA_BUNDLE": str(ca)}
    ).ca_bundle == str(ca)


def test_client_raises_typed_errors(stub) -> None:
    client = ImportClient(load_config())
    assert client.health()["status"] == "ok"
    with pytest.raises(ValidationError):
        client.summary("20260101T000000Z-00000000")
    stub.down = True
    with pytest.raises(UnavailableError):
        client.health()


# ---- CLI commands ----------------------------------------------------------


def test_upload_human_and_request_shape(stub, csv_file, capsys, caplog) -> None:
    code, out = run(
        capsys,
        caplog,
        "upload",
        str(csv_file),
        "--source",
        "fidelity-positions",
        "--account-label",
        "Brokerage 4321",
        "--as-of",
        "2026-12-01",
    )
    assert code == 0
    assert UPLOAD_ID in out and SHA[:16] in out
    assert "Account (****9012)" in out
    post = next(r for r in stub.requests if r["path"] == "/import/upload")
    assert post["body"]["document"] == "fidelity:positions"
    assert post["body"]["account_label"] == "Brokerage 4321"
    assert post["body"]["as_of"] == "2026-12-01"
    assert base64.b64decode(post["body"]["file"]["data"]) == csv_file.read_bytes()
    assert post["body"]["file"]["name"] == csv_file.name


def test_upload_quarantined_exits_2(stub, csv_file, capsys, caplog) -> None:
    stub.state = "failed"
    code, out = run(
        capsys, caplog, "upload", str(csv_file), "--source", "bofa-card", "--json"
    )
    assert code == 2
    assert json.loads(out)["state"] == "failed"


def test_upload_validation_error_exits_2(stub, csv_file, capsys, caplog) -> None:
    code, _ = run(capsys, caplog, "upload", str(csv_file), "--source", "fidelity:bad")
    assert code == 2
    code, _ = run(
        capsys,
        caplog,
        "upload",
        str(csv_file.parent / "nope.csv"),
        "--source",
        "bofa-card",
    )
    assert code == 2


def test_status_all_and_one(stub, capsys, caplog) -> None:
    code, out = run(capsys, caplog, "status")
    assert code == 0
    assert UPLOAD_ID in out and "Account (****5432)" in out and "98765432" not in out
    code, out = run(capsys, caplog, "status", UPLOAD_ID, "--json")
    assert code == 0
    body = json.loads(out)
    assert body["upload_id"] == UPLOAD_ID and body["sha256"] == SHA
    assert body["account"] == "Account (****9012)"


def test_preview_counts_hashes_masked_only(stub, capsys, caplog) -> None:
    code, out = run(capsys, caplog, "preview", UPLOAD_ID)
    assert code == 0
    for needle in (
        "rows",
        "3",
        SHA,
        "Account (****9012)",
        "correction",
        "cost basis not provided",
    ):
        assert needle in out
    assert "1234-5678-9012" not in out
    code, out = run(capsys, caplog, "preview", UPLOAD_ID, "--json")
    body = json.loads(out)
    assert body["rows"] == 3 and body["account"] == "Account (****9012)"
    assert set(body) >= {"sha256", "flag_counts", "reasons", "ready_to_accept"}


def test_preview_quarantined_exits_2(stub, capsys, caplog) -> None:
    stub.state = "failed"
    code, out = run(capsys, caplog, "preview", UPLOAD_ID)
    assert code == 2 and "header not recognised" in out


def test_accept_requires_validated_upload(stub, capsys, caplog) -> None:
    for state in ("queued", "running", "failed", "rejected"):
        stub.state = state
        code, out = run(capsys, caplog, "accept", UPLOAD_ID)
        assert code == 2
        assert not any(r["path"] == "/import/decide" for r in stub.requests)
    stub.state = "blocked"
    code, out = run(capsys, caplog, "accept", UPLOAD_ID)
    assert code == 0 and "accepted" in out
    decide = next(r for r in stub.requests if r["path"] == "/import/decide")
    assert decide["body"] == {"upload_id": UPLOAD_ID, "accept": True}


def test_accept_unknown_upload_exits_2(stub, capsys, caplog) -> None:
    code, _ = run(capsys, caplog, "accept", "20260101T000000Z-00000000")
    assert code == 2


def test_templates_list_and_download(stub, tmp_path, capsys, caplog) -> None:
    code, out = run(capsys, caplog, "templates")
    assert code == 0 and "template:holding_map_csv" in out
    dest = tmp_path / "blank"
    code, out = run(capsys, caplog, "templates", "--download", str(dest))
    assert code == 0
    assert (dest / "holding_map.csv").read_text(encoding="utf-8") == "symbol,account\n"
    assert (dest / "household_config.yaml").exists()
    # Existing files are not overwritten without --force.
    code, _ = run(capsys, caplog, "templates", "--download", str(dest))
    assert code == 2
    code, _ = run(capsys, caplog, "templates", "--download", str(dest), "--force")
    assert code == 0


def test_receipts(stub, capsys, caplog) -> None:
    code, out = run(capsys, caplog, "receipts")
    assert code == 0 and "sandbox" in out
    code, out = run(capsys, caplog, "receipts", "--json")
    assert json.loads(out)[0]["published"] == 3


# ---- auth, unavailable, token hygiene -------------------------------------


def test_auth_failure_exits_3(stub, capsys, caplog) -> None:
    stub.token_file.write_text("wrong-token", encoding="utf-8")
    stub.echo_auth = True  # a hostile server echoing the header back
    code, _ = run(capsys, caplog, "receipts")
    assert code == 3


def test_missing_token_file_exits_3(stub, monkeypatch, capsys, caplog) -> None:
    monkeypatch.delenv("OPENBB_IMPORT_TOKEN_FILE")
    code, _ = run(capsys, caplog, "receipts")
    assert code == 3


def test_server_echoing_token_is_scrubbed(stub, capsys, caplog) -> None:
    stub.echo_auth = True
    stub.token_file.write_text(TOKEN + "x", encoding="utf-8")
    code, _ = run(capsys, caplog, "status")  # run() asserts no TOKEN in output
    assert code == 3


def test_unavailable_exits_4(stub, capsys, caplog) -> None:
    stub.down = True
    code, _ = run(capsys, caplog, "status")
    assert code == 4


def test_unreachable_host_exits_4(stub, monkeypatch, capsys, caplog) -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    monkeypatch.setenv("OPENBB_IMPORT_URL", f"http://127.0.0.1:{port}/import")
    code, out = run(capsys, caplog, "receipts", "--timeout", "2")
    assert code == 4


def test_no_token_flag_and_argv_never_echoed(stub, capsys, caplog) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["receipts", "--token", TOKEN])
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert TOKEN not in out + err


def test_redirects_are_not_followed(stub) -> None:
    client = ImportClient(load_config())
    with pytest.raises(UnavailableError):
        client._request("GET", "/redirect")  # noqa: SLF001
    assert [r["path"] for r in stub.requests] == ["/import/redirect"]


def test_validation_error_echoing_token_is_scrubbed(
    stub, csv_file, capsys, caplog
) -> None:
    code, _ = run(capsys, caplog, "upload", str(csv_file), "--source", "fidelity:echo")
    assert code == 2
    _, err = capsys.readouterr()


# ---- review fixes: proxy bypass and exit-code contract (#1519) -------------


def test_proxy_env_is_ignored_token_goes_direct(stub, monkeypatch) -> None:
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    dead_port = dead.getsockname()[1]
    dead.close()
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{dead_port}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    client = ImportClient(load_config())
    assert client.health()["status"] == "ok"
    assert [r["path"] for r in stub.requests] == ["/import/health"]


def test_non_pem_ca_bundle_is_validation_error(stub, tmp_path, capsys, caplog) -> None:
    ca = tmp_path / "ca.pem"
    ca.write_text("SECRET-CA-CONTENT not a pem", encoding="utf-8")
    monkey_url = "https://127.0.0.1:9/import"
    with pytest.raises(ValidationError) as exc:
        ImportClient(
            load_config(
                base_url=monkey_url,
                ca_bundle=str(ca),
            )
        )
    assert "SECRET-CA-CONTENT" not in str(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__
    code, _ = run(
        capsys, caplog, "receipts", "--url", monkey_url, "--ca-bundle", str(ca)
    )
    assert code == 2
    assert "SECRET-CA-CONTENT" not in capsys.readouterr().err


def test_non_utf8_token_file_exits_3(stub, capsys, caplog) -> None:
    stub.token_file.write_bytes(b"\xff\xfe\x80secret")
    code, _ = run(capsys, caplog, "receipts")
    assert code == 3
    with pytest.raises(AuthError) as exc:
        load_config()
    assert exc.value.__suppress_context__


def test_connection_oserror_maps_to_unavailable(stub, monkeypatch) -> None:
    client = ImportClient(load_config())

    def boom(*_a, **_k):
        raise ConnectionResetError("peer said SECRET-OS-DETAIL")

    monkeypatch.setattr(client._opener, "open", boom)  # noqa: SLF001
    with pytest.raises(UnavailableError) as exc:
        client.health()
    assert "SECRET-OS-DETAIL" not in str(exc.value)
