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

from ..client import LOCAL_ENV_ID, ToolFailure, agent_collection_path, agent_path, api_request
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
    async def create_environment(
        name: Annotated[str, Field(description="Display name of the new environment.")],
        enabled: Annotated[bool, Field(description="False creates it disabled.")] = True,
    ) -> Any:
        """Create a pending environment record; returns its id. The agent itself is connected from the Arcane UI (pairing)."""
        # The v3.1.1 body is ``Environment``: writable fields are ``name`` and ``enabled`` only.  Arcane assigns
        # the ``agent://`` URL and issues the access token during pairing — a client supplies neither.
        return await api_request("POST", agent_collection_path(), json={"name": name, "enabled": enabled})

    @tool(mcp)
    async def update_environment(
        env_id: Annotated[str, Field(description="Environment id from list_environments.")],
        name: Annotated[str | None, Field(description="New display name.")] = None,
        enabled: Annotated[
            bool | None,
            Field(description="False disables a remote environment: Arcane stops managing that host until it is enabled again."),
        ] = None,
    ) -> Any:
        """Rename an environment or enable / disable it."""
        endpoint = agent_path(env_id)  # a bad id is refused before anything else
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if enabled is not None:
            if env_id == LOCAL_ENV_ID:
                # Arcane drops ``enabled`` for the local host without saying so (handler.go, UpdateEnvironment).
                raise ToolFailure(
                    f'The local environment ("{LOCAL_ENV_ID}") cannot be enabled or disabled. Nothing was sent.',
                    hint="Only remote environments have this switch.",
                )
            payload["enabled"] = enabled
        if not payload:
            raise ValueError("Nothing to update: give at least one of name, enabled. Nothing was sent.")
        return await api_request("PATCH", endpoint, json=payload)

    @tool(mcp)
    async def remove_environment(env_id: str) -> Any:
        """Remove an environment (agent) from Arcane; its Docker host is not touched. Asks for confirmation."""
        return await propose_operation(
            action="remove_environment",
            target=env_id,
            endpoint=agent_path(env_id),
            method="DELETE",
            env_id=env_id,
            warning=f"Destructive: removes environment {env_id} from Arcane. Its containers keep running, but Arcane (and this "
            "server) can no longer manage that host until it is registered again.",
        )
