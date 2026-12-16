"""Network management tools."""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors
from ..listing import DEFAULT_LIMIT, fetch_list, pick, short_id
from ..safety import propose_operation

_FILTERS_HINT = "Filters: search, in_use, label."


def _network_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``NetworkSummary``: short id, name, driver, scope, inUse (isDefault only when true)."""
    out: dict[str, Any] = {}
    if item.get("id"):
        out["id"] = short_id(item["id"])
    out.update(pick(item, "name", "driver", "scope", "inUse"))
    if item.get("isDefault") is True:
        out["isDefault"] = True
    return out


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_networks(
        env_id: str = "0",
        search: str | None = None,
        in_use: bool | None = None,
        label: str | None = None,
        sort: str | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List Docker networks (compact: short id, name, driver, scope, inUse; isDefault only when true).

        The `id` of an item can be passed as `network_id` to the other network
        tools. `counts` gives in-use/unused totals for the environment (not
        affected by the filters).

        Filters (all optional, combined with AND, applied by Arcane):
        - search: substring of the network name, driver or scope. Use it when
          you know part of a name.
        - in_use: true = networks with a container attached plus Docker's
          default networks (bridge, host, none); false = unused, non-default
          networks, i.e. what prune_networks would remove.
        - label: "key" or "key=value". For the networks of one Compose project
          use label="com.docker.compose.project=<project name>".
        - sort / order: name, driver, scope, created, inUse, subnet or gateway,
          and asc/desc.

        Returns at most `limit` items (default 50) starting at offset `start`,
        with `total`, `has_more` (and `next_start` when there is more).
        detail=True returns Arcane's full records (IPAM config, labels,
        options); prefer inspect_network for one network.
        """
        return await fetch_list(
            agent_path(env_id, "networks"),
            params={"search": search, "inUse": in_use, "label": label, "sort": sort, "order": order},
            limit=limit,
            start=start,
            compact=_network_summary,
            detail=detail,
            extra_keys=("counts",),
            filters_hint=_FILTERS_HINT,
            agent_token=agent_token,
        )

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
    async def connect_container_to_network(network_id: str, container: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Connect a container to a network.

        `container` is the container name or ID (full or 12-character short ID from list_containers).
        """
        payload = {"containerId": container}
        return await api_request(
            "POST", agent_path(env_id, "networks", network_id), params={"action": "connect"}, json=payload, agent_token=agent_token
        )

    @mcp.tool()
    @handle_api_errors
    async def disconnect_container_from_network(
        network_id: str,
        container: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Disconnect a container from a network.

        `container` is the container name or ID (full or 12-character short ID from list_containers).
        """
        payload = {"containerId": container, "force": False}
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
