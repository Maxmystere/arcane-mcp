"""Port mapping tools."""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, handle_api_errors
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, fetch_list, pick, short_id

_FILTERS_HINT = "Filter: search (container name, host IP, port number or protocol)."


def _port_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``PortMapping``: host port/IP, container port, protocol, container name and short id."""
    out = pick(item, "hostPort", "hostIp", "containerPort", "protocol", "isPublished", "containerName")
    if out.get("hostPort") == 0:
        # Arcane reports 0 for a port that is exposed but not bound on the host.
        del out["hostPort"]
    if item.get("containerId"):
        out["containerId"] = short_id(item["containerId"])
    return out


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_ports(
        env_id: str = "0",
        search: Annotated[
            str | None, Field(description='Substring of the container name, host IP, port number or protocol, e.g. "8080".')
        ] = None,
        sort: Annotated[str | None, Field(description="hostPort, containerPort, protocol, containerName, hostIp or isPublished.")] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List container ports, one item per port; isPublished false means reachable only inside Docker networks.

        Compact items: hostPort, hostIp, containerPort, protocol, isPublished, containerName, containerId.
        """
        return await fetch_list(
            agent_path(env_id, "ports"),
            params={"search": search, "sort": sort, "order": order},
            limit=limit,
            start=start,
            compact=_port_summary,
            detail=detail,
            filters_hint=_FILTERS_HINT,
            agent_token=agent_token,
        )
