"""Shared fixtures for the Portfolio Intelligence unit tests."""

import itertools
import os

import pytest

# Demo mode (#1269, plan Step 6.3): the unit suite exercises the labelled
# stub fallback with the provider tiers cleared, so it selects ``fallback``
# (also the backend default) explicitly; tests that need ``off`` or ``only``
# set it with ``monkeypatch``.
os.environ.setdefault("PI_DEMO_MODE", "fallback")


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
