"""pytest plugin that local CI loads into portfolio unit-test runs (#1460).

``scripts/local_ci.py`` copies this file into a temp directory, puts it on
``PYTHONPATH`` and runs ``pytest -p local_ci_pytest_plugin``. It does two
things:

* refuses every non-loopback ``socket.connect``, so a test that lost its
  recorded cassette fails instead of calling a live API (loopback stays open
  for local servers and the dummy ``DB_HOST=127.0.0.1``);
* writes the outcome (pass/skip counts, the node ids of failed tests and
  collection errors, and the hosts it refused) as JSON to the path in
  ``LOCAL_CI_PYTEST_REPORT``, so local CI can diff head against the base.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
from typing import Any

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_GETADDRINFO = socket.getaddrinfo
_STATE: dict[str, Any] = {"passed": 0, "skipped": 0, "failed": [], "blocked": []}


class NetworkBlockedError(ConnectionRefusedError):
    """A test tried to reach a non-loopback host under local CI."""


def is_loopback(address: Any) -> bool:
    """Return True for loopback hosts and for non-IP (``AF_UNIX``) addresses."""
    if not isinstance(address, tuple) or not address:
        return True
    host = address[0]
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host).split("%", 1)[0]
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _guard(address: Any) -> None:
    if not is_loopback(address):
        host = str(address[0])
        if host not in _STATE["blocked"]:
            _STATE["blocked"].append(host)
        raise NetworkBlockedError(f"local CI blocks network access to {host}")


def _connect(self: socket.socket, address: Any) -> None:
    _guard(address)
    _REAL_CONNECT(self, address)


def _connect_ex(self: socket.socket, address: Any) -> int:
    _guard(address)
    return _REAL_CONNECT_EX(self, address)


def _is_ip_literal(host: Any) -> bool:
    try:
        ipaddress.ip_address(str(host).split("%", 1)[0])
    except ValueError:
        return False
    return True


def _getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    # No DNS for remote names either: a lookup is already a network call.
    # IP literals resolve locally (servers bind 0.0.0.0); connect() guards them.
    if host and not _is_ip_literal(host):
        _guard((host, 0))
    return _REAL_GETADDRINFO(host, *args, **kwargs)


# Installed at import time: ``-p`` plugins import before any conftest runs.
socket.socket.connect = _connect  # type: ignore[method-assign]
socket.socket.connect_ex = _connect_ex  # type: ignore[method-assign]
socket.getaddrinfo = _getaddrinfo


def _fail(nodeid: str) -> None:
    if nodeid not in _STATE["failed"]:
        _STATE["failed"].append(nodeid)


# Local CI deselects these; packages with ``--strict-markers`` reject a ``-m``
# expression naming a marker they never registered.
EXCLUDED_MARKERS = ("integration", "live", "benchmark", "requires_agents")
EXCLUDED_MARKERS += ("requires_mysql",)


def pytest_configure(config: Any) -> None:
    """Register the markers local CI's ``-m`` expression names."""
    for name in EXCLUDED_MARKERS:
        config.addinivalue_line("markers", f"{name}: deselected by local CI")


def pytest_collectreport(report: Any) -> None:
    """Record collection errors (``--continue-on-collection-errors``)."""
    if report.failed:
        _fail(report.nodeid or "<collection>")


def pytest_runtest_logreport(report: Any) -> None:
    """Count passes and skips; record failing node ids (any phase)."""
    if report.failed:
        _fail(report.nodeid)
    elif report.when == "call" and report.passed:
        _STATE["passed"] += 1
    elif report.skipped and report.when in ("setup", "call"):
        _STATE["skipped"] += 1


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:  # noqa: ARG001
    """Write the JSON report."""
    path = os.environ.get("LOCAL_CI_PYTEST_REPORT")
    if not path:
        return
    report = {**_STATE, "exitstatus": int(exitstatus)}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=1)
