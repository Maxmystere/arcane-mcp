"""Network management tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, paginate_all
from ..safety import propose_operation


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_networks(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List all networks in the given environment."""
        # TODO(phase 5/6): agent_token not forwarded
        return await paginate_all(agent_path(env_id, "networks"))

    @mcp.tool()
    @handle_api_errors
    async def create_network(name: str, driver: str = "bridge", env_id: str = "0", agent_token: str | None = None) -> Any:
        """Create a new network in the given environment."""
        payload = {"name": name, "driver": driver}
        return await api_request("POST", agent_path(env_id, "networks"), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def inspect_network(network_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Inspect a specific network."""
        return await api_request("GET", agent_path(env_id, "networks", network_id), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def remove_network(network_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Remove a network. Destructive; requires confirmation token."""
        return await propose_operation(
            action="remove_network",
            target=f"network:{network_id}",
            endpoint=agent_path(env_id, "networks", network_id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def connect_container_to_network(network_id: str, container_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Connect a container to a network."""
        payload = {"containerId": container_id}
        return await api_request(
            "POST", agent_path(env_id, "networks", network_id), params={"action": "connect"}, json=payload, agent_token=agent_token
        )

    @mcp.tool()
    @handle_api_errors
    async def disconnect_container_from_network(
        network_id: str,
        container_id: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Disconnect a container from a network."""
        payload = {"containerId": container_id, "force": False}
        return await api_request(
            "POST", agent_path(env_id, "networks", network_id), params={"action": "disconnect"}, json=payload, agent_token=agent_token
        )

    @mcp.tool()
    @handle_api_errors
    async def prune_networks(env_id: str = "0", agent_token: str | None = None, dry_run: bool = True) -> Any:
        """Prune unused Docker networks. Destructive; use dry_run=False and confirm to execute."""
        if dry_run:
            return {
                "dry_run": True,
                "warning": "Dry-run. Set dry_run=False and confirm to execute.",
                "action": "prune_networks",
                "target": "all",
            }
        return await propose_operation(
            action="prune_networks",
            target="all",
            endpoint=agent_path(env_id, "networks", "prune"),
            method="POST",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_network_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get network counts for the given environment."""
        return await api_request("GET", agent_path(env_id, "networks", "counts"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_network_topology(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get network topology for the given environment."""
        return await api_request("GET", agent_path(env_id, "networks", "topology"), agent_token=agent_token)
