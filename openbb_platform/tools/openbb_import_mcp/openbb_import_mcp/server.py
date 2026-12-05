"""``openbb-import-mcp``: stdio MCP server for the import wizard (#1520).

Tool errors carry a fixed message per exception class ("authentication
failed", "import service unavailable", "validation failed", "import request
failed"). Gateway-supplied text is never passed to the model; only literal
reasons raised locally (``LocalReason``) are shown.
"""

from __future__ import annotations

import functools
import logging
import sys
from collections.abc import Callable
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from openbb_import_client.client import (
    AuthError,
    ImportClientError,
    UnavailableError,
    ValidationError,
)

from .tools import ImportTools, LocalReason

LOG = logging.getLogger("openbb_import_mcp")

INSTRUCTIONS = (
    "Drive the OpenBB document import wizard. Results carry counts, hashes, "
    "statuses, reasons and masked labels only, never row contents. Flow: "
    "import_upload -> import_preview_summary -> import_accept (the only "
    "state-changing tool; it needs a preview that passed validation)."
)


def _fixed_message(exc: ImportClientError) -> str:
    """Return a constant message for the exception class (never ``str(exc)``)."""
    if isinstance(exc, AuthError):
        return "authentication failed"
    if isinstance(exc, UnavailableError):
        return "import service unavailable"
    if isinstance(exc, ValidationError):
        return "validation failed"
    return "import request failed"


def _guard(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Turn failures into clean tool errors (no paths, tokens or tracebacks).

    The message depends only on the exception class: gateway-supplied text is
    never forwarded to the model. The sole exception is ``LocalReason``, whose
    literal text is written by this package (e.g. "upload not previewed").
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except LocalReason as exc:
            raise ToolError(str(exc)) from None
        except ImportClientError as exc:
            raise ToolError(_fixed_message(exc)) from None
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
            LOG.error("tool %s failed (%s)", fn.__name__, type(exc).__name__)
            raise ToolError("internal error in the import MCP server") from None

    return wrapper


def build_server(tools: ImportTools | None = None) -> FastMCP:
    """Register the seven import tools on a FastMCP server."""
    impl = tools or ImportTools()
    server = FastMCP("openbb-import", instructions=INSTRUCTIONS, log_level="WARNING")

    @server.tool()
    @_guard
    def import_sources() -> dict[str, Any]:
        """List the supported ``source`` values for import_upload."""
        return impl.sources()

    @server.tool()
    @_guard
    def import_upload(path: str, source: str) -> dict[str, Any]:
        """Upload a local file from an allowed folder; returns its summary."""
        return impl.upload(path, source)

    @server.tool()
    @_guard
    def import_status(upload_id: str | None = None) -> dict[str, Any]:
        """Summary of one upload, or the list of uploads (masked accounts)."""
        return impl.status(upload_id)

    @server.tool()
    @_guard
    def import_preview_summary(upload_id: str) -> dict[str, Any]:
        """Show counts, file hash, validation reasons and masked labels for an upload."""
        return impl.preview_summary(upload_id)

    @server.tool()
    @_guard
    def import_accept(upload_id: str) -> dict[str, Any]:
        """Accept an upload whose preview passed validation (changes state)."""
        return impl.accept(upload_id)

    @server.tool()
    @_guard
    def import_templates() -> dict[str, Any]:
        """List owner-input templates (use source template:<kind>)."""
        return impl.templates()

    @server.tool()
    @_guard
    def import_receipts() -> dict[str, Any]:
        """Receipts of accepted uploads (counts and hash prefixes)."""
        return impl.receipts()

    return server


def main() -> None:
    """Run the server over stdio. Logs go to stderr at WARNING, no secrets."""
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    logging.getLogger("openbb_import_client").setLevel(logging.WARNING)
    build_server().run("stdio")


if __name__ == "__main__":
    main()
