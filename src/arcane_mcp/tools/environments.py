"""Environment (agent) management tools.

Arcane v3 calls these "agents": the collection moved from the v2 environments
path to ``/api/agents`` (upstream PR #4731), v3 serves no v2 alias, and 1.0.0 of
this server dropped v2 entirely.  Tool names keep the word "environment" for
public API stability; the docstrings say "agent" so a model knows what it is
actually listing.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_collection_path, agent_path, api_request, handle_api_errors, paginate_all
from ..safety import ToolClass, propose_operation


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_environments() -> Any:
        """List all environments (agents): the local agent plus every remote agent (every page)."""
        return await paginate_all(agent_collection_path())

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
