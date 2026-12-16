"""Container registry management tools.

Registries are **global** in Arcane v3: they live at ``/api/registries``, outside
the per-agent namespace, so these routes carry no ``env_id`` and are built with
:func:`api_path` rather than :func:`agent_path`. ``env_id`` stays in the
tool signatures for API compatibility but no longer affects the URL.
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from ..client import api_path, api_request, handle_api_errors
from ..listing import DEFAULT_LIMIT, clip, fetch_list, pick
from ..safety import propose_operation

#: ``ContainerRegistry`` fields that hold a credential.  ``token`` and
#: ``awsSecretAccessKey`` are write-only in the v3.1.1 schema and ``ecrToken``
#: exists only on the database model, so Arcane should never send them — a
#: list result drops them anyway, in compact and in detail form.
_CREDENTIAL_FIELDS = frozenset({"token", "awsSecretAccessKey", "ecrToken", "password"})


def _registry_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``ContainerRegistry``: what identifies a registry, never a credential."""
    out = pick(item, "id", "url", "username", "registryType", "enabled")
    if item.get("description"):
        out["description"] = clip(item["description"], 100)
    return out


def _registry_detail(item: dict[str, Any]) -> dict[str, Any]:
    """The full record minus credential fields."""
    return {key: value for key, value in item.items() if key not in _CREDENTIAL_FIELDS}


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_registries(
        env_id: str = "0",
        search: str | None = None,
        sort: Literal["url", "username", "description", "registryType", "enabled", "insecure", "createdAt", "updatedAt"] | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the configured container registries (compact: id, url, username, registryType, enabled, description).

        Registries are global: env_id is accepted but not used. Credentials (token,
        AWS secret key) are never part of the result, also with detail=True.

        Filters (optional):
        - search: substring of the registry URL, username or description - use it to find one
          registry ("ghcr.io") and get the id that get_registry / test_registry / update_registry need.
        - sort / order: column and asc/desc.

        Returns at most `limit` items (default 50) from offset `start`, with total and has_more
        (next_start when there is more). detail=True adds host, namespace, repositoryNames,
        insecure, AWS region / access key ID and timestamps.
        """
        return await fetch_list(
            api_path("registries"),
            params={"search": search, "sort": sort, "order": order},
            limit=limit,
            start=start,
            # Not fetch_list's own detail switch: full records are filtered too.
            compact=_registry_detail if detail else _registry_summary,
            filters_hint="Filters: search.",
            agent_token=agent_token,
        )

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
