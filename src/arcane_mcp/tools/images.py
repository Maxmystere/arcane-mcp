"""Image management tools."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_request, handle_api_errors, try_api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick, short_id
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


#: An image reference for the scan tools.  Scans are stored under the complete
#: image ID, so anything shorter costs one lookup (``resolve.resolve_image_id``).
ImageRef = Annotated[str, Field(description="Image ID (full or short) or repo:tag.")]
Severity = Annotated[str | None, Field(description='CRITICAL, HIGH, MEDIUM, LOW or UNKNOWN; comma-separated, e.g. "CRITICAL,HIGH".')]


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
        search: Annotated[str | None, Field(description='Substring of the repository, tag or image ID, e.g. "nginx".')] = None,
        in_use: Annotated[bool | None, Field(description="true: used by a container; false: unused (prune candidates).")] = None,
        updates: Annotated[
            Literal["has_update", "up_to_date", "error", "unknown"] | None,
            Field(description="Update state; has_update = a newer image exists in the registry."),
        ] = None,
        hardened: Annotated[str | None, Field(description='"true"/"false" for Docker Hardened Images, or a DHI status.')] = None,
        label: Annotated[str | None, Field(description='Image label, "key" or "key=value".')] = None,
        sort: Annotated[
            Literal["repo", "tag", "size", "created", "inUse", "vulnerabilities"] | None, Field(description="Sort column.")
        ] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List images (compact: id, repoTags, size in bytes, inUse, hasUpdate).

        repoTags [] is a dangling image; hasUpdate is absent until the image was checked.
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
    async def get_image_vulnerabilities(
        image_id: ImageRef,
        env_id: str = "0",
        severity: Severity = None,
        search: Annotated[str | None, Field(description="Substring of the CVE ID, package, version or title.")] = None,
        sort: Annotated[
            Literal["severity", "vulnerabilityId", "pkgName", "installedVersion", "fixedVersion"] | None,
            Field(description="Sort column; default severity, worst first."),
        ] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the vulnerabilities of one scanned image, worst first; `scan` has the scan status and counts per severity.

        Compact items: vulnerabilityId, severity, pkgName, installedVersion, fixedVersion (absent: no fix yet), title.
        """
        full_id = await resolve_image_id(image_id, env_id, agent_token)
        if sort is None:
            sort, order = "severity", order or "desc"
        # The scan header is optional: the findings are the answer, and the
        # paginated list endpoint reports a missing scan itself.
        summary, _ = await try_api_request(
            "GET", agent_path(env_id, "images", full_id, "vulnerabilities", "summary"), agent_token=agent_token
        )
        header = nested(summary, "data")
        scan = pick(header, "status", "scanTime", "summary", "error") if isinstance(header, dict) else {}
        return await fetch_list(
            agent_path(env_id, "images", full_id, "vulnerabilities", "list"),
            params={"search": search, "severity": severity, "sort": sort, "order": order},
            limit=limit,
            start=start,
            compact=_vulnerability_summary,
            detail=detail,
            extra={"scan": scan} if scan else None,
            filters_hint="Filters: severity, search.",
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_vulnerability_summary(image_id: ImageRef, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get one image's vulnerability counts per severity, from its last scan."""
        full_id = await resolve_image_id(image_id, env_id, agent_token)
        return await api_request(
            "GET",
            agent_path(env_id, "images", full_id, "vulnerabilities", "summary"),
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def check_image_update(reference: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Check the registry for a newer version of one image (reference: repo:tag)."""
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
