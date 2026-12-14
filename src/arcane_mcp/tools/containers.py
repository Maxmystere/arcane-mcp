"""Container lifecycle tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, paginate_all
from ..safety import ToolClass, propose_operation


def register(mcp: FastMCP) -> None:
    """Register all container tools."""

    @mcp.tool()
    @handle_api_errors
    async def list_containers(all: bool = False, env_id: str = "0", agent_token: str | None = None) -> Any:
        """List containers for a given Arcane environment."""
        # TODO(phase 5/6): agent_token not forwarded
        return await paginate_all(agent_path(env_id, "containers"), params={"all": str(all).lower()})

    @mcp.tool()
    @handle_api_errors
    async def inspect_container(container_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get detailed information about a specific container."""
        result = await api_request("GET", agent_path(env_id, "containers", container_id), agent_token=agent_token)
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    @handle_api_errors
    async def start_container(container_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Start a stopped container."""
        return await api_request(
            "POST", agent_path(env_id, "containers", container_id), params={"action": "start"}, agent_token=agent_token
        )

    @mcp.tool()
    @handle_api_errors
    async def stop_container(container_id: str, timeout: int = 10, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Stop a running container gracefully."""
        return await api_request("POST", agent_path(env_id, "containers", container_id), params={"action": "stop"}, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def restart_container(container_id: str, timeout: int = 10, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Restart a running container."""
        return await api_request(
            "POST", agent_path(env_id, "containers", container_id), params={"action": "restart"}, agent_token=agent_token
        )

    @mcp.tool()
    @handle_api_errors
    async def remove_container(
        container_id: str,
        force: bool = False,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Remove a container. Requires confirmation token to execute."""
        return await propose_operation(
            action="remove_container",
            target=container_id,
            endpoint=agent_path(env_id, "containers", container_id),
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
    async def exec_in_container(container_id: str, command: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Execute a command inside a running container.

        NOTE: The Arcane API does not expose a container exec endpoint.
        Use SSH to the Docker host as a workaround.
        """
        return {
            "error": "Arcane API does not expose a container exec endpoint. Use SSH to the Docker host as a workaround.",
            "container_id": container_id,
        }

    @mcp.tool()
    async def get_container_logs(container_id: str, tail: int = 100, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Fetch logs from a container.

        NOTE: The Arcane API only offers a log file download
        (`/logs/download`), not a JSON log endpoint. Use SSH to the Docker host.
        """
        return {
            "error": "Logs endpoint not available in Arcane API (only a /logs/download file). Use SSH to the Docker host as a workaround.",
            "container_id": container_id,
        }

    @mcp.tool()
    async def get_container_stats(container_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get live resource usage stats for a container.

        NOTE: The Arcane API does not expose a stats endpoint.
        Use SSH to the Docker host as a workaround.
        """
        return {
            "error": "Stats endpoint not available in Arcane API. Use SSH to the Docker host as a workaround.",
            "container_id": container_id,
        }

    @mcp.tool()
    @handle_api_errors
    async def kill_container(
        container_id: str,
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
            target=container_id,
            endpoint=agent_path(env_id, "containers", container_id),
            method="POST",
            params=params,
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def pause_container(container_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Pause a running container (freeze its processes)."""
        return await api_request(
            "POST", agent_path(env_id, "containers", container_id), params={"action": "pause"}, agent_token=agent_token
        )

    @mcp.tool()
    @handle_api_errors
    async def unpause_container(container_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Unpause a paused container."""
        return await api_request(
            "POST", agent_path(env_id, "containers", container_id), params={"action": "unpause"}, agent_token=agent_token
        )

    @mcp.tool()
    @handle_api_errors
    async def redeploy_container(container_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Redeploy a container using its original image and configuration."""
        return await api_request("POST", agent_path(env_id, "containers", container_id, "redeploy"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def commit_container(
        container_id: str, repo: str = "", tag: str = "latest", env_id: str = "0", agent_token: str | None = None
    ) -> Any:
        """Commit a container's current state to a new image."""
        payload = {"repo": repo, "tag": tag}
        return await api_request("POST", agent_path(env_id, "containers", container_id, "commit"), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def update_container(container_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Update a container's configuration (e.g. after image or resource changes)."""
        return await api_request("POST", agent_path(env_id, "containers", container_id, "update"), json={}, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def set_container_auto_update(container_id: str, enabled: bool, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Enable or disable automatic updates for a container."""
        payload = {"enabled": enabled}
        return await api_request("PUT", agent_path(env_id, "containers", container_id, "autoupdate"), json=payload, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_container_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get container counts by status (running, stopped, paused, etc.)."""
        return await api_request("GET", agent_path(env_id, "containers", "counts"), agent_token=agent_token)
