"""Hermetic unit-test fixtures (#1476)."""

import socket

import pytest
from openbb_core.provider.utils import url_safety


@pytest.fixture(autouse=True)
def _resolve_hosts_publicly_for_cassettes(request, monkeypatch):
    """Resolve hosts to a public address for cassette-replayed tests.

    The SSRF guard resolves DNS before the (replayed) request is made. Under
    the unit gate DNS is blocked, so the guard would refuse the cassette's
    own host before VCR could answer. No traffic leaves the process.
    """
    if request.node.get_closest_marker("record_http") is None:
        return

    def public(host, port, *args, **kwargs):  # noqa: ARG001
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("23.1.2.3", port))]

    monkeypatch.setattr(url_safety, "_default_resolver", public)
