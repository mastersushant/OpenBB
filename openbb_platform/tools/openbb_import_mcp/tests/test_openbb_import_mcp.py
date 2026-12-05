"""openbb-import-mcp: stdio MCP server over the import client (#1520)."""

# ruff: noqa: D103

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from openbb_import_mcp import tools as mcp_tools
from openbb_import_mcp.tools import PathNotAllowed, resolve_allowed_path

TOKEN = "stub-secret-token-1520"  # noqa: S105  # nosec B105
UPLOAD_ID = "20261205T101010Z-abcd1234"
SHA = "0123456789abcdef" * 4  # digits: must not be masked

# Synthetic row values. They sit in the uploaded file and in fields a buggy
# server might leak; none may ever reach a tool result.
ROW_VALUES = (
    "ZZROWCELL-SECRET",
    "ZZSYMBOL-QQQX",
    "98765.4321",
    "ZZDESCRIPTION-LEAK",
    "Brokerage 1234-5678-9012",
)
FILE_TEXT = "Account,Symbol,Description,Quantity\n" + (
    "Brokerage 1234-5678-9012,ZZSYMBOL-QQQX,ZZDESCRIPTION-LEAK ZZROWCELL-SECRET,"
    "98765.4321\n"
)

TOOL_NAMES = {
    "import_sources",
    "import_upload",
    "import_status",
    "import_preview_summary",
    "import_accept",
    "import_templates",
    "import_receipts",
}

PKG_DIRS = [
    str(Path(__file__).resolve().parents[1]),
    str(Path(__file__).resolve().parents[2] / "openbb_import_client"),
]


def _summary(state: str) -> dict[str, Any]:
    return {
        "upload_id": UPLOAD_ID,
        "state": state,
        "institution": "fidelity",
        "doc_type": "positions",
        "account": "Brokerage 1234-5678-9012",
        "sha256": SHA,
        "importer": "fidelity-positions",
        "rows": 1,
        "clean_rows": 1,
        "flag_counts": {"correction": 0},
        "reasons": {"cost basis not provided by the broker": 1},
        "counts": {"staged": 1},
        "reason": "",
        "messages": [],
        "ready_to_accept": state == "blocked",
        # Leak vectors a buggy server might add; the MCP layer must drop them.
        "records": [{"symbol": "ZZSYMBOL-QQQX", "qty": "98765.4321"}],
        "preview_rows": [["ZZROWCELL-SECRET", "ZZDESCRIPTION-LEAK"]],
        "raw_text": FILE_TEXT,
    }


class Stub:
    """Shared state for the stub import-wizard server."""

    def __init__(self) -> None:
        self.state = "blocked"
        self.requests: list[dict[str, Any]] = []
        self.port = 0
        self.decide_body: Any = None


def _handler(stub: Stub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def _send(self, code: int, body: Any) -> None:
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _route(self, method: str) -> None:  # noqa: PLR0911
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            stub.requests.append({"method": method, "path": self.path, "body": body})
            if self.headers.get("Authorization", "") != f"Bearer {TOKEN}":
                return self._send(403, {"detail": "authorized connection required"})
            path = self.path.split("?")[0]
            if method == "POST" and path == "/import/upload":
                return self._send(200, {"upload_id": UPLOAD_ID, "message": "queued"})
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
                            "sample_row": "ZZROWCELL-SECRET",
                        }
                    ],
                )
            if method == "POST" and path == "/import/decide":
                if stub.decide_body is not None:
                    return self._send(409, stub.decide_body)
                if stub.state != "blocked":
                    return self._send(409, {"message": "upload is failed"})
                stub.state = "completed"
                return self._send(200, {"message": f"{UPLOAD_ID} accepted: 1 rows"})
            if method == "GET" and path == "/import/w/history":
                return self._send(
                    200,
                    [
                        {
                            "accepted_at": "2026-12-05T10:11:00Z",
                            "document": "Fidelity · positions",
                            "period": "",
                            "published": 1,
                            "skipped": 0,
                            "target": "sandbox",
                            "importer": "fidelity-positions 1",
                            "file_sha256": "aaaaaaaaaaaaaaaa…",
                            "receipt_id": "bbbbbbbbbbbbbbbb…",
                            "rows": [{"symbol": "ZZSYMBOL-QQQX"}],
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
                            "body": "ZZROWCELL-SECRET",
                        }
                    ],
                )
            return self._send(404, {"message": "not found"})

        def do_GET(self) -> None:  # noqa: N802
            self._route("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._route("POST")

    return Handler


@pytest.fixture
def stub() -> Any:
    state = Stub()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.port = server.server_port
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def env(tmp_path: Path, stub: Stub) -> dict[str, str]:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (allowed / "positions.csv").write_text(FILE_TEXT, encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.csv").write_text(FILE_TEXT, encoding="utf-8")
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")
    out = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("OPENBB_IMPORT") and k != "PYTHONPATH"
    }
    out.update(
        {
            "OPENBB_IMPORT_URL": f"http://127.0.0.1:{stub.port}/import",
            "OPENBB_IMPORT_TOKEN_FILE": str(token_file),
            "OPENBB_IMPORT_ALLOWED_DIRS": str(allowed),
            "PYTHONPATH": os.pathsep.join(PKG_DIRS),
        }
    )
    return out


async def _drive(env: dict[str, str], calls: list[tuple[str, dict]], errlog: Path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "openbb_import_mcp"], env=env
    )
    results: list[tuple[str, Any]] = []
    with errlog.open("w", encoding="utf-8") as err:
        async with stdio_client(params, errlog=err) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                names = {t.name for t in listed.tools}
                for name, args in calls:
                    res = await session.call_tool(name, args)
                    results.append((name, res))
    return names, results


def _run(env, calls, tmp_path):
    return asyncio.run(_drive(env, calls, tmp_path / "server-stderr.log"))


def _payload(res: Any) -> dict[str, Any]:
    assert not res.isError, res.content[0].text
    return res.structuredContent


def _error(res: Any) -> str:
    assert res.isError
    return res.content[0].text


# ---- protocol: every tool over stdio -----------------------------------------


def test_every_tool_over_stdio(env, stub, tmp_path):
    file_path = str(Path(env["OPENBB_IMPORT_ALLOWED_DIRS"]) / "positions.csv")
    calls = [
        ("import_sources", {}),
        ("import_templates", {}),
        ("import_upload", {"path": file_path, "source": "fidelity-positions"}),
        ("import_status", {}),
        ("import_status", {"upload_id": UPLOAD_ID}),
        ("import_preview_summary", {"upload_id": UPLOAD_ID}),
        ("import_accept", {"upload_id": UPLOAD_ID}),
        ("import_receipts", {}),
    ]
    names, results = _run(env, calls, tmp_path)
    assert names == TOOL_NAMES
    out = {}
    for name, res in results:
        out.setdefault(name, []).append(_payload(res))

    sources = {s["source"] for s in out["import_sources"][0]["sources"]}
    assert "fidelity-positions" in sources
    assert out["import_templates"][0]["templates"][0]["kind"] == "holding_map_csv"
    upload = out["import_upload"][0]
    assert upload["upload_id"] == UPLOAD_ID
    assert upload["sha256"] == SHA
    assert upload["account"] == "Account (****9012)"
    assert out["import_status"][0]["uploads"][0]["account"] == "Account (****5432)"
    assert out["import_status"][1]["state"] == "blocked"
    preview = out["import_preview_summary"][0]
    assert preview["ready_to_accept"] is True
    assert preview["rows"] == 1
    assert preview["reasons"] == {"cost basis not provided by the broker": 1}
    accepted = out["import_accept"][0]
    assert accepted["upload_id"] == UPLOAD_ID
    assert accepted["sha256"] == SHA
    assert accepted["state"] == "accepted"
    receipt = out["import_receipts"][0]["receipts"][0]
    assert receipt["published"] == 1
    assert receipt["accepted_at"] == "2026-12-05T10:11:00Z"
    assert out["import_status"][0]["uploads"][0]["received"] == "2026-12-05T10:10:10Z"
    # Only one state-changing request reached the server.
    decides = [r for r in stub.requests if r["path"] == "/import/decide"]
    assert len(decides) == 1
    uploads = [r for r in stub.requests if r["path"] == "/import/upload"]
    assert uploads[0]["body"]["document"] == "fidelity:positions"


def test_no_tool_result_contains_row_values_or_token(env, tmp_path):
    file_path = str(Path(env["OPENBB_IMPORT_ALLOWED_DIRS"]) / "positions.csv")
    calls = [
        ("import_sources", {}),
        ("import_templates", {}),
        ("import_upload", {"path": file_path, "source": "fidelity-positions"}),
        ("import_status", {}),
        ("import_status", {"upload_id": UPLOAD_ID}),
        ("import_preview_summary", {"upload_id": UPLOAD_ID}),
        ("import_accept", {"upload_id": UPLOAD_ID}),
        ("import_receipts", {}),
        ("import_accept", {"upload_id": UPLOAD_ID}),  # error path
        ("import_upload", {"path": file_path, "source": "nope"}),  # error path
    ]
    _names, results = _run(env, calls, tmp_path)
    blob = json.dumps([r.model_dump(mode="json") for _n, r in results])
    for value in (*ROW_VALUES, TOKEN, "Symbol,Description"):
        assert value not in blob, value
    stderr = (tmp_path / "server-stderr.log").read_text(encoding="utf-8")
    assert TOKEN not in stderr
    assert "ZZROWCELL-SECRET" not in stderr


def test_accept_requires_passing_preview(env, stub, tmp_path):
    calls = [
        ("import_accept", {"upload_id": UPLOAD_ID}),  # no preview yet
    ]
    _n, results = _run(env, calls, tmp_path)
    assert "preview" in _error(results[0][1])
    assert not [r for r in stub.requests if r["path"] == "/import/decide"]

    stub.state = "failed"
    calls = [
        ("import_preview_summary", {"upload_id": UPLOAD_ID}),
        ("import_accept", {"upload_id": UPLOAD_ID}),
    ]
    _n, results = _run(env, calls, tmp_path)
    assert _payload(results[0][1])["ready_to_accept"] is False
    assert "preview" in _error(results[1][1])
    assert not [r for r in stub.requests if r["path"] == "/import/decide"]


def test_failed_preview_does_not_arm_accept_when_server_turns_ready(env, stub):
    from openbb_import_client.client import ValidationError

    impl = mcp_tools.ImportTools(env=env)  # real client against the stub
    stub.state = "failed"
    assert impl.preview_summary(UPLOAD_ID)["ready_to_accept"] is False
    stub.state = "blocked"  # the server would now accept; the gate must not
    with pytest.raises(ValidationError, match="preview"):
        impl.accept(UPLOAD_ID)
    assert not [r for r in stub.requests if r["path"] == "/import/decide"]
    # After a passing preview the same session can accept.
    assert impl.preview_summary(UPLOAD_ID)["ready_to_accept"] is True
    assert impl.accept(UPLOAD_ID)["state"] == "accepted"


def test_upload_outside_allowlist_is_refused_over_stdio(env, stub, tmp_path):
    outside = str(tmp_path / "outside" / "secret.csv")
    traversal = str(Path(env["OPENBB_IMPORT_ALLOWED_DIRS"]) / ".." / "outside")
    calls = [
        ("import_upload", {"path": outside, "source": "fidelity-positions"}),
        (
            "import_upload",
            {"path": traversal + os.sep + "secret.csv", "source": "fidelity-lots"},
        ),
    ]
    _n, results = _run(env, calls, tmp_path)
    for _name, res in results:
        assert "allowed" in _error(res)
    assert not [r for r in stub.requests if r["path"] == "/import/upload"]


def test_missing_token_file_error_is_clean(env, tmp_path):
    env = {**env, "OPENBB_IMPORT_TOKEN_FILE": str(tmp_path / "missing")}
    _n, results = _run(env, [("import_status", {})], tmp_path)
    assert _error(results[0][1]).endswith(": authentication failed")


def test_gateway_error_text_never_reaches_tool_error(env, stub, tmp_path):
    stub.decide_body = {
        "message": "duplicate entry 'ACCT 9876-5432-10' row qty 1500"
    }
    calls = [
        ("import_preview_summary", {"upload_id": UPLOAD_ID}),
        ("import_accept", {"upload_id": UPLOAD_ID}),
    ]
    _n, results = _run(env, calls, tmp_path)
    err = _error(results[1][1])
    assert "9876" not in err
    assert "1500" not in err
    assert "duplicate" not in err
    assert err.endswith(": validation failed")


# ---- path allowlist (unit) ---------------------------------------------------


@pytest.fixture
def dirs(tmp_path: Path) -> dict[str, Path]:
    allowed = tmp_path / "imp"
    (allowed / "sub").mkdir(parents=True)
    (allowed / "a.csv").write_text("x", encoding="utf-8")
    (allowed / "sub" / "b.csv").write_text("x", encoding="utf-8")
    sibling = tmp_path / "imp2"  # shares the prefix of the allowed folder
    sibling.mkdir()
    (sibling / "c.csv").write_text("x", encoding="utf-8")
    (tmp_path / "out.csv").write_text("x", encoding="utf-8")
    return {"allowed": allowed, "sibling": sibling, "root": tmp_path}


def _envd(*paths: Path) -> dict[str, str]:
    return {"OPENBB_IMPORT_ALLOWED_DIRS": os.pathsep.join(str(p) for p in paths)}


def test_allowlist_accepts_files_inside(dirs):
    env = _envd(dirs["allowed"])
    assert resolve_allowed_path(str(dirs["allowed"] / "a.csv"), env) == (
        dirs["allowed"] / "a.csv"
    ).resolve(strict=True)
    assert resolve_allowed_path(str(dirs["allowed"] / "sub" / "b.csv"), env).name == (
        "b.csv"
    )


@pytest.mark.parametrize(
    "rel",
    [
        "../out.csv",
        "sub/../../out.csv",
        "sub/../a.csv",  # any '..' is refused, even if it lands inside
        "../imp2/c.csv",
    ],
)
def test_allowlist_rejects_traversal(dirs, rel):
    with pytest.raises(PathNotAllowed):
        resolve_allowed_path(
            str(dirs["allowed"]) + os.sep + rel, _envd(dirs["allowed"])
        )


def test_allowlist_rejects_outside_prefix_relative_and_unset(dirs):
    env = _envd(dirs["allowed"])
    for bad in (
        str(dirs["sibling"] / "c.csv"),  # string prefix match is not enough
        str(dirs["root"] / "out.csv"),
        "a.csv",  # relative
        "",
        str(dirs["allowed"]),  # a folder, not a file
        str(dirs["allowed"] / "missing.csv"),
    ):
        with pytest.raises(PathNotAllowed):
            resolve_allowed_path(bad, env)
    with pytest.raises(PathNotAllowed):
        resolve_allowed_path(str(dirs["allowed"] / "a.csv"), {})


def _symlink(link: Path, target: Path, is_dir: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:  # Windows without privilege
        pytest.skip(f"cannot create symlinks here: {exc}")


def test_allowlist_rejects_symlink_leaving_allowlist(dirs):
    env = _envd(dirs["allowed"])
    _symlink(dirs["allowed"] / "link.csv", dirs["root"] / "out.csv")
    with pytest.raises(PathNotAllowed):
        resolve_allowed_path(str(dirs["allowed"] / "link.csv"), env)
    _symlink(dirs["allowed"] / "linkdir", dirs["sibling"], is_dir=True)
    with pytest.raises(PathNotAllowed):
        resolve_allowed_path(str(dirs["allowed"] / "linkdir" / "c.csv"), env)
    # A link that stays inside the allowlist is fine.
    _symlink(dirs["allowed"] / "inner.csv", dirs["allowed"] / "a.csv")
    assert resolve_allowed_path(str(dirs["allowed"] / "inner.csv"), env).name == (
        "a.csv"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions are Windows-only")
def test_allowlist_rejects_junction_leaving_allowlist(dirs):
    import _winapi  # pylint: disable=import-outside-toplevel

    env = _envd(dirs["allowed"])
    junction = dirs["allowed"] / "junction"
    _winapi.CreateJunction(str(dirs["sibling"]), str(junction))
    assert (junction / "c.csv").is_file()  # the junction really points out
    with pytest.raises(PathNotAllowed):
        resolve_allowed_path(str(junction / "c.csv"), env)


def test_allowlist_multiple_roots(dirs):
    env = _envd(dirs["allowed"], dirs["sibling"])
    assert resolve_allowed_path(str(dirs["sibling"] / "c.csv"), env).name == "c.csv"


# ---- sanitisers (unit) -------------------------------------------------------


def test_sanitise_summary_keeps_only_whitelisted_fields():
    body = _summary("blocked")
    body["flag_counts"] = {"ZZROWCELL-SECRET": "ZZSYMBOL-QQQX", "correction": 2}
    body["counts"] = {"staged": True, "published": 3}
    out = mcp_tools.sanitise_summary(body)
    assert set(out) <= set(mcp_tools.SUMMARY_FIELDS)
    assert out["flag_counts"] == {"correction": 2}  # non-numeric value dropped
    assert "records" not in out and "raw_text" not in out
    assert out["counts"] == {"published": 3}
    assert out["upload_id"] == UPLOAD_ID and out["sha256"] == SHA
    assert out["account"] == "Account (****9012)"


def test_sanitise_ids_refuse_non_id_text():
    out = mcp_tools.sanitise_summary(
        {"upload_id": "ZZROWCELL SECRET; x", "sha256": "not-a-hash ZZROWCELL"}
    )
    assert out["upload_id"] == "" and out["sha256"] == ""


def test_sanitise_long_text_is_truncated():
    out = mcp_tools.sanitise_summary({"reason": "x" * 5000, "messages": ["y" * 999]})
    assert len(out["reason"]) <= mcp_tools.MAX_TEXT
    assert len(out["messages"][0]) <= mcp_tools.MAX_TEXT
