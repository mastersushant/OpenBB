"""Shared fixtures for the Portfolio Intelligence unit tests."""

import itertools
import os
from pathlib import Path

import pytest

# Demo mode (#1269, plan Step 6.3): the unit suite exercises the labelled
# stub fallback with the provider tiers cleared, so it selects ``fallback``
# (also the backend default) explicitly; tests that need ``off`` or ``only``
# set it with ``monkeypatch``.
os.environ.setdefault("PI_DEMO_MODE", "fallback")
# The synthetic demo account is served only in tests (#1494).
os.environ.setdefault("PI_ALLOW_DEMO_ACCOUNT", "1")


@pytest.fixture(params=["memory", "sqlite"])
def paper_store_backend(request, monkeypatch, tmp_path):
    """Run a paper-store test module against both store implementations.

    The store contract tests build stores through the module-level names
    ``InMemoryAccountStore``, ``InMemoryPositionStore`` and
    ``InMemoryLedgerStore``. With the
    ``sqlite`` parameter those names build the durable SQLite stores (#2333)
    instead, each in its own file, so the same assertions prove both.
    """
    if request.param == "sqlite":
        # pylint: disable=import-outside-toplevel
        from openbb_portfolio_intel.paper.sqlite_stores import (
            SqliteAccountStore,
            SqliteLedgerStore,
            SqlitePositionStore,
        )

        counter = itertools.count()
        module = request.module
        for name, factory in (
            ("InMemoryAccountStore", SqliteAccountStore),
            ("InMemoryPositionStore", SqlitePositionStore),
            ("InMemoryLedgerStore", SqliteLedgerStore),
        ):
            if hasattr(module, name):
                monkeypatch.setattr(
                    module,
                    name,
                    lambda factory=factory: factory(
                        tmp_path / f"store-{next(counter)}.sqlite"
                    ),
                )
    return request.param


@pytest.fixture(autouse=True)
def _unselected_account_alias(monkeypatch):
    """Read ``account_id=NOT_WIRED*`` as "no account selected" (#1494).

    Before #1494 a made-up account id meant "not wired". Now an unknown id is
    a 403, and the not-wired answer is what a widget serves when the header
    has selected nothing and the demo account is off. The older contract
    tests keep their URLs; this maps the alias onto that state.
    """
    # pylint: disable=import-outside-toplevel
    import re

    from starlette.testclient import TestClient

    original = TestClient.request
    alias = re.compile(
        r"^/pi/(xray/|lookthrough/|concentration|risk/|events/calendar|news|alerts)"
        r".*account_id=NOT_WIRED\w*"
    )

    def request(self, method, url, *args, **kwargs):
        if alias.search(str(url)):
            url = re.sub(r"account_id=NOT_WIRED\w*", "account_id=demo", str(url))
            with monkeypatch.context() as scoped:
                scoped.delenv("PI_ALLOW_DEMO_ACCOUNT", raising=False)
                return original(self, method, url, *args, **kwargs)
        return original(self, method, url, *args, **kwargs)

    monkeypatch.setattr(TestClient, "request", request)


@pytest.fixture(autouse=True)
def _fresh_provider_cache():
    """Each test starts with an empty provider result cache (#1275)."""
    # pylint: disable=import-outside-toplevel
    from openbb_portfolio_intel.providers.retrofit import clear_provider_cache

    clear_provider_cache()
    yield
    clear_provider_cache()


@pytest.fixture(autouse=True)
def _isolated_prober_registry():
    """Snapshot and restore the provider-probe registry around every test.

    App lifespans register real HTTP probers into the module-level
    ``probe._PROBER_REGISTRY``; without this they leak into later tests, which
    then probe live tiers and become order-dependent.
    """
    # pylint: disable=import-outside-toplevel,protected-access
    from openbb_portfolio_intel.providers import probe

    saved = dict(probe._PROBER_REGISTRY)
    try:
        yield
    finally:
        probe._PROBER_REGISTRY.clear()
        probe._PROBER_REGISTRY.update(saved)


def pytest_collection_modifyitems(config, items):
    """Skip ``integration`` tests unless a ``-m`` expression selects them (#1522).

    The ``*_fmp_cached_live`` tests need a real fmp_cached and live FMP.
    A bare ``pytest`` run (no ``-m``) must stay a unit run, so they are
    skipped with a reason; run them with ``-m integration``.
    """
    if "integration" in (config.getoption("markexpr") or ""):
        return
    skip = pytest.mark.skip(
        reason="integration: needs live fmp_cached/FMP; run with -m integration"
    )
    here = Path(__file__).resolve().parent
    for item in items:
        if item.get_closest_marker("integration") and here in item.path.parents:
            item.add_marker(skip)
