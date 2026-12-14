"""Activity and event tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_path, api_request, handle_api_errors, paginate_all
from ..safety import propose_operation


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_activities(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List current and recent background activities for an environment."""
        # v3 pages collections at 20 by default.
        return await paginate_all(agent_path(env_id, "activities"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_activity(activity_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get a specific background activity."""
        return await api_request("GET", agent_path(env_id, "activities", activity_id), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def cancel_activity(activity_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Cancel a running background activity."""
        return await api_request(
            "POST",
            agent_path(env_id, "activities", activity_id),
            params={"action": "cancel"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def clear_activity_history(env_id: str = "0", agent_token: str | None = None, dry_run: bool = True) -> Any:
        """Clear activity history for an environment. Requires confirmation via confirmation_token."""
        if dry_run:
            return {
                "warning": "Dry-run: would clear activity history. Set dry_run=False and call confirm_operation(token=...) to proceed.",
                "target": env_id,
                "action": "clear_activity_history",
            }
        return await propose_operation(
            action="clear_activity_history",
            target=env_id,
            endpoint=agent_path(env_id, "activities", "history"),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def list_events(agent_token: str | None = None) -> Any:
        """List system events (paginated, across all environments)."""
        return await paginate_all(api_path("events"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_environment_events(environment_id: str, agent_token: str | None = None) -> Any:
        """Get events for a specific environment."""
        # v3 renamed the per-environment event route: /api/events/environment/{id}
        # became /api/events/agent/{environmentId}.
        return await paginate_all(api_path("events", "agent", environment_id), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def delete_event(event_id: str, agent_token: str | None = None) -> Any:
        """Delete a system event. Requires confirmation via confirmation_token."""
        return await propose_operation(
            action="delete_event",
            target=event_id,
            endpoint=api_path("events", event_id),
            method="DELETE",
            env_id=None,
            agent_token=agent_token,
        )
