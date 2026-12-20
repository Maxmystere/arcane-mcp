"""Arcane MCP server — entrypoint that registers the selected tools."""

from __future__ import annotations

import logging

from fastmcp import FastMCP

from arcane_mcp import toolsets, transport
from arcane_mcp.budget import install_response_budget
from arcane_mcp.client import check_api_key_config
from arcane_mcp.safety import ConfigurationError, confirm_mode, confirm_writes, registered_tools, serve_only
from arcane_mcp.secretfile import SecretError
from arcane_mcp.tools import (
    activities,
    containers,
    environments,
    images,
    networks,
    operations,
    ports,
    projects,
    registries,
    system,
    updater,
    volumes,
    vulnerabilities,
    webhooks,
)

logger = logging.getLogger(__name__)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

SERVER_NAME = "arcane-mcp"

TOOL_MODULES = (
    activities,
    containers,
    environments,
    images,
    networks,
    operations,
    ports,
    projects,
    registries,
    system,
    updater,
    volumes,
    vulnerabilities,
    webhooks,
)


def build_server() -> FastMCP:
    """A server with the tools the environment selects (``ARCANE_MCP_TOOLSET`` ...), configured as the real one.

    Fails closed before anything is registered: an unknown ``ARCANE_MCP_CONFIRM``
    value, an unknown tool set, an unknown name in the include / exclude lists,
    an unknown transport or ``ARCANE_MCP_TRANSPORT=http`` without a bearer token
    raises, so a typo cannot silently select a weaker mode, more tools or an
    open network service.
    """
    mode = confirm_mode()
    writes_asked = confirm_writes()  # ARCANE_MCP_CONFIRM_WRITES: an unreadable value or a mode other than elicit stops here
    try:
        check_api_key_config()  # a key file that is named but unreadable, or a key given twice
    except SecretError as exc:
        raise ConfigurationError(str(exc)) from None
    # stdio, or http with its bearer token and allowlist: an HTTP server without a token does not start.
    serving = transport.describe_transport()
    selection = toolsets.resolve(mode=mode)

    # GuardedFastMCP: any HTTP application built from this server is behind the token and the Host check.
    server: FastMCP = transport.GuardedFastMCP(SERVER_NAME)
    # From here on @tool(mcp) registers a selected tool and skips every other one.
    serve_only(server, selection.names)
    for module in TOOL_MODULES:
        module.register(server)

    registered = registered_tools(server)
    if registered != selection.names:  # a selected tool that no module registered: do not start with fewer tools than promised
        missing = ", ".join(sorted(selection.names - registered))
        raise ConfigurationError(f"Selected but not registered by any tool module: {missing}.")

    # Size budget for every tool result (ARCANE_MCP_MAX_RESPONSE_CHARS).  Tools
    # decorated with @handle_api_errors already apply it; the middleware covers
    # the rest, and bounds the text of every MCP error.
    install_response_budget(server)

    # stderr (logging's default stream): stdout belongs to the stdio transport.
    confirmation = f"{mode.value} (every write asks)" if writes_asked else mode.value
    logger.info("%s: %s; confirmation mode: %s; transport: %s", SERVER_NAME, selection.describe(), confirmation, serving)
    return server


mcp = build_server()


def main() -> None:
    """Run the MCP server: over stdio, or over Streamable HTTP when ``ARCANE_MCP_TRANSPORT=http``."""
    transport.run(mcp)


if __name__ == "__main__":
    main()
