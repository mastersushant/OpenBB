#!/usr/bin/env python3
"""Container health probe for the Docker host OpenBB stack.

Usage (compose healthcheck)::

    openbb-healthcheck [--url URL] [--any-status] [--process NEEDLE]
                       [--requires db,llm]

Checks run in order and the first failure decides the exit code:

1. Liveness: ``--url`` answers (2xx/3xx, or any HTTP status with
   ``--any-status``), or a process whose command line contains
   ``--process`` is running.
2. Dependencies named in ``--requires``:

   * ``db``: secrets.env is filled in, ``DB_HOST:DB_PORT`` accepts TCP,
     and a ``SELECT 1`` login succeeds.
   * ``llm``: secrets.env is filled in and ``LITELLM_BASE_URL/v1/models``
     accepts ``LITELLM_API_KEY``.

Secrets arrive as files (``NAME_FILE`` -> ``/run/secrets/...``); this probe
runs via ``docker exec`` (no entrypoint), so it reads them itself.

Failure vocabulary (stack_status.py keys off the first word):

* ``WAITING ...``: dependency unreachable or secrets.env still holds
  placeholders. Acceptable only during first-time setup.
* ``AUTH_FAILED ...``: the dependency answered but refused our credentials
  (bad password, revoked grant, wrong master key). Never acceptable.
* ``UNHEALTHY ...``: the service itself is broken.

A missing dependency prints one of those and exits 1, so Docker
reports the container as unhealthy with a readable reason while the
process keeps running (``restart: unless-stopped`` only restarts on exit,
so there is no crash loop). Output never contains credential values.
"""

# Operator CLI: prints are its output, docker is resolved from PATH.
# ruff: noqa: T201, S603, S607

from __future__ import annotations

import argparse
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

PLACEHOLDER = "CHANGE_ME"
TIMEOUT = 4.0


def _fail(message: str) -> int:
    print(message)
    return 1


def _check_url(url: str, any_status: bool) -> str | None:
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as response:  # noqa: S310
            if response.status < 400:
                return None
            return f"UNHEALTHY: {url} answered HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        if any_status:
            return None
        return f"UNHEALTHY: {url} answered HTTP {exc.code}"
    except Exception as exc:  # pylint: disable=broad-except
        return f"UNHEALTHY: {url} not answering ({type(exc).__name__})"


def _check_process(needle: str) -> str | None:
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ")
        except OSError:
            continue
        if needle.encode() in cmdline:
            return None
    return f"UNHEALTHY: no process matching {needle!r}"


def _getenv(name: str) -> str:
    """Value of ``name``, or the contents of the file named by ``NAME_FILE``."""
    path = os.getenv(f"{name}_FILE")
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return os.getenv(name, "")


def _unfilled(*names: str) -> list[str]:
    return [n for n in names if not _getenv(n) or PLACEHOLDER in _getenv(n)]


def _check_db() -> str | None:
    missing = _unfilled("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")
    if missing:
        return (
            "WAITING for owner: secrets.env not filled in (" + ", ".join(missing) + ")"
        )
    host = _getenv("DB_HOST")
    port = int(_getenv("DB_PORT") or "3306")
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT):
            pass
    except OSError as exc:
        return (
            f"WAITING for DB access: {host}:{port} unreachable ({type(exc).__name__}); "
            "MySQL bind/firewall on the DB host not opened yet"
        )
    try:
        import pymysql  # pylint: disable=import-outside-toplevel

        conn = pymysql.connect(
            host=host,
            port=port,
            user=_getenv("DB_USER"),
            password=_getenv("DB_PASSWORD"),
            database=_getenv("DB_NAME"),
            connect_timeout=int(TIMEOUT),
        )
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT 1")
        finally:
            conn.close()
    except Exception as exc:  # pylint: disable=broad-except
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else ""
        return (
            f"AUTH_FAILED: DB {host}:{port} reachable but login failed "
            f"({type(exc).__name__} {code}); check DB_PASSWORD and the grant"
        )
    return None


def _check_llm() -> str | None:
    missing = _unfilled("LITELLM_BASE_URL", "LITELLM_API_KEY")
    if missing:
        return (
            "WAITING for owner: secrets.env not filled in (" + ", ".join(missing) + ")"
        )
    base = _getenv("LITELLM_BASE_URL").rstrip("/")
    request = urllib.request.Request(  # noqa: S310
        f"{base}/v1/models",
        headers={"Authorization": f"Bearer {_getenv('LITELLM_API_KEY')}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT):  # noqa: S310
            return None
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            return f"AUTH_FAILED: LLM {base} answered HTTP {exc.code}; check LITELLM_API_KEY"
        return f"UNHEALTHY: LLM {base} answered HTTP {exc.code}"
    except Exception as exc:  # pylint: disable=broad-except
        return (
            f"WAITING for LLM access: {base} unreachable ({type(exc).__name__}); "
            "LLM tunnel not connected (start the PC tunnel task)"
        )


def main() -> int:
    """Run the command-line entry point."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--url")
    parser.add_argument("--any-status", action="store_true")
    parser.add_argument("--process")
    parser.add_argument("--requires", default="")
    args = parser.parse_args()

    if args.url and (problem := _check_url(args.url, args.any_status)):
        return _fail(problem)
    if args.process and (problem := _check_process(args.process)):
        return _fail(problem)

    checks = {"db": _check_db, "llm": _check_llm}
    for name in filter(None, (part.strip() for part in args.requires.split(","))):
        if problem := checks[name]():
            return _fail(problem)
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
