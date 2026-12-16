"""Environment (agent) management tools.

Arcane v3 calls these "agents": the collection moved from the v2 environments
path to ``/api/agents`` (upstream PR #4731), v3 serves no v2 alias, and 1.0.0 of
this server dropped v2 entirely.  Tool names keep the word "environment" for
public API stability; the docstrings say "agent" so a model knows what it is
actually listing.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_collection_path, agent_path, api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, fetch_list, pick
from ..safety import masked_result, propose_operation, tool


def _environment_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact environment: the id every other tool takes as env_id, and whether it is reachable."""
    return pick(item, "id", "name", "apiUrl", "status", "enabled", "connected", "agentTransport", "lastSeen")


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def list_environments(
        search: Annotated[str | None, Field(description="Substring of the name or API URL.")] = None,
        environment_type: Annotated[
            str | None, Field(description="Connection type: http, agent, websocket or grpc; comma-separated.")
        ] = None,
        sort: Annotated[str | None, Field(description="name, apiUrl, status or enabled.")] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
    ) -> Any:
        """List the Docker hosts Arcane manages (compact: id, name, apiUrl, status, enabled, connected, agentTransport, lastSeen).

        An item's id is the `env_id` of the other tools; "0" is the local host.
        """
        return await fetch_list(
            agent_collection_path(),
            params={"search": search, "type": environment_type, "sort": sort, "order": order},
            limit=limit,
            start=start,
            compact=_environment_summary,
            detail=detail,
            filters_hint="Filters: search, environment_type.",
        )

    @tool(mcp)
    async def get_environment(env_id: str) -> Any:
        """Get details of one environment (agent) by ID. Secret-looking values are redacted."""
        return masked_result(await api_request("GET", agent_path(env_id)))

    @tool(mcp)
    async def create_environment(name: str, api_url: str, agent_token: str) -> Any:
        """Register a new remote agent environment."""
        # ``agent_token`` is the new agent's access token (a body field), not the
        # X-Arcane-Agent-Token request header, so it is not passed to api_request.
        payload = {"name": name, "apiUrl": api_url, "accessToken": agent_token}
        return await api_request("POST", agent_collection_path(), json=payload)

    @tool(mcp)
    async def update_environment(env_id: str, name: str | None = None, api_url: str | None = None, agent_token: str | None = None) -> Any:
        """Update agent settings (name, API URL, or access token). v3 uses PATCH."""
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if api_url is not None:
            payload["apiUrl"] = api_url
        if agent_token is not None:
            # Body field (the agent's access token), not the request header.
            payload["accessToken"] = agent_token
        return await api_request("PATCH", agent_path(env_id), json=payload)

    @tool(mcp)
    async def remove_environment(env_id: str) -> Any:
        """Remove an environment (agent) from Arcane; its Docker host is not touched. Asks for confirmation."""
        return await propose_operation(
            action="remove_environment",
            target=env_id,
            endpoint=agent_path(env_id),
            method="DELETE",
            env_id=env_id,
            agent_token=None,
            warning=f"Destructive: removes environment {env_id} from Arcane. Its containers keep running, but Arcane (and this "
            "server) can no longer manage that host until it is registered again.",
        )
