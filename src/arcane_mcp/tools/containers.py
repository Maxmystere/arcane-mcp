"""Container lifecycle tools.

Every tool that acts on one container takes ``container``: a container name or
ID.  Arcane hands the ``{containerId}`` path segment to the Docker client
(``GetContainerByReference`` -> ``ContainerInspect``,
``backend/internal/container/service.go``; ``docs/api-notes.md`` §1.4), which
resolves a name, a full ID or a unique ID prefix, so the 12-character IDs that
``list_containers`` returns work too.  The one exception is
``POST .../containers/{containerId}/update``: the updater looks the container
up with Docker's ``id`` list filter (``kit.getarcane.app/updater``
``container.go``, ``UpdateContainer``), which does not match names, so
``update_container`` resolves the reference with one inspect call first.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_request, handle_api_errors
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, fetch_list, nested, pick, short_id
from ..resolve import resolve_container_id
from ..safety import ToolClass, propose_operation

_FILTERS_HINT = "Filters: search, status, project, updates, label, standalone."
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"

#: A container reference.  The description is part of every container tool's schema.
Container = Annotated[str, Field(description="Container name or ID (full or short).")]


def _container_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``ContainerSummary``: short id, name, image, state, compose project/service, update flag."""
    out: dict[str, Any] = {}
    if item.get("id"):
        out["id"] = short_id(item["id"])
    names = item.get("names")
    if isinstance(names, list) and names and isinstance(names[0], str):
        # Docker reports names with a leading slash ("/web").
        out["name"] = names[0].removeprefix("/")
    out.update(pick(item, "image", "state", "status"))
    project = nested(item, "labels", COMPOSE_PROJECT_LABEL)
    if project:
        out["project"] = project
    service = nested(item, "labels", COMPOSE_SERVICE_LABEL)
    if service:
        out["service"] = service
    has_update = nested(item, "updateInfo", "hasUpdate")
    if isinstance(has_update, bool):
        out["hasUpdate"] = has_update
    return out


def register(mcp: FastMCP) -> None:
    """Register all container tools."""

    @mcp.tool()
    @handle_api_errors
    async def list_containers(
        env_id: str = "0",
        search: Annotated[str | None, Field(description="Substring of the name, image, state or status text.")] = None,
        status: Annotated[
            str | None,
            Field(description="running, exited, paused, restarting, created, dead, stopped (= not running) or unhealthy; comma-separated."),
        ] = None,
        project: Annotated[str | None, Field(description="Compose project name: only that project's containers.")] = None,
        updates: Annotated[
            Literal["has_update", "up_to_date", "error", "unknown"] | None,
            Field(description="Image update state; has_update = a newer image exists."),
        ] = None,
        label: Annotated[str | None, Field(description='Container label, "key" or "key=value". Not together with project.')] = None,
        standalone: Annotated[bool | None, Field(description="true: only containers outside any Compose project.")] = None,
        include_internal: Annotated[bool | None, Field(description="true: also Arcane's own helper containers.")] = None,
        include_hidden: Annotated[bool | None, Field(description="true: also containers hidden in Arcane.")] = None,
        sort: Annotated[str | None, Field(description="name, image, state, status, ports, created, cpuUsage or memoryUsage.")] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List containers, running and stopped (compact: id, name, image, state, status, project, service, hasUpdate).

        An item's id or name is the `container` argument of the other container tools.
        """
        if project is not None and label is not None:
            raise ValueError("Use either project or label, not both: Arcane filters on one label only.")
        if project is not None:
            # v3.1.1 has no project parameter on this list; the compose project is a container label.
            label = f"{COMPOSE_PROJECT_LABEL}={project}"
        return await fetch_list(
            agent_path(env_id, "containers"),
            params={
                "search": search,
                "status": status,
                "updates": updates,
                "label": label,
                "standalone": standalone,
                "includeInternal": include_internal,
                "includeHidden": include_hidden,
                "sort": sort,
                "order": order,
            },
            limit=limit,
            start=start,
            compact=_container_summary,
            detail=detail,
            extra_keys=("counts",),
            filters_hint=_FILTERS_HINT,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def inspect_container(container: Container, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get detailed information about one container."""
        result = await api_request("GET", agent_path(env_id, "containers", container), agent_token=agent_token)
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    @handle_api_errors
    async def start_container(container: Container, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Start a stopped container."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "start"}, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def stop_container(container: Container, timeout: int = 10, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Stop a running container gracefully."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "stop"}, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def restart_container(container: Container, timeout: int = 10, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Restart a running container."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "restart"}, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def remove_container(
        container: Container,
        force: bool = False,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Remove a container. Requires confirmation token to execute."""
        return await propose_operation(
            action="remove_container",
            target=container,
            endpoint=agent_path(env_id, "containers", container),
            method="DELETE",
            params={"force": str(force).lower()},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def create_container(
        image: str,
        name: str,
        env_id: str = "0",
        agent_token: str | None = None,
        command: str | None = None,
        env: str | None = None,
        labels: str | None = None,
    ) -> Any:
        """Create and optionally start a container.

        `command` is a string that is split into an array (``'sleep 60'`` becomes
        ``['sleep', '60']``). For the raw array form use the JSON format for env/labels.
        """
        payload: dict[str, Any] = {"image": image, "name": name}
        if command:
            payload["cmd"] = command.split()
        if env:
            payload["env"] = env
        if labels:
            payload["labels"] = labels
        return await api_request("POST", agent_path(env_id, "containers"), json=payload, agent_token=agent_token)

    @mcp.tool()
    async def exec_in_container(container: Container, command: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Execute a command inside a running container.

        NOTE: The Arcane API does not expose a container exec endpoint.
        Use SSH to the Docker host as a workaround.
        """
        return {
            "error": "Arcane API does not expose a container exec endpoint. Use SSH to the Docker host as a workaround.",
            "container": container,
        }

    @mcp.tool()
    async def get_container_logs(container: Container, tail: int = 100, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Fetch logs from a container.

        NOTE: The Arcane API only offers a log file download
        (`/logs/download`), not a JSON log endpoint. Use SSH to the Docker host.
        """
        return {
            "error": "Logs endpoint not available in Arcane API (only a /logs/download file). Use SSH to the Docker host as a workaround.",
            "container": container,
        }

    @mcp.tool()
    async def get_container_stats(container: Container, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get live resource usage stats for a container.

        NOTE: The Arcane API does not expose a stats endpoint.
        Use SSH to the Docker host as a workaround.
        """
        return {
            "error": "Stats endpoint not available in Arcane API. Use SSH to the Docker host as a workaround.",
            "container": container,
        }

    @mcp.tool()
    @handle_api_errors
    async def kill_container(
        container: Container,
        signal: str | None = None,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Force-kill a running container. Requires confirmation token to execute."""
        params = {"action": "kill"}
        if signal:
            params["signal"] = signal
        return await propose_operation(
            action="kill_container",
            target=container,
            endpoint=agent_path(env_id, "containers", container),
            method="POST",
            params=params,
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def pause_container(container: Container, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Pause a running container (freeze its processes)."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "pause"}, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def unpause_container(container: Container, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Unpause a paused container."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "unpause"}, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def redeploy_container(container: Container, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Redeploy a container using its original image and configuration."""
        return await api_request("POST", agent_path(env_id, "containers", container, "redeploy"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def commit_container(
        container: Container, repo: str = "", tag: str = "latest", env_id: str = "0", agent_token: str | None = None
    ) -> Any:
        """Commit a container's current state to a new image."""
        payload = {"repo": repo, "tag": tag}
        return await api_request("POST", agent_path(env_id, "containers", container, "commit"), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def update_container(container: Container, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Pull the latest image for one container and recreate it with that image."""
        # The update endpoint only matches IDs (module docstring), so a name is looked up first.
        container_id = await resolve_container_id(container, env_id, agent_token)
        return await api_request("POST", agent_path(env_id, "containers", container_id, "update"), json={}, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def set_container_auto_update(container: Container, enabled: bool, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Enable or disable automatic updates for a container."""
        payload = {"enabled": enabled}
        return await api_request("PUT", agent_path(env_id, "containers", container, "autoupdate"), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_container_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get container counts by status (running, stopped, paused, etc.)."""
        return await api_request("GET", agent_path(env_id, "containers", "counts"), agent_token=agent_token)
