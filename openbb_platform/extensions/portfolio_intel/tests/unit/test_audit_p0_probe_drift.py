"""gh-187: audit probes must only call commands/providers that are registered.

A strict stand-in for ``obb`` rejects any command path that is not a registered
router route, any provider the command does not list, and any keyword the
command's query model does not declare. No network or database is touched.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[5] / "scripts" / "audit_p0_data_runtime.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("audit_p0_data_runtime", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _StrictObb:
    """Attribute chain resolves only to registered commands."""

    def __init__(self, path: str = "") -> None:
        self._path = path

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return _StrictObb(f"{self._path}/{name}")

    def __call__(self, **kwargs):
        # pylint: disable=import-outside-toplevel
        from openbb_core.app.provider_interface import ProviderInterface
        from openbb_core.app.router import CommandMap

        cmap = CommandMap()
        coverage = cmap.command_coverage
        if self._path not in coverage:
            raise AttributeError(f"unregistered command {self._path}")
        provider = kwargs.pop("provider", None)
        if provider not in coverage[self._path]:
            raise ValueError(f"provider {provider!r} rejected for {self._path}")
        model = cmap.commands_model[self._path]
        pmap = ProviderInterface().map[model]
        allowed = set(pmap["openbb"]["QueryParams"]["fields"]) | set(
            pmap[provider]["QueryParams"]["fields"]
        )
        unknown = set(kwargs) - allowed
        if unknown:
            raise ValueError(f"unknown params {sorted(unknown)} for {self._path}")
        return SimpleNamespace(results=[object()])


def test_strict_obb_rejects_the_pre_fix_senate_call() -> None:
    """Guard: the stand-in really rejects the removed endpoint."""
    with pytest.raises(AttributeError):
        _StrictObb().regulators.sec.senate_trades(symbol="AAPL")


def test_strict_obb_rejects_unknown_provider() -> None:
    """Guard: the stand-in rejects a provider the command does not list."""
    with pytest.raises(ValueError):
        _StrictObb().equity.ownership.government_trades(
            symbol="AAPL", provider="not_a_provider"
        )


def test_senate_probe_uses_registered_command_and_provider() -> None:
    """#523 probe resolves against the current router and fmp_cached map."""
    mod = _load_script()
    rows = mod._probe_523_senate(_StrictObb())  # pylint: disable=protected-access
    assert [r.status for r in rows] == ["OK"], rows
    assert rows[0].endpoint == "obb.equity.ownership.government_trades"
