"""Fail-fast guard for ``record_http`` tests (#1469).

``pytest-recorder`` replays a cassette in ``record_mode=none`` when the file
exists. Two failure modes still let a test reach live FMP and 401 with the fake
key: the plugin is absent (the ``record_http`` fixture never wraps the test), or
a request escapes the vcr patch. This module makes both loud:

* ``require_cassette`` fails when the cassette file is missing;
* ``network_blocked`` refuses any non-loopback socket use, so an escaping
  request raises ``NetworkBlockedError`` instead of going out.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import urllib3


class NetworkBlockedError(RuntimeError):
    """A record_http test tried to reach a non-loopback host."""


class MissingCassetteError(RuntimeError):
    """A record_http test has no cassette to replay."""


def cassette_path(module_path: Path, test_name: str) -> Path:
    """Where pytest-recorder looks for ``test_name``'s cassette."""
    version = urllib3.__version__.split(".")[0]
    return (
        Path(module_path).parent
        / "record"
        / "http"
        / Path(module_path).stem
        / f"{test_name}_urllib3_v{version}.yaml"
    )


def require_cassette(module_path: Path, test_name: str) -> Path:
    """Return the cassette path, or fail fast when the file is absent."""
    path = cassette_path(module_path, test_name)
    if not path.is_file():
        raise MissingCassetteError(
            f"no cassette for {test_name}: expected {path}. A record_http test "
            "without a cassette would go to live FMP; never re-record against "
            "live FMP from CI."
        )
    return path


def is_recording(record_option: object) -> bool:
    """True for the deliberate re-record modes (``--record http|all``)."""
    text = str(record_option or "none").lower()
    return "http" in text or "all" in text


def _is_loopback(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(str(host).strip("[]")).is_loopback
    except ValueError:
        return False


@contextmanager
def network_blocked() -> Iterator[None]:
    """Refuse DNS lookups and connects to anything but loopback."""
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def getaddrinfo(host, *args, **kwargs):
        if not _is_loopback(host):
            raise NetworkBlockedError(f"network blocked in record_http test: {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    def _check(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(
            address[0]
        ):
            raise NetworkBlockedError(
                f"network blocked in record_http test: {address[0]}"
            )

    def connect(self, address):
        _check(self, address)
        return real_connect(self, address)

    def connect_ex(self, address):
        _check(self, address)
        return real_connect_ex(self, address)

    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]
    try:
        yield
    finally:
        socket.getaddrinfo = real_getaddrinfo  # type: ignore[assignment]
        socket.socket.connect = real_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = real_connect_ex  # type: ignore[method-assign]
