"""pytest plugin that local CI loads into portfolio unit-test runs (#1460).

``scripts/local_ci.py`` copies this file into a temp directory, puts it on
``PYTHONPATH`` and runs ``pytest -p local_ci_pytest_plugin``. It does two
things:

* refuses every non-loopback ``socket.connect``/``connect_ex``/DNS lookup
  and every non-loopback ``curl_cffi`` request (libcurl resolves and connects
  in C, below the socket patch), so a test that lost its recorded cassette
  fails instead of calling a live API. Loopback stays open for local servers
  and the dummy ``DB_HOST=127.0.0.1``, except port 3306 (the live MySQL).
  Local CI also points every ``*_PROXY`` variable at a dead loopback port as a
  backstop for clients this plugin cannot patch;
* writes the outcome (pass/skip/collected counts, the node ids of failed tests
  and collection errors with the first line of each failure, and the hosts it
  refused) as JSON to the path in ``LOCAL_CI_PYTEST_REPORT``, so local CI can
  diff head against the base. Node ids are relative to the working directory
  (the checkout root), not to pytest's rootdir, so head and base runs compare
  even when a package's ini file moves the rootdir;
* when ``LOCAL_CI_PYTEST_SELECT`` names a JSON list of such node ids, keeps
  only those tests (local CI re-runs just head's failures on the merge base).
"""

from __future__ import annotations

import importlib.util
import ipaddress
import json
import os
import re
import socket
from typing import Any
from urllib.parse import urlsplit

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_GETADDRINFO = socket.getaddrinfo
_STATE: dict[str, Any] = {
    "passed": 0,
    "skipped": 0,
    "collected": 0,
    "failed": [],
    "messages": {},
    "blocked": [],
}
# Loopback ports refused anyway: the operator's live MySQL listens on 3306.
BLOCKED_LOOPBACK_PORTS = frozenset({3306})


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


def _port(address: Any) -> int | None:
    if isinstance(address, tuple) and len(address) > 1:
        try:
            return int(address[1])
        except (TypeError, ValueError):
            return None
    return None


def _guard(address: Any) -> None:
    if is_loopback(address):
        port = _port(address)
        if port not in BLOCKED_LOOPBACK_PORTS:
            return
        host = f"{address[0]}:{port}"
    else:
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


def _guard_url(url: Any) -> None:
    parts = urlsplit(str(url))
    try:
        port = parts.port
    except ValueError:
        port = None
    _guard((parts.hostname or "", port or 0))


def patch_curl_cffi() -> bool:
    """Guard ``curl_cffi`` sessions, whose libcurl bypasses ``socket``."""
    if importlib.util.find_spec("curl_cffi") is None:
        return False
    from curl_cffi import requests as curl_requests  # pylint: disable=C0415

    real_sync = curl_requests.Session.request
    real_async = curl_requests.AsyncSession.request

    def request(self: Any, method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        _guard_url(url)
        return real_sync(self, method, url, *args, **kwargs)

    async def async_request(
        self: Any, method: Any, url: Any, *args: Any, **kwargs: Any
    ) -> Any:
        _guard_url(url)
        return await real_async(self, method, url, *args, **kwargs)

    curl_requests.Session.request = request  # type: ignore[method-assign]
    curl_requests.AsyncSession.request = async_request  # type: ignore[method-assign]
    return True


# Installed at import time: ``-p`` plugins import before any conftest runs.
socket.socket.connect = _connect  # type: ignore[method-assign]
socket.socket.connect_ex = _connect_ex  # type: ignore[method-assign]
socket.getaddrinfo = _getaddrinfo
patch_curl_cffi()


def normalize_message(text: str, roots: tuple[str, ...] = ()) -> str:
    """Return a failure's first line without run-specific paths or addresses."""
    line = text.strip().splitlines()[0] if text.strip() else ""
    for root in roots:
        if root:
            line = line.replace(root, "<root>").replace(
                root.replace("\\", "/"), "<root>"
            )
    line = re.sub(r"0x[0-9a-fA-F]+", "0x?", line)
    return re.sub(r"pytest-\d+", "pytest-N", line)


def _message(report: Any) -> str:
    longrepr = getattr(report, "longrepr", None)
    crash = getattr(longrepr, "reprcrash", None)
    text = getattr(crash, "message", None) or str(longrepr or "")
    roots = (os.getcwd(), os.environ.get("HOME", ""))
    return normalize_message(text, roots)


_ROOTPATH: list[str] = []


def cwd_nodeid(nodeid: str, rootpath: str, cwd: str) -> str:
    """Return ``nodeid`` (relative to ``rootpath``) relative to ``cwd``."""
    path, sep, rest = nodeid.partition("::")
    if not rootpath or not path:
        return nodeid
    try:
        rel = os.path.relpath(os.path.join(rootpath, path), cwd)
    except ValueError:  # another drive
        return nodeid
    if rel.startswith(".."):
        return nodeid
    return rel.replace(os.sep, "/") + sep + rest


def _id(nodeid: str) -> str:
    return cwd_nodeid(nodeid, _ROOTPATH[0] if _ROOTPATH else "", os.getcwd())


def _fail(nodeid: str, report: Any = None) -> None:
    nodeid = _id(nodeid)
    if nodeid not in _STATE["failed"]:
        _STATE["failed"].append(nodeid)
        if report is not None:
            _STATE["messages"][nodeid] = _message(report)


# Local CI deselects these; packages with ``--strict-markers`` reject a ``-m``
# expression naming a marker they never registered.
EXCLUDED_MARKERS = ("integration", "live", "benchmark", "requires_agents")
EXCLUDED_MARKERS += ("requires_mysql",)


def pytest_configure(config: Any) -> None:
    """Register the markers local CI's ``-m`` expression names."""
    for name in EXCLUDED_MARKERS:
        config.addinivalue_line("markers", f"{name}: deselected by local CI")
    _ROOTPATH[:] = [str(config.rootpath)]


def selected_ids() -> set[str] | None:
    """Return the node ids ``LOCAL_CI_PYTEST_SELECT`` keeps, or None (all)."""
    path = os.environ.get("LOCAL_CI_PYTEST_SELECT")
    if not path:
        return None
    with open(path, encoding="utf-8") as handle:
        return set(json.load(handle))


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    """Keep only the selected node ids (base re-runs of head's failures)."""
    wanted = selected_ids()
    if wanted is None:
        return
    keep = [item for item in items if _id(item.nodeid) in wanted]
    dropped = [item for item in items if _id(item.nodeid) not in wanted]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = keep


def pytest_collectreport(report: Any) -> None:
    """Record collection errors (``--continue-on-collection-errors``)."""
    if report.failed:
        _fail(report.nodeid or "<collection>", report)


def pytest_collection_finish(session: Any) -> None:
    """Record how many tests survived ``-m`` deselection."""
    _STATE["collected"] = len(session.items)


def pytest_runtest_logreport(report: Any) -> None:
    """Count passes and skips; record failing node ids (any phase)."""
    if report.failed:
        _fail(report.nodeid, report)
    elif report.when == "call" and report.passed:
        _STATE["passed"] += 1
    elif report.skipped and report.when in ("setup", "call"):
        _STATE["skipped"] += 1


def pytest_sessionfinish(  # pylint: disable=unused-argument
    session: Any, exitstatus: Any  # noqa: ARG001
) -> None:
    """Write the JSON report."""
    path = os.environ.get("LOCAL_CI_PYTEST_REPORT")
    if not path:
        return
    report = {**_STATE, "exitstatus": int(exitstatus)}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=1)
