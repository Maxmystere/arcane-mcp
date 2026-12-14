"""Image management tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, paginate_all
from ..safety import propose_operation


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_images(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List all images in the given environment."""
        # v3 pages collections at 20 by default.
        return await paginate_all(agent_path(env_id, "images"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def pull_image(repository: str, tag: str = "latest", env_id: str = "0", agent_token: str | None = None) -> Any:
        """Pull image from registry into environment."""
        body = {"repository": repository, "tag": tag}
        return await api_request("POST", agent_path(env_id, "images", "pull"), json=body, stream=True, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def remove_image(
        image_id: str,
        force: bool = False,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Remove image by id. Requires confirmation token to execute."""
        return await propose_operation(
            action="remove_image",
            target=image_id,
            endpoint=agent_path(env_id, "images", image_id),
            method="DELETE",
            body={"force": str(force).lower()},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def inspect_image(image_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Inspect image by id."""
        return await api_request("GET", agent_path(env_id, "images", image_id), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def tag_image(source: str, target: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Tag an existing image with a new repository name."""
        body = {"repo": target}
        return await api_request("POST", agent_path(env_id, "images", source, "tag"), json=body, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def prune_images(env_id: str = "0", dry_run: bool = True, agent_token: str | None = None) -> Any:
        """Prune unused Docker images. Destructive; use dry_run=False and confirmation token to execute.

        When dry_run=True (default), returns a dry-run warning without creating a
        confirmation token. Set dry_run=False to get a confirmation token for execution.
        """
        if dry_run:
            return {
                "dry_run": True,
                "warning": "Dry-run. Set dry_run=False and confirm to execute.",
                "action": "prune_images",
                "target": "all",
            }
        return await propose_operation(
            action="prune_images",
            target="all",
            endpoint=agent_path(env_id, "images", "prune"),
            method="POST",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_image_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get image count statistics for the environment."""
        return await api_request("GET", agent_path(env_id, "images", "counts"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def build_image(dockerfile_content: str, tag: str = "latest", env_id: str = "0", agent_token: str | None = None) -> Any:
        """Build an image from Dockerfile content."""
        body = {"dockerfile": dockerfile_content, "tag": tag}
        return await api_request("POST", agent_path(env_id, "images", "build"), json=body, stream=True, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def search_images(query: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Search images by name/query in the environment."""
        params = {"query": query}
        return await api_request("GET", agent_path(env_id, "images", "search"), params=params, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def upload_image(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Upload an image to the environment.

        Note: This tool calls the upload endpoint but does NOT handle
        multipart file uploads. Use a direct API client (curl, Postman)
        with a multipart/form-data request for actual file uploads.
        """
        return await api_request("POST", agent_path(env_id, "images", "upload"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_image_history(image_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the build history for an image."""
        return await api_request("GET", agent_path(env_id, "images", image_id, "history"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_image_export(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Export an image by name (download its tar archive)."""
        return await api_request("GET", agent_path(env_id, "images", name, "export"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_image_attestations(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get attestations for an image."""
        return await api_request("GET", agent_path(env_id, "images", name, "attestations"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def scan_image_vulnerabilities(image_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Trigger a vulnerability scan on an image."""
        return await api_request(
            "POST",
            agent_path(env_id, "images", image_id, "vulnerabilities", "scan"),
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_image_vulnerabilities(image_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get vulnerability report for an image."""
        return await api_request("GET", agent_path(env_id, "images", image_id, "vulnerabilities"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_vulnerability_summary(image_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get a summary of vulnerabilities for an image."""
        return await api_request(
            "GET",
            agent_path(env_id, "images", image_id, "vulnerabilities", "summary"),
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def check_image_update(reference: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Check if a newer version of an image is available by reference."""
        # v3 moved the image-update routes under /images/updates and renamed the
        # reference query parameter to `imageRef`.
        params = {"imageRef": reference}
        return await api_request("GET", agent_path(env_id, "images", "updates", "check"), params=params, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def check_all_image_updates(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Check for updates on all images in the environment."""
        # POST /images/updates/check?action=all — a batch body (`imageRefs`) is
        # only needed for action=batch.
        params = {"action": "all"}
        return await api_request("POST", agent_path(env_id, "images", "updates", "check"), params=params, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_image_update_summary(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get a summary of available image updates."""
        return await api_request("GET", agent_path(env_id, "images", "updates", "summary"), agent_token=agent_token)
