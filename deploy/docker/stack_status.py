#!/usr/bin/env python3
"""Report (and optionally wait for) the health of the `openbb` compose project.

    stack_status.py [--wait SECONDS]

Exit 0 when every container is healthy or is explicitly WAITING for the
owner's DB/LLM access (see healthcheck.py); exit 1 otherwise. Only
containers labelled with compose project `openbb` are inspected.
"""

# Operator CLI: prints are its output, docker is resolved from PATH.
# ruff: noqa: T201, S603, S607

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time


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


def _row(info: dict) -> tuple[str, str, str, str, str]:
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
    elif status == "none":
        verdict = "running"
    return name, ",".join(ports) or "-", verdict, str(info["RestartCount"]), note[:110]


def _settled(rows: list[tuple[str, str, str, str, str]]) -> bool:
    return bool(rows) and all(
        row[2] in {"healthy", "waiting", "running"} for row in rows
    )


def main() -> int:
    """Run the command-line entry point."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--wait", type=int, default=0)
    args = parser.parse_args()
    deadline = time.monotonic() + args.wait
    while True:
        rows = sorted(_row(info) for info in _containers())
        if _settled(rows) or time.monotonic() >= deadline:
            break
        time.sleep(10)
    print(f"{'CONTAINER':28} {'PORTS':11} {'HEALTH':9} {'RST':3} NOTE")
    for name, ports, verdict, restarts, note in rows:
        print(f"{name:28} {ports:11} {verdict:9} {restarts:3} {note}")
    return 0 if _settled(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
