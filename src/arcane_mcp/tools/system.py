"""System-level tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors
from ..safety import propose_operation


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def get_docker_info(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get Docker system information for the given environment."""
        return await api_request("GET", agent_path(env_id, "system", "docker", "info"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_docker_version(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get Docker version for the given environment."""
        return await api_request("GET", agent_path(env_id, "version"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def prune_system(
        containers: bool = True,
        images: bool = True,
        volumes: bool = False,
        networks: bool = True,
        build_cache: bool = False,
        env_id: str = "0",
        agent_token: str | None = None,
        dry_run: bool = True,
    ) -> Any:
        """Prune system resources for the given environment.

        Select what to prune via flags (containers, images, volumes, networks, build_cache).
        Volumes default to False. Use dry_run=True (default) to preview what would be
        pruned without making changes.
        """
        if dry_run:
            return {
                "dry_run": True,
                "warning": "Dry-run. Set dry_run=False to proceed.",
                "action": "prune_system",
                "target": f"system:{env_id}",
            }
        return await propose_operation(
            action="prune_system",
            target=f"system:{env_id}",
            endpoint=agent_path(env_id, "system", "prune"),
            method="POST",
            body={
                "containers": containers,
                "images": images,
                "volumes": volumes,
                "networks": networks,
                "buildCache": build_cache,
            },
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_system_health(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get system health metrics for the given environment."""
        # v3 serves HEAD only on this route (GET 404s) and HEAD has no body,
        # so the status code *is* the answer: 200 = daemon responsive.
        # `healthy: False` is a real result, not an error, so no raise_for_status.
        resp = await api_request("HEAD", agent_path(env_id, "system", "health"), raw=True, agent_token=agent_token)
        return {
            "status": resp.status_code,
            "healthy": resp.status_code == 200,
            "headers": dict(resp.headers),
        }

    @mcp.tool()
    @handle_api_errors
    async def check_system_upgrade(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Check if a system upgrade is available for the given environment."""
        return await api_request("GET", agent_path(env_id, "system", "upgrade", "check"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def trigger_upgrade(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Trigger a system upgrade for the given environment."""
        # v3 moved system upgrade onto the job system: POST /system/upgrade/jobs
        # returns 202 JSON (an UpgradeJob envelope), not an action stream — the
        # old stream encoding is gone. Progress is GET /system/upgrade/jobs/current.
        return await propose_operation(
            action="trigger_upgrade",
            target=f"system:{env_id}",
            endpoint=agent_path(env_id, "system", "upgrade", "jobs"),
            method="POST",
            body={"environmentIds": [env_id]},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def start_all_containers(
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Start all stopped containers for the given environment."""
        return await propose_operation(
            action="start_all_containers",
            target=f"system:{env_id}",
            endpoint=agent_path(env_id, "system", "containers"),
            method="POST",
            params={"action": "startall"},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def start_stopped_containers(
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Start only containers that are currently stopped for the given environment."""
        return await propose_operation(
            action="start_stopped_containers",
            target=f"system:{env_id}",
            endpoint=agent_path(env_id, "system", "containers"),
            method="POST",
            params={"action": "startstopped"},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def stop_all_containers(
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Stop all running containers for the given environment."""
        return await propose_operation(
            action="stop_all_containers",
            target=f"system:{env_id}",
            endpoint=agent_path(env_id, "system", "containers"),
            method="POST",
            params={"action": "stopall"},
            env_id=env_id,
            agent_token=agent_token,
        )
