"""Image management tools."""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors
from ..listing import DEFAULT_LIMIT, clip, fetch_list, pick, short_id
from ..resolve import resolve_image_id
from ..safety import propose_operation


def _image_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``ImageSummary``: short id, tags, size, in-use, update state."""
    out: dict[str, Any] = {}
    if item.get("id") is not None:
        out["id"] = short_id(item["id"])
    if "repoTags" in item:
        out["repoTags"] = item["repoTags"] or []  # [] = dangling (untagged) image
    out.update(pick(item, "size", "inUse"))
    update = item.get("updateInfo")
    if isinstance(update, dict):
        has_update = update.get("hasUpdate")
        if isinstance(has_update, bool):
            out["hasUpdate"] = has_update
        if has_update:
            out.update(pick(update, "latestVersion"))
        if update.get("error"):
            out["updateError"] = clip(update["error"], 120)
    return out


def _vulnerability_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``Vulnerability``: CVE, severity, package, installed and fixed version."""
    out = pick(item, "vulnerabilityId", "severity", "pkgName", "installedVersion", "fixedVersion")
    if item.get("title"):
        out["title"] = clip(item["title"], 100)
    return out


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_images(
        env_id: str = "0",
        search: str | None = None,
        in_use: bool | None = None,
        updates: Literal["has_update", "up_to_date", "error", "unknown"] | None = None,
        hardened: str | None = None,
        label: str | None = None,
        sort: Literal["repo", "tag", "size", "created", "inUse", "vulnerabilities"] | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List images (compact: short id, repoTags, size in bytes, inUse, hasUpdate).

        Filters (optional, combined with AND):
        - search: substring of the repository, tag or image ID - use it to find one image ("nginx").
        - in_use: false = not used by any container (what prune_images would remove), true = used.
        - updates: "has_update" = a newer image exists in the registry, "up_to_date", "error" = the
          update check failed, "unknown" = never checked (run check_all_image_updates first).
        - hardened: "true"/"false" for Docker Hardened Images, or a DHI support status.
        - label: image label, "key" or "key=value".
        - sort / order: e.g. sort="size", order="desc" for the largest images first.

        Returns at most `limit` items (default 50) from offset `start`, with total and has_more
        (next_start when there is more). repoTags [] means a dangling (untagged) image.
        hasUpdate is absent when the image was never checked; latestVersion / updateError appear
        when known. The short id works for inspect_image, remove_image and the image vulnerability
        tools. detail=True returns the full records (labels, digests, usedBy, updateInfo, scan summary).
        """
        return await fetch_list(
            agent_path(env_id, "images"),
            params={
                "search": search,
                "inUse": in_use,
                "updates": updates,
                "hardened": hardened,
                "label": label,
                "sort": sort,
                "order": order,
            },
            limit=limit,
            start=start,
            compact=_image_summary,
            detail=detail,
            filters_hint="Filters: search, in_use, updates, hardened, label.",
            agent_token=agent_token,
        )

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
        """Get the whole vulnerability scan report for an image (status, summary, insights, every finding).

        Large for images with many findings - prefer get_vulnerability_summary for the
        counts and list_image_vulnerabilities for a filtered, compact list of findings.
        image_id: full or short image ID (a short ID or repo:tag costs one extra lookup).
        """
        full_id = await resolve_image_id(image_id, env_id, agent_token)
        return await api_request("GET", agent_path(env_id, "images", full_id, "vulnerabilities"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def list_image_vulnerabilities(
        image_id: str,
        env_id: str = "0",
        search: str | None = None,
        severity: str | None = None,
        sort: Literal["severity", "vulnerabilityId", "pkgName", "installedVersion", "fixedVersion"] | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List one image's vulnerabilities (compact: vulnerabilityId, severity, pkgName, installedVersion, fixedVersion, title).

        The image must have been scanned (scan_image_vulnerabilities); otherwise Arcane answers 404.
        image_id: full or short image ID (a short ID or repo:tag costs one extra lookup).

        Filters (optional, combined with AND):
        - search: substring of the CVE ID, package name, installed/fixed version or title ("openssl", "CVE-2024-").
        - severity: one or more of CRITICAL, HIGH, MEDIUM, LOW, UNKNOWN, comma-separated ("CRITICAL,HIGH").
        - sort / order: e.g. sort="severity", order="desc" for the worst findings first.

        Returns at most `limit` items (default 50) from offset `start`, with total and has_more
        (next_start when there is more). No fixedVersion in an item means no fix is published.
        detail=True returns the full records (description, CVSS, references).
        """
        full_id = await resolve_image_id(image_id, env_id, agent_token)
        return await fetch_list(
            agent_path(env_id, "images", full_id, "vulnerabilities", "list"),
            params={"search": search, "severity": severity, "sort": sort, "order": order},
            limit=limit,
            start=start,
            compact=_vulnerability_summary,
            detail=detail,
            filters_hint="Filters: search, severity.",
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_vulnerability_summary(image_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the vulnerability counts per severity for one image (small; from its last scan).

        image_id: full or short image ID (a short ID or repo:tag costs one extra lookup).
        """
        full_id = await resolve_image_id(image_id, env_id, agent_token)
        return await api_request(
            "GET",
            agent_path(env_id, "images", full_id, "vulnerabilities", "summary"),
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
