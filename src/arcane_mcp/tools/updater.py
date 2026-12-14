"""Updater management tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors
from ..safety import propose_operation


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def run_updater(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Run the updater to apply pending container updates. Requires confirmation via confirmation_token."""
        return await propose_operation(
            action="run_updater",
            target=env_id,
            endpoint=agent_path(env_id, "updater", "run"),
            method="POST",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_updater_status(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the current updater status."""
        return await api_request("GET", agent_path(env_id, "updater", "status"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_updater_history(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get updater operation history."""
        return await api_request("GET", agent_path(env_id, "updater", "history"), agent_token=agent_token)
