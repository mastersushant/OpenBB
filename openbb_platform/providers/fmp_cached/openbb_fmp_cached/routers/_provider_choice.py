"""Which provider a request will use when it names none (#1306).

The route validators accept different argument sets per provider (``fmp`` is
strict, ``fmp_cached`` takes extras). A request without ``provider`` is validated
like the provider the route would then use: the first provider of the route
(``fmp`` for shared models, ``fmp_cached`` for cached-only ones). REST already
requires ``provider`` on multi-provider routes, so this only decides single-
provider routes. When the route's providers cannot be found the strict ``fmp``
set applies. No per-request settings file is read.
"""

from __future__ import annotations

from typing import Any

STRICT_PROVIDER = "fmp"
_NOT_PROVIDERS = {"openbb", "standard"}


def route_providers(model: str) -> list[str]:
    """Return the providers serving ``model`` in registration order."""
    # pylint: disable-next=import-outside-toplevel
    from openbb_core.app.provider_interface import ProviderInterface

    entry = ProviderInterface().map.get(model) or {}
    return [name for name in entry if name not in _NOT_PROVIDERS]


def effective_provider(request: Any, model: str) -> str:
    """Return the provider ``request`` will run with."""
    given = request.query_params.get("provider")
    if given:
        return str(given)
    providers = route_providers(model)
    return providers[0] if providers else STRICT_PROVIDER
