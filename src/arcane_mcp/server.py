"""Arcane MCP server — entrypoint that registers all tools."""

from __future__ import annotations

import logging

from fastmcp import FastMCP

from arcane_mcp.budget import install_response_budget
from arcane_mcp.safety import confirm_mode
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

# Fail closed before anything is registered: an unknown ARCANE_MCP_CONFIRM value
# raises here, so a typo cannot silently select a weaker confirmation mode.
CONFIRM_MODE = confirm_mode()

mcp = FastMCP("opencode-arcane-mcp")

# Register all tool sets with the MCP server
activities.register(mcp)
containers.register(mcp)
environments.register(mcp)
images.register(mcp)
networks.register(mcp)
operations.register(mcp)
ports.register(mcp)
projects.register(mcp)
registries.register(mcp)
system.register(mcp)
updater.register(mcp)
volumes.register(mcp)
vulnerabilities.register(mcp)
webhooks.register(mcp)

# Size budget for every tool result (ARCANE_MCP_MAX_RESPONSE_CHARS).  Tools
# decorated with @handle_api_errors already apply it; the middleware covers
# the rest, and bounds the text of every MCP error.
install_response_budget(mcp)

logger.info("Registered 14 tool modules; confirmation mode: %s", CONFIRM_MODE.value)


def main() -> None:
    """Run the MCP server over stdio transport."""
    mcp.run()


if __name__ == "__main__":
    main()
