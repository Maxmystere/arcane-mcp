"""Port mapping tools."""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from ..client import agent_path, handle_api_errors
from ..listing import DEFAULT_LIMIT, fetch_list, pick, short_id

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
        search: str | None = None,
        sort: str | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List container port mappings (compact: hostPort, hostIp, containerPort, protocol, isPublished, containerName, containerId).

        One item per port of each container: isPublished true means the port is
        bound on the host (hostPort / hostIp), false means it is only exposed
        inside Docker networks. Use it to find which container holds a host
        port or to check for a free one. `containerName` or `containerId` can
        be passed as `container` to the container tools.

        Filters (optional, applied by Arcane):
        - search: substring of the container name, host IP, host port,
          container port or protocol, e.g. search="8080" to see who uses port
          8080 or search="radarr" for one container's ports. There is no
          separate container or protocol filter.
        - sort / order: hostPort, containerPort, protocol, containerName,
          hostIp or isPublished, and asc/desc.

        Returns at most `limit` items (default 50) starting at offset `start`,
        with `total`, `has_more` (and `next_start` when there is more).
        detail=True returns Arcane's full records.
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
