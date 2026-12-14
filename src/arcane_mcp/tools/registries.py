"""Container registry management tools.

Registries are **global** in Arcane v3: they live at ``/api/registries``, outside
the per-agent namespace, so these routes carry no ``env_id`` and are built with
:func:`api_path` rather than :func:`agent_path`. ``env_id`` stays in the
tool signatures for API compatibility but no longer affects the URL.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import api_path, api_request, handle_api_errors, paginate_all
from ..safety import propose_operation


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_registries(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List all container registries (global; paginated)."""
        return await paginate_all(api_path("registries"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def create_registry(
        name: str, url: str, username: str = "", password: str = "", env_id: str = "0", agent_token: str | None = None
    ) -> Any:
        """Create a new container registry.

        ``name`` is sent as the registry's ``description`` and ``password`` as its
        ``token`` — those are the v3 ``ContainerRegistry`` field names (it has no
        ``name`` or ``password``).
        """
        payload: dict[str, Any] = {"url": url}
        if name:
            payload["description"] = name
        if username:
            payload["username"] = username
        if password:
            payload["token"] = password
        return await api_request("POST", api_path("registries"), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_registry(registry_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get a container registry by ID."""
        return await api_request("GET", api_path("registries", registry_id), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def update_registry(
        registry_id: str,
        name: str | None = None,
        url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Update a container registry (v3 uses ``PATCH``).

        ``name`` maps to ``description`` and ``password`` to ``token``.
        """
        payload: dict[str, Any] = {}
        if name is not None:
            payload["description"] = name
        if url is not None:
            payload["url"] = url
        if username is not None:
            payload["username"] = username
        if password is not None:
            payload["token"] = password
        if not payload:
            return {"warning": "No update payload provided."}
        return await api_request("PATCH", api_path("registries", registry_id), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def delete_registry(registry_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Delete a container registry. Requires confirmation via confirmation_token."""
        return await propose_operation(
            action="delete_registry",
            target=registry_id,
            endpoint=api_path("registries", registry_id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def test_registry(registry_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Test connectivity to a container registry."""
        return await api_request(
            "POST",
            api_path("registries", registry_id),
            params={"action": "test"},
            agent_token=agent_token,
        )
