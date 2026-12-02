"""The ``record_http`` fail-fast guard (#1469).

A ``record_http`` test that cannot replay a cassette must fail before it can
reach the network, not 401 against live FMP with the fake test key.
"""

import socket

import pytest

import importlib.util as _ilu
import sys as _sys
from pathlib import Path as _Path

_NAME = "_fmp_cached_record_guard"
if _NAME in _sys.modules:
    guard = _sys.modules[_NAME]
else:
    _spec = _ilu.spec_from_file_location(
        _NAME, _Path(__file__).resolve().parent / "_record_guard.py"
    )
    guard = _ilu.module_from_spec(_spec)
    _sys.modules[_NAME] = guard
    _spec.loader.exec_module(guard)


def test_non_loopback_connect_is_blocked():
    """A socket connect to a public host raises instead of going out."""
    with guard.network_blocked():
        with pytest.raises(guard.NetworkBlockedError):
            socket.create_connection(("financialmodelingprep.com", 443), timeout=1)
        with pytest.raises(guard.NetworkBlockedError):
            socket.getaddrinfo("financialmodelingprep.com", 443)


def test_loopback_is_still_allowed():
    """The event loop's self-pipe and local servers keep working."""
    with guard.network_blocked():
        assert socket.getaddrinfo("127.0.0.1", 80)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname(), timeout=2)
        client.close()
        listener.close()


def test_block_is_removed_on_exit():
    """The patch never leaks into the next test."""
    before = (socket.getaddrinfo, socket.socket.connect)
    with guard.network_blocked():
        pass
    assert (socket.getaddrinfo, socket.socket.connect) == before


def test_missing_cassette_fails_fast(tmp_path):
    """No cassette file -> a clear failure, never a live call."""
    module = tmp_path / "test_x.py"
    with pytest.raises(guard.MissingCassetteError, match="no cassette"):
        guard.require_cassette(module, "test_missing")


def test_present_cassette_is_returned(tmp_path):
    """The path matches the one pytest-recorder derives."""
    module = tmp_path / "test_x.py"
    expected = guard.cassette_path(module, "test_present")
    expected.parent.mkdir(parents=True)
    expected.write_text("interactions: []\n", encoding="utf-8")
    assert guard.require_cassette(module, "test_present") == expected
    assert expected.parent.name == "test_x"
    assert expected.name.startswith("test_present_urllib3_v")


def test_recording_allows_missing_cassette_and_network():
    """``--record http`` is the deliberate re-record path and is exempt."""
    assert guard.is_recording("http") and guard.is_recording("all")
    assert not guard.is_recording("none")
    assert not guard.is_recording(None)
