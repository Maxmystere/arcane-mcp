"""Environment (agent) management tools.

Arcane v3 calls these "agents": the collection moved from the v2 environments
path to ``/api/agents`` (upstream PR #4731), v3 serves no v2 alias, and 1.0.0 of
this server dropped v2 entirely.  Tool names keep the word "environment" for
public API stability; the docstrings say "agent" so a model knows what it is
actually listing.
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from ..client import agent_collection_path, agent_path, api_request, handle_api_errors
from ..listing import DEFAULT_LIMIT, fetch_list, pick
from ..safety import ToolClass, propose_operation


def _environment_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact environment: the id every other tool takes as env_id, and whether it is reachable."""
    return pick(item, "id", "name", "apiUrl", "status", "enabled", "connected", "agentTransport", "lastSeen")


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_environments(
        search: str | None = None,
        environment_type: str | None = None,
        sort: str | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
    ) -> Any:
        """List environments (agents) (compact: id, name, apiUrl, status, enabled, connected).

        An environment is one Docker host Arcane manages: the local one
        (id "0") plus every remote agent. The `id` is what the other tools
        take as env_id. Use this to find a host's id by name or to see which
        hosts are offline.

        Filters (all optional, combined with AND, applied by Arcane):
        - search: substring of the name or API URL.
        - environment_type: how the environment is connected: http, agent,
          websocket or grpc; comma-separated for several.
        - sort / order: column (name, apiUrl, status, enabled) and asc/desc.

        Paging: returns at most `limit` items (default 50) starting at `start`,
        with total, returned, has_more (and next_start when there is more).
        detail=True returns the full records (agent host info, tunnel
        statistics, mTLS certificate details) — prefer get_environment for one.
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

    @mcp.tool()
    @handle_api_errors
    async def get_environment(env_id: str) -> Any:
        """Get details of one environment (agent) by ID."""
        result = await api_request("GET", agent_path(env_id))
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    @handle_api_errors
    async def create_environment(name: str, api_url: str, agent_token: str) -> Any:
        """Register a new remote agent environment."""
        # ``agent_token`` is the new agent's access token (a body field), not the
        # X-Arcane-Agent-Token request header, so it is not passed to api_request.
        payload = {"name": name, "apiUrl": api_url, "accessToken": agent_token}
        return await api_request("POST", agent_collection_path(), json=payload)

    @mcp.tool()
    @handle_api_errors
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

    @mcp.tool()
    @handle_api_errors
    async def remove_environment(env_id: str) -> Any:
        """Remove an environment (agent). Requires confirmation via confirmation_token."""
        return await propose_operation(
            action="remove_environment",
            target=env_id,
            endpoint=agent_path(env_id),
            method="DELETE",
            env_id=env_id,
            agent_token=None,
        )
