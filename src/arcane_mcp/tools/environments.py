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
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick
from ..safety import masked_result, preview_wanted, propose_operation, tool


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
        """Change an environment's name, API URL or access token. Asks for confirmation."""
        endpoint = agent_path(env_id)  # a bad id is refused before anything else
        payload: dict[str, Any] = {}
        changes: list[str] = []
        if name is not None:
            payload["name"] = name
            changes.append(f"renames it to '{clip(name, 80)}'")
        if api_url is not None:
            payload["apiUrl"] = api_url
            changes.append(f"points it at {clip(api_url, 120)} (every later request for this environment goes to that host)")
        if agent_token is not None:
            # Body field (the agent's access token), not the request header.
            payload["accessToken"] = agent_token
            changes.append("REPLACES its stored access token (the current one cannot be read back)")
        if not payload:
            raise ValueError("Nothing to update: give at least one of name, api_url, agent_token. Nothing was sent.")
        extra: dict[str, Any] = {}
        if preview_wanted():  # also the existence check: an unknown id is this request's 404
            current = nested(await api_request("GET", endpoint), "data")
            if isinstance(current, dict):
                extra["environment"] = _environment_summary(current)
        # Gated although it deletes nothing: one call repoints the environment to another host or overwrites
        # a token the API never returns again — neither can be undone through this server.
        return await propose_operation(
            action="update_environment",
            target=env_id,
            endpoint=endpoint,
            method="PATCH",
            body=payload,
            env_id=env_id,
            agent_token=None,
            warning=f"Changes environment {clip(env_id, 80)}: {'; '.join(changes)}.",
            extra=extra,
        )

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
