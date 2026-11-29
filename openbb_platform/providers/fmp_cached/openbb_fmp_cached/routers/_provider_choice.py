"""Which provider a request will use when it names none (#1306).

The route validators accept different argument sets per provider (``fmp`` is
strict, ``fmp_cached`` takes extras). A request without ``provider`` must be
validated like the provider the command will actually run with, or an
argument the default provider ignores would pass silently.

Resolution mirrors the command runner: the user's configured default provider
for the command, else the first provider of the route. When neither can be
found the strict ``fmp`` set applies.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

STRICT_PROVIDER = "fmp"
_NOT_PROVIDERS = {"openbb", "standard"}


def route_providers(model: str) -> list[str]:
    """Return the providers serving ``model`` in registration order."""
    # pylint: disable-next=import-outside-toplevel
    from openbb_core.app.provider_interface import ProviderInterface

    entry = ProviderInterface().map.get(model) or {}
    return [name for name in entry if name not in _NOT_PROVIDERS]


def _configured_default(path: str) -> str | None:
    """Return the user's default provider for the command at ``path``, if any."""
    try:
        # pylint: disable-next=import-outside-toplevel
        from openbb_core.app.service.user_service import UserService

        commands = UserService().default_user_settings.defaults.commands
        key = path.strip("/").removeprefix("api/v1/").replace("/", ".")
        value: Any = (commands.get(key) or {}).get("provider")
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        logger.debug("default provider lookup failed (%s)", type(exc).__name__)
        return None
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    return value if isinstance(value, str) else None


def effective_provider(request: Any, model: str) -> str:
    """Return the provider ``request`` will run with."""
    given = request.query_params.get("provider")
    if given:
        return str(given)
    providers = route_providers(model)
    configured = _configured_default(request.url.path)
    if configured and configured in providers:
        return configured
    return providers[0] if providers else STRICT_PROVIDER
