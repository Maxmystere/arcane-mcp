"""Container registry management tools.

Registries are **global** in Arcane v3: they live at ``/api/registries``, outside
the per-agent namespace, so these routes carry no ``env_id`` and are built with
:func:`api_path` rather than :func:`agent_path`. ``env_id`` stays in the
tool signatures for API compatibility but no longer affects the URL.

Credentials: ``create_registry`` / ``update_registry`` have to take the
registry password as an argument (there is no other way to set it), but no
result of this module carries one — every record passes
:func:`_registry_detail` (credential fields dropped, the rest masked with the
shared :func:`arcane_mcp.audit.mask_secrets`; ``awsAccessKeyId`` stays, it
identifies the account).  The audit entry of a create /
update is written by ``@tool(mcp)`` from a redacted summary of the arguments.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..audit import mask_secrets
from ..client import api_path, api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick
from ..safety import preview_wanted, propose_operation, tool, unmasked

#: ``ContainerRegistry`` fields that hold a credential.  ``token`` and
#: ``awsSecretAccessKey`` are write-only in the v3.1.1 schema and ``ecrToken``
#: exists only on the database model, so Arcane should never send them — a
#: list result drops them anyway, in compact and in detail form.
_CREDENTIAL_FIELDS = frozenset({"token", "awsSecretAccessKey", "ecrToken", "password"})
#: Fields whose name looks secret to the shared mask but that only identify an account.
_IDENTIFIER_FIELDS = frozenset({"awsAccessKeyId"})


def _registry_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``ContainerRegistry``: what identifies a registry, never a credential."""
    out = pick(item, "id", "url", "username", "registryType", "enabled")
    if item.get("description"):
        out["description"] = clip(item["description"], 100)
    return out


def _registry_detail(item: dict[str, Any]) -> dict[str, Any]:
    """The full record minus credential fields; whatever else looks secret is masked.

    The mask (same name list as the audit log) catches what the field list
    cannot know: a credential field of a later Arcane version, and a
    ``user:password@`` part in the URL.
    """
    kept = {key: value for key, value in item.items() if key not in _CREDENTIAL_FIELDS}
    masked, _ = mask_secrets({key: value for key, value in kept.items() if key not in _IDENTIFIER_FIELDS})
    return {key: value if key in _IDENTIFIER_FIELDS else masked[key] for key, value in kept.items()}


def _without_credentials(body: Any) -> Any:
    """An API answer about one registry (``{"success", "data": {record}}``) with the record filtered.

    Marked :func:`arcane_mcp.safety.unmasked`: the record was filtered field by
    field here, and the general mask would also hide ``awsAccessKeyId``.
    """
    if not isinstance(body, dict):
        return body
    record = body.get("data")
    if isinstance(record, dict):
        return unmasked({**body, "data": _registry_detail(record)})
    return unmasked(_registry_detail(body))


RegistryId = Annotated[str, Field(description="The registry's id, as list_registries shows it.")]
Password = Annotated[
    str, Field(description="Password or access token for the registry. It is stored by Arcane and never returned or logged.")
]


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def list_registries(
        env_id: str = "0",
        search: Annotated[str | None, Field(description='Substring of the URL, username or description, e.g. "ghcr.io".')] = None,
        sort: Annotated[
            Literal["url", "username", "description", "registryType", "enabled", "insecure", "createdAt", "updatedAt"] | None,
            Field(description="Sort column."),
        ] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the configured container registries (compact: id, url, username, registryType, enabled, description).

        Registries are global (env_id is not used); credentials are never returned.
        """
        listing = await fetch_list(
            api_path("registries"),
            params={"search": search, "sort": sort, "order": order},
            limit=limit,
            start=start,
            # Not fetch_list's own detail switch: full records are filtered too.
            compact=_registry_detail if detail else _registry_summary,
            filters_hint="Filters: search.",
            agent_token=agent_token,
        )
        return unmasked(listing)  # every item passed _registry_detail / _registry_summary

    @tool(mcp)
    async def create_registry(
        name: Annotated[str, Field(description="Display name; stored as the registry's description.")],
        url: Annotated[str, Field(description='Registry host, e.g. "ghcr.io" or "registry.example.com:5000".')],
        username: str = "",
        password: Password = "",
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Add a container registry with its login. The answer is the stored record without credentials."""
        # v3 ``ContainerRegistry`` has no ``name`` / ``password``: they are ``description`` / ``token``.
        payload: dict[str, Any] = {"url": url}
        if name:
            payload["description"] = name
        if username:
            payload["username"] = username
        if password:
            payload["token"] = password
        return _without_credentials(await api_request("POST", api_path("registries"), json=payload, agent_token=agent_token))

    @tool(mcp)
    async def get_registry(registry_id: RegistryId, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get one container registry's settings (url, username, type, enabled); credentials are never returned."""
        return _without_credentials(await api_request("GET", api_path("registries", registry_id), agent_token=agent_token))

    @tool(mcp)
    async def update_registry(
        registry_id: RegistryId,
        name: Annotated[str | None, Field(description="New display name (the registry's description).")] = None,
        url: str | None = None,
        username: str | None = None,
        password: Annotated[
            str | None, Field(description="New password or access token. It is stored by Arcane and never returned or logged.")
        ] = None,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Change a container registry; only the given fields are sent. Asks for confirmation; no credential is returned."""
        payload: dict[str, Any] = {}
        changes: list[str] = []
        if name is not None:
            payload["description"] = name
            changes.append(f"renames it to '{clip(name, 80)}'")
        if url is not None:
            payload["url"] = url
            changes.append(f"points it at {clip(url, 120)}")
        if username is not None:
            payload["username"] = username
            changes.append(f"sets the user to '{clip(username, 80)}'")
        if password is not None:
            payload["token"] = password
            changes.append("REPLACES the stored password / token (the current one cannot be read back)")
        if not payload:
            raise ValueError("Nothing to update: give at least one of name, url, username, password. Nothing was sent.")
        endpoint = api_path("registries", registry_id)
        extra: dict[str, Any] = {}
        if preview_wanted():  # also the existence check: an unknown id is this request's 404
            record = nested(await api_request("GET", endpoint, agent_token=agent_token), "data")
            if isinstance(record, dict):
                extra["registry"] = _registry_summary(_registry_detail(record))
        # Gated although it deletes nothing: the stored login is overwritten and Arcane never returns the
        # old one, and a new URL sends the stored login to another host.
        return await propose_operation(
            action="update_registry",
            target=registry_id,
            endpoint=endpoint,
            method="PATCH",
            body=payload,
            env_id=None,
            agent_token=agent_token,
            warning=f"Changes registry {clip(registry_id, 80)}: {'; '.join(changes)}. Pulls from it use the new settings at once.",
            extra=extra,
        )

    @tool(mcp)
    async def delete_registry(registry_id: RegistryId, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Delete a container registry and its stored login. Asks for confirmation."""
        endpoint = api_path("registries", registry_id)
        warning = "Destructive: deletes the registry entry and its stored login; pulls from that registry then run without credentials."
        extra: dict[str, Any] = {}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            # Also the existence check: an unknown id is this request's 404 and nothing is proposed.
            record = nested(await api_request("GET", endpoint, agent_token=agent_token), "data")
            if isinstance(record, dict):
                summary = _registry_summary(_registry_detail(record))  # masked first: the warning is free text
                extra = {"registry": summary}
                if summary.get("url"):
                    user = f" (user {summary['username']})" if summary.get("username") else ""
                    warning = warning.replace("the registry entry", f"the registry entry for {clip(str(summary['url']), 80)}{user}")
        return await propose_operation(
            action="delete_registry",
            target=registry_id,
            endpoint=endpoint,
            method="DELETE",
            env_id=None,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def test_registry(registry_id: RegistryId, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Try the stored login against the registry; a failed login is an error."""
        return await api_request(
            "POST",
            api_path("registries", registry_id),
            params={"action": "test"},
            agent_token=agent_token,
        )
