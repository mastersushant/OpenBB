#!/usr/bin/env python3
"""Report (and optionally wait for) the health of the `openbb` compose project.

    stack_status.py [--wait SECONDS] [--env-dir DIR]

Exit 0 when every container is healthy (or running without a healthcheck).
A container that is WAITING for DB/LLM access (healthcheck.py prints
``WAITING ...``) is acceptable ONLY while secrets.env still contains
``CHANGE_ME`` placeholders (first-time setup). Otherwise waiting,
unhealthy, auth-failed or stopped containers exit 1 and are listed with the
reason. An ``AUTH_FAILED`` note is never "waiting". Only containers labelled
with compose project `openbb` are inspected.
"""

# Operator CLI: prints are its output, docker is resolved from PATH.
# ruff: noqa: T201, S603, S607

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PLACEHOLDER = "CHANGE_ME"
Row = tuple[str, str, str, str, str]


def _containers() -> list[dict]:
    ids = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=openbb"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    if not ids:
        return []
    out = subprocess.run(
        ["docker", "inspect", *ids], check=True, capture_output=True, text=True
    ).stdout
    return json.loads(out)


def _row(info: dict) -> Row:
    name = info["Name"].lstrip("/")
    state = info["State"]["Status"]
    health = info["State"].get("Health") or {}
    status = health.get("Status", "none")
    logs = health.get("Log") or []
    message = (logs[-1].get("Output") or "").strip().splitlines()[-1:] if logs else []
    note = message[0] if message else ""
    ports = sorted(
        {
            f"{binding['HostPort']}"
            for bindings in (info["NetworkSettings"].get("Ports") or {}).values()
            if bindings
            for binding in bindings
        }
    )
    verdict = status
    if state != "running":
        verdict = state
    elif status != "healthy" and note.startswith("WAITING"):
        verdict = "waiting"
    elif status != "healthy" and note.startswith("AUTH_FAILED"):
        verdict = "auth-failed"
    elif status == "none":
        verdict = "running"
    return name, ",".join(ports) or "-", verdict, str(info["RestartCount"]), note[:110]


def placeholders_present(env_dir: Path) -> bool:
    """Return True while secrets.env is missing or still has CHANGE_ME values."""
    try:
        text = (env_dir / "secrets.env").read_text(encoding="utf-8")
    except OSError:
        return True
    return any(
        PLACEHOLDER in line.split("=", 1)[1]
        for line in text.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )


def _acceptable(allow_waiting: bool) -> set[str]:
    ok = {"healthy", "running"}
    if allow_waiting:
        ok.add("waiting")
    return ok


def _settled(rows: list[Row], allow_waiting: bool = False) -> bool:
    return bool(rows) and all(row[2] in _acceptable(allow_waiting) for row in rows)


def _failures(rows: list[Row], allow_waiting: bool = False) -> list[Row]:
    return [row for row in rows if row[2] not in _acceptable(allow_waiting)]


def main() -> int:
    """Run the command-line entry point."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--wait", type=int, default=0)
    parser.add_argument(
        "--env-dir", default=os.environ.get("OPENBB_ENV_DIR", "~/openbb-env")
    )
    args = parser.parse_args()
    allow_waiting = placeholders_present(Path(args.env_dir).expanduser())
    deadline = time.monotonic() + args.wait
    while True:
        rows = sorted(_row(info) for info in _containers())
        if _settled(rows, allow_waiting) or time.monotonic() >= deadline:
            break
        time.sleep(10)
    print(f"{'CONTAINER':28} {'PORTS':11} {'HEALTH':11} {'RST':3} NOTE")
    for name, ports, verdict, restarts, note in rows:
        print(f"{name:28} {ports:11} {verdict:11} {restarts:3} {note}")
    if allow_waiting:
        print("note: secrets.env still has CHANGE_ME placeholders; 'waiting' accepted")
    if not rows:
        print("FAILED: no openbb containers found")
        return 1
    failed = _failures(rows, allow_waiting)
    for name, _ports, verdict, _restarts, note in failed:
        print(f"FAILED: {name} is {verdict}: {note or 'no detail'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
