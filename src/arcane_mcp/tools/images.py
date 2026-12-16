"""Image management tools.

``prune_images`` — what the request means (checked in
``backend/internal/image/handler.go:481-496`` and ``service.go:875-905`` of
Arcane v3.1.1): ``POST .../images/prune`` takes an optional body
``{"mode": "dangling" | "all" | "olderThan"}``.  **Without a body it prunes
every unused image** (``docker image prune -a``), so the mode is always sent.
There is no dry-run option; the preview is built from
``GET .../images?inUse=false`` and is an estimate — nothing locks the state
between preview and prune.

``remove_image`` — ``DELETE .../images/{imageId}`` takes ``force`` as a query
parameter and no body (``handler.go:90-94``); Arcane hands the reference to
Docker's ``ImageRemove`` unchanged (``service.go:375``), so a ``repo:tag``
removes that tag and an ID the whole image.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_request, try_api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick, short_id
from ..previews import ESTIMATE_NOTE, PREVIEW_SCAN, REPORT_ITEMS, byte_count, category, counted, human_size, image_tags, scan
from ..resolve import resolve_image_id
from ..safety import (
    RevealSecrets,
    preview_wanted,
    propose_operation,
    register_executor,
    report_progress,
    secret_bearing_result,
    tool,
)

#: Most containers / projects a ``remove_image`` preview names.
USED_BY_ITEMS = 10

_UPPER_BOUND = "The size is the sum of the listed images' sizes: layers they share with images that stay are not freed."


def _image_row(item: dict[str, Any]) -> dict[str, Any]:
    """One image of a preview: short id, up to three tags, size in bytes."""
    out: dict[str, Any] = {}
    if item.get("id"):
        out["id"] = short_id(item["id"])
    tags = image_tags(item)
    if tags:
        out["tags"] = tags[:3]
    out.update(pick(item, "size"))
    return out


async def _prune_preview(mode: str, env_id: str, agent_token: str | None) -> dict[str, Any]:
    """What ``POST .../images/prune`` with ``{"mode": mode}`` would remove right now.  GET requests only.

    Candidates are the images no container uses (``inUse=false`` — Arcane
    builds that flag from all containers, stopped ones included, which is also
    Docker's rule); ``dangling`` keeps those without a tag, exactly what
    Docker's ``dangling=true`` filter selects.  Largest first.
    """
    unused, incomplete = await scan(agent_path(env_id, "images"), {"inUse": "false", "sort": "size", "order": "desc"}, agent_token)
    selected = unused if mode == "all" else [item for item in unused if not image_tags(item)]
    notes = [ESTIMATE_NOTE]

    size: int | None = None
    if mode == "all":
        # Arcane's own figure for "all unused images": unique bytes, shared layers not counted twice.
        usage, _ = await try_api_request("GET", agent_path(env_id, "system", "df"), agent_token=agent_token)
        size = byte_count(nested(usage, "data", "unusedImagesBytes"))
    if size is None:
        size = sum(byte_count(item.get("size")) or 0 for item in selected)
        if selected:
            notes.append(_UPPER_BOUND)

    preview = category([_image_row(item) for item in selected], incomplete=incomplete, size=size, mode=mode)
    if incomplete:
        notes.append(f"More than {PREVIEW_SCAN} unused images: only the {PREVIEW_SCAN} largest were looked at.")
    if mode == "dangling" and len(unused) > len(selected):
        kept = len(unused) - len(selected)
        preview["unused_tagged_images_kept"] = kept
        notes.append(f"{kept} unused image(s) with a tag stay; mode='all' would remove them too.")
    preview["notes"] = notes
    return preview


PRUNE_IMAGES = "prune_images"


async def _run_prune_images(args: dict[str, Any]) -> dict[str, Any]:
    """Executor of ``prune_images``: one POST, answered with what was removed and how much space it freed.

    ``imagesDeleted`` has one entry per removed tag and per deleted image, so
    it is counted and only its first entries are returned.
    """
    mode = str(args["mode"])
    await report_progress(f"Pruning images (mode {mode})")
    body = await api_request(
        "POST",
        agent_path(args["env_id"], "images", "prune"),
        json={"mode": mode},
        agent_token=args.get("agent_token"),
    )
    report = nested(body, "data")
    report = report if isinstance(report, dict) else {}
    deleted = [ref for ref in report.get("imagesDeleted") or [] if isinstance(ref, str)]
    result: dict[str, Any] = {"success": True, "mode": mode, "deleted_count": len(deleted)}
    reclaimed = byte_count(report.get("spaceReclaimed"))
    if reclaimed is not None:
        result["space_reclaimed_bytes"] = reclaimed
        result["space_reclaimed"] = human_size(reclaimed)
    result["deleted"] = [short_id(ref) for ref in deleted[:REPORT_ITEMS]]
    if len(deleted) > REPORT_ITEMS:
        result["deleted_omitted"] = len(deleted) - REPORT_ITEMS
    if "spaceReclaimed" not in report:
        result["note"] = "Arcane's answer carried no prune report; check list_images."
    return result


register_executor(PRUNE_IMAGES, _run_prune_images)


def _used_by(item: dict[str, Any]) -> list[str]:
    """``["project radarr", "container web"]`` from an ``ImageSummary.usedBy`` list."""
    users: list[str] = []
    for user in item.get("usedBy") or []:
        if isinstance(user, dict) and (user.get("name") or user.get("id")):
            users.append(f"{user.get('type') or 'container'} {user.get('name') or short_id(user['id'])}")
    return users


async def _removal_preview(image: str, env_id: str, agent_token: str | None) -> dict[str, Any]:
    """What ``remove_image`` is about to remove: id, tags, size and who uses the image.  GET requests only.

    The inspect call is not optional — an image Docker does not know is an
    error and nothing is proposed.  Usage comes from the image list (its
    ``search`` matches the ID); when the image is not found there the preview
    says that usage is unknown rather than "unused".
    """
    body = await api_request("GET", agent_path(env_id, "images", image), agent_token=agent_token)
    details = nested(body, "data")
    details = details if isinstance(details, dict) else {}
    preview: dict[str, Any] = _image_row(details)
    full_id = details.get("id")
    if not isinstance(full_id, str) or not full_id:
        preview["removes"] = "image"
        preview["in_use"] = "unknown"
        return preview
    found = await fetch_list(
        agent_path(env_id, "images"),
        params={"search": full_id},
        limit=5,
        detail=True,
        apply_budget=False,
        agent_token=agent_token,
    )
    # Docker tries the reference as a name first (``nginx`` = ``nginx:latest``), then as a prefix of the ID.
    named = bool({image, f"{image}:latest"} & set(image_tags(details)))
    by_id = not named and full_id.removeprefix("sha256:").startswith(image.lower().removeprefix("sha256:"))
    preview["removes"] = "image" if by_id else "tag"
    row = next((item for item in found["items"] if isinstance(item, dict) and item.get("id") == full_id), None)
    if row is None:
        preview["in_use"] = "unknown"
        return preview
    users = _used_by(row)
    preview["in_use"] = bool(row.get("inUse")) or bool(users)
    if users:
        preview["used_by"] = users[:USED_BY_ITEMS]
        if len(users) > USED_BY_ITEMS:
            preview["used_by_omitted"] = len(users) - USED_BY_ITEMS
    return preview


def _removal_warning(image: str, force: bool, preview: dict[str, Any]) -> str:
    """One or two sentences for whoever approves a ``remove_image``."""
    found, tags = preview.get("id"), preview.get("tags") or []
    if preview.get("removes") == "tag":
        others = [tag for tag in tags if tag not in (image, f"{image}:latest")]
        what = (
            f"Removes the tag '{image}' from image {found}; the image stays under {', '.join(others)}."
            if others
            else f"Removes '{image}', the last tag of image {found}, so the image is deleted."
        )
    else:
        label = f"image {found}" if found else f"image '{image}'"
        what = f"Deletes {label}" + (f" ({', '.join(tags)})" if tags else " (untagged)" if found else "") + "."
    users = preview.get("used_by")
    if users:
        more = f" and {preview['used_by_omitted']} more" if preview.get("used_by_omitted") else ""
        usage = f" It is in use by {', '.join(users)}{more}"
        usage += (
            ": force=true removes it anyway and their containers cannot be recreated without pulling it again."
            if force
            else ": Docker refuses to remove an image a container uses unless force=true."
        )
    elif preview.get("in_use") is True:
        usage = " A container uses it" + (" (force=true removes it anyway)." if force else ": Docker refuses that unless force=true.")
    elif preview.get("in_use") == "unknown":
        usage = " Whether a container uses it could not be determined."
    else:
        usage = " No container uses it."
    return what + usage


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
    @tool(mcp)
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

    @tool(mcp)
    async def pull_image(repository: str, tag: str = "latest", env_id: str = "0", agent_token: str | None = None) -> Any:
        """Pull image from registry into environment."""
        body = {"repository": repository, "tag": tag}
        return await api_request("POST", agent_path(env_id, "images", "pull"), json=body, stream=True, agent_token=agent_token)

    @tool(mcp)
    async def remove_image(
        image_id: Annotated[
            str, Field(description="Image ID (full or short) removes the image with all its tags; repo:tag removes only that tag.")
        ],
        force: Annotated[
            bool, Field(description="true: remove although a container uses the image or it has tags in several repositories.")
        ] = False,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Remove an image (or one tag of it) from the environment. Asks for confirmation, showing its tags and what uses it."""
        endpoint = agent_path(env_id, "images", image_id)
        warning: str | None = None
        extra: dict[str, Any] = {"force": force}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            preview = await _removal_preview(image_id, env_id, agent_token)
            warning = _removal_warning(image_id, force, preview)
            extra = {"image": preview, "force": force}
        return await propose_operation(
            action="remove_image",
            target=image_id,
            endpoint=endpoint,
            method="DELETE",
            params={"force": force},
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def inspect_image(image_id: str, env_id: str = "0", reveal_secrets: RevealSecrets = False, agent_token: str | None = None) -> Any:
        """Inspect one image: tags, size, layers and config (cmd, env, labels). Secret-looking env values are redacted."""
        result = await api_request("GET", agent_path(env_id, "images", image_id), agent_token=agent_token)
        return secret_bearing_result(result, reveal=reveal_secrets, action="inspect_image", target=image_id, env_id=env_id)

    @tool(mcp)
    async def tag_image(source: str, target: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Tag an existing image with a new repository name."""
        body = {"repo": target}
        return await api_request("POST", agent_path(env_id, "images", source, "tag"), json=body, agent_token=agent_token)

    @tool(mcp)
    async def prune_images(
        env_id: str = "0",
        mode: Annotated[
            Literal["dangling", "all"],
            Field(description="dangling: only untagged unused images. all: every image no container uses, tagged ones included."),
        ] = "dangling",
        dry_run: Annotated[
            bool, Field(description="true: only report what would be removed. false: prune (asks for confirmation).")
        ] = True,
        agent_token: str | None = None,
    ) -> Any:
        """Remove unused images; by default a dry run that lists what would be removed and how much space it frees.

        The executed prune returns deleted_count and space_reclaimed.
        """
        agent_path(env_id, "images", "prune")  # a bad env_id is refused here, before anything is fetched or proposed
        if dry_run:
            preview = await _prune_preview(mode, env_id, agent_token)
            return {
                "dry_run": True,
                "action": "prune_images",
                **preview,
                "next_step": "Nothing was removed. Call again with dry_run=false and the same mode to prune.",
            }
        what = "untagged (dangling) unused images" if mode == "dangling" else "ALL images no container uses, tagged ones included"
        warning = f"Destructive: deletes {what} in environment {env_id}. Deleted images have to be pulled or built again."
        extra: dict[str, Any] = {"mode": mode}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            preview = await _prune_preview(mode, env_id, agent_token)
            count = counted(preview["count"], bool(preview.get("count_is_minimum")))
            warning += f" Right now that is {count} image(s), about {preview['reclaimable']}."
            extra = {"would_remove": preview}
        return await propose_operation(
            action="prune_images",
            target=f"{mode} images",
            executor=PRUNE_IMAGES,
            executor_args={"env_id": env_id, "mode": mode, "agent_token": agent_token},
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def get_image_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get image count statistics for the environment."""
        return await api_request("GET", agent_path(env_id, "images", "counts"), agent_token=agent_token)

    @tool(mcp)
    async def build_image(dockerfile_content: str, tag: str = "latest", env_id: str = "0", agent_token: str | None = None) -> Any:
        """Build an image from Dockerfile content."""
        body = {"dockerfile": dockerfile_content, "tag": tag}
        return await api_request("POST", agent_path(env_id, "images", "build"), json=body, stream=True, agent_token=agent_token)

    @tool(mcp)
    async def search_images(query: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Search images by name/query in the environment."""
        params = {"query": query}
        return await api_request("GET", agent_path(env_id, "images", "search"), params=params, agent_token=agent_token)

    @tool(mcp)
    async def upload_image(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Upload an image to the environment.

        Note: This tool calls the upload endpoint but does NOT handle
        multipart file uploads. Use a direct API client (curl, Postman)
        with a multipart/form-data request for actual file uploads.
        """
        return await api_request("POST", agent_path(env_id, "images", "upload"), agent_token=agent_token)

    @tool(mcp)
    async def get_image_history(image_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the build history for an image."""
        return await api_request("GET", agent_path(env_id, "images", image_id, "history"), agent_token=agent_token)

    @tool(mcp)
    async def get_image_export(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Export an image by name (download its tar archive)."""
        return await api_request("GET", agent_path(env_id, "images", name, "export"), agent_token=agent_token)

    @tool(mcp)
    async def get_image_attestations(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get attestations for an image."""
        return await api_request("GET", agent_path(env_id, "images", name, "attestations"), agent_token=agent_token)

    @tool(mcp)
    async def scan_image_vulnerabilities(image_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Trigger a vulnerability scan on an image."""
        return await api_request(
            "POST",
            agent_path(env_id, "images", image_id, "vulnerabilities", "scan"),
            agent_token=agent_token,
        )

    @tool(mcp)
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

    @tool(mcp)
    async def get_vulnerability_summary(image_id: ImageRef, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get one image's vulnerability counts per severity, from its last scan."""
        full_id = await resolve_image_id(image_id, env_id, agent_token)
        return await api_request(
            "GET",
            agent_path(env_id, "images", full_id, "vulnerabilities", "summary"),
            agent_token=agent_token,
        )

    @tool(mcp)
    async def check_image_update(reference: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Check the registry for a newer version of one image (reference: repo:tag)."""
        # v3 moved the image-update routes under /images/updates and renamed the
        # reference query parameter to `imageRef`.
        params = {"imageRef": reference}
        return await api_request("GET", agent_path(env_id, "images", "updates", "check"), params=params, agent_token=agent_token)

    @tool(mcp)
    async def check_all_image_updates(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Check for updates on all images in the environment."""
        # POST /images/updates/check?action=all — a batch body (`imageRefs`) is
        # only needed for action=batch.
        params = {"action": "all"}
        return await api_request("POST", agent_path(env_id, "images", "updates", "check"), params=params, agent_token=agent_token)

    @tool(mcp)
    async def get_image_update_summary(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get a summary of available image updates."""
        return await api_request("GET", agent_path(env_id, "images", "updates", "summary"), agent_token=agent_token)
