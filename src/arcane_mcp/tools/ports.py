"""Port mapping tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, handle_api_errors, paginate_all


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_ports(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List all port mappings for the given environment (paginated)."""
        return await paginate_all(agent_path(env_id, "ports"), agent_token=agent_token)
