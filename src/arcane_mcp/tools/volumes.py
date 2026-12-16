"""Volume management tools (Arcane v3).

Every route here was checked against the v3.1 ``/api/openapi.json`` spec:

* the collection and per-volume reads are unchanged;
* ``list_volumes`` / ``list_volume_backups`` go through
  :func:`arcane_mcp.listing.fetch_list`: server-side filters, at most ``limit``
  items, compact records unless ``detail=True``.  The backups list reports
  ``totalItems = -1`` unless ``includeTotal=true`` is sent, so it is;
* restore moved from ``POST /volumes/{name}/backups/{id}/restore`` onto a query
  action: ``POST /volumes/{name}/backups/{id}?action=restore``;
* ``DELETE /volumes/{name}`` takes ``force`` as a *query* parameter, not a body;
* the v2 file browser (``/volumes/{name}/browse*``) is gone. Reads live on the
  workspace API (``GET /volumes/{name}/workspace`` and
  ``.../workspace/file``); writes need a workspace manifest
  (``PATCH /volumes/{name}/workspace``) that this server does not implement yet,
  so ``create_volume_directory`` / ``upload_to_volume`` / ``delete_volume_file``
  answer with an explicit "not supported" notice and send no request.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_request, handle_api_errors
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick
from ..safety import ToolClass, propose_operation

_WORKSPACE_WRITE_REASON = (
    "Arcane v3 removed the volume file-browser write routes. Creating, uploading and "
    "deleting files inside a volume now requires a workspace manifest: a "
    "PATCH /volumes/{volumeName}/workspace request with a JSON `manifest` part (and, for "
    "uploads, multipart `files` parts referenced by the manifest). This server does not "
    "implement that manifest yet."
)


def _labels_to_dict(labels: str | None) -> dict[str, str] | None:
    """Parse ``"a=1,b=2"`` into the ``{key: value}`` map v3's Volume schema expects."""
    if not labels:
        return None
    parsed: dict[str, str] = {}
    for pair in labels.split(","):
        pair = pair.strip()
        if not pair:
            continue
        key, _, value = pair.partition("=")
        parsed[key.strip()] = value.strip()
    return parsed or None


def _volume_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact volume: ``name``, ``driver``, ``inUse`` and ``size`` when Arcane has computed one.

    ``Volume.size`` is always serialised and is ``0`` until the size cache is
    filled (``usageData.size`` is Docker's own figure, ``-1`` when unknown), so
    only a positive number is reported as a size.
    """
    out = pick(item, "name", "driver", "inUse")
    for size in (item.get("size"), nested(item, "usageData", "size")):
        if isinstance(size, int) and not isinstance(size, bool) and size > 0:
            out["size"] = size
            break
    return out


def _size_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``VolumeSizeInfo``: the environment fields repeat on every row and are dropped."""
    return pick(item, "name", "size", "refCount")


def _backup_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact volume backup; ``error`` (clipped) only when the backup failed."""
    out = pick(item, "id", "volumeName", "createdAt", "status", "size", "type")
    error = clip(item.get("error"))
    if error:
        out["error"] = error
    return out


def _unsupported_workspace_write(action: str, target: str, alternative: str) -> dict[str, Any]:
    """Uniform 'not supported on v3' answer. Sends no HTTP request and mints no token."""
    return {
        "error": "not_supported",
        "supported": False,
        "action": action,
        "target": target,
        "reason": _WORKSPACE_WRITE_REASON,
        "alternative": alternative,
        "warning": "No request was sent. Do not retry this tool expecting a different result.",
    }


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_volumes(
        env_id: str = "0",
        search: Annotated[str | None, Field(description="Substring of the name, driver, mountpoint or scope.")] = None,
        in_use: Annotated[bool | None, Field(description="true: mounted by a container; false: unused (prune candidates).")] = None,
        label: Annotated[
            str | None, Field(description='Volume label, "key" or "key=value", e.g. com.docker.compose.project=<name>.')
        ] = None,
        include_internal: Annotated[bool | None, Field(description="true: also Arcane's own volumes.")] = None,
        sort: Annotated[str | None, Field(description="name, driver, mountpoint, scope, created, inUse or size.")] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List volumes (compact: name, driver, inUse, size in bytes once Arcane has computed it).

        Volumes are addressed by name in the other volume tools.
        """
        return await fetch_list(
            agent_path(env_id, "volumes"),
            params={
                "search": search,
                "inUse": in_use,
                "label": label,
                "includeInternal": include_internal,
                "sort": sort,
                "order": order,
            },
            limit=limit,
            start=start,
            compact=_volume_summary,
            detail=detail,
            extra_keys=("counts",),
            filters_hint="Filters: search, in_use, label.",
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def create_volume(
        name: str,
        driver: str = "local",
        labels: str | None = None,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Create a new volume. ``labels`` is a comma-separated ``key=value`` list."""
        body: dict[str, Any] = {"name": name, "driver": driver}
        parsed_labels = _labels_to_dict(labels)
        if parsed_labels:
            body["labels"] = parsed_labels
        return await api_request("POST", agent_path(env_id, "volumes"), json=body, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def inspect_volume(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Inspect a volume by name."""
        return await api_request("GET", agent_path(env_id, "volumes", name), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def remove_volume(
        name: str,
        force: bool = False,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Remove a volume by name. Destructive; requires confirmation token."""
        return await propose_operation(
            action="remove_volume",
            target=f"volume:{name}",
            endpoint=agent_path(env_id, "volumes", name),
            method="DELETE",
            params={"force": str(force).lower()},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def prune_volumes(env_id: str = "0", agent_token: str | None = None, dry_run: bool = True) -> Any:
        """Prune unused Docker volumes. Destructive; use dry_run=False and confirm to execute."""
        if dry_run:
            return {
                "dry_run": True,
                "warning": "Dry-run. Set dry_run=False and confirm to execute.",
                "action": "prune_volumes",
                "target": "all",
            }
        return await propose_operation(
            action="prune_volumes",
            target="all",
            endpoint=agent_path(env_id, "volumes", "prune"),
            method="POST",
            env_id=env_id,
            agent_token=agent_token,
        )

    # ── Volume counts & sizes ──────────────────────────────────────────────

    @mcp.tool()
    @handle_api_errors
    async def get_volume_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get volume counts (in use vs total) for the given environment."""
        return await api_request("GET", agent_path(env_id, "volumes", "counts"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_volume_sizes(
        env_id: str = "0",
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the disk usage of every volume (compact: name, size in bytes, refCount = containers using it)."""
        # GET /volumes/sizes takes no query parameters and returns every volume
        # (VolumeHandler.GetVolumeSizes), so the window is cut here.
        return await fetch_list(
            agent_path(env_id, "volumes", "sizes"),
            paginated=False,
            limit=limit,
            start=start,
            compact=_size_summary,
            detail=detail,
            filters_hint="For the largest volumes use list_volumes(sort='size', order='desc').",
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_volume_usage(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get disk usage for a specific volume."""
        return await api_request("GET", agent_path(env_id, "volumes", name, "usage"), agent_token=agent_token)

    # ── Volume backups ─────────────────────────────────────────────────────

    @mcp.tool()
    @handle_api_errors
    async def list_volume_backups(
        name: Annotated[str, Field(description="Volume name.")],
        env_id: str = "0",
        search: Annotated[str | None, Field(description='Substring of the backup id, status, trigger or error, e.g. "failed".')] = None,
        backup_type: Annotated[
            Literal["system", "volume"] | None,
            Field(description="system: made by the central backup policy; volume: made for this volume."),
        ] = None,
        sort: Annotated[
            str | None, Field(description="createdAt (default, newest first), id, size, status, trigger or destination.")
        ] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the backups of one volume, newest first (compact: id, volumeName, createdAt, status, size, type, error).

        An item's id is the `backup_id` of the restore, delete and download tools.
        """
        return await fetch_list(
            agent_path(env_id, "volumes", name, "backups"),
            params={"search": search, "type": backup_type, "sort": sort, "order": order},
            limit=limit,
            start=start,
            compact=_backup_summary,
            detail=detail,
            include_total=True,
            extra_keys=("warnings",),
            filters_hint="Filters: search, backup_type.",
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def create_volume_backup(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Create a new backup of a volume. Streams progress; returns the collected log."""
        return await api_request("POST", agent_path(env_id, "volumes", name, "backups"), stream=True, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def restore_volume_backup(
        volume_name: str,
        backup_id: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Restore a volume backup. Destructive; requires confirmation token."""
        return await propose_operation(
            action="restore_volume_backup",
            target=f"volume:{volume_name}/backup:{backup_id}",
            endpoint=agent_path(env_id, "volumes", volume_name, "backups", backup_id),
            method="POST",
            params={"action": "restore"},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def delete_volume_backup(
        backup_id: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Delete a volume backup. Destructive; requires confirmation token."""
        return await propose_operation(
            action="delete_volume_backup",
            target=f"backup:{backup_id}",
            endpoint=agent_path(env_id, "volumes", "backups", backup_id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def download_volume_backup(backup_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Download a volume backup."""
        return await api_request("GET", agent_path(env_id, "volumes", "backups", backup_id, "download"), agent_token=agent_token)

    # ── Volume workspace (read side of the v2 file browser) ────────────────

    @mcp.tool()
    @handle_api_errors
    async def browse_volume(
        name: str,
        path: str = "/",
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """List files and directories at a path inside a volume (v3 workspace tree)."""
        return await api_request(
            "GET",
            agent_path(env_id, "volumes", name, "workspace"),
            params={"path": path},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def read_volume_file(
        name: str,
        path: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Read the contents of a file inside a volume (v3 workspace file)."""
        result = await api_request(
            "GET",
            agent_path(env_id, "volumes", name, "workspace", "file"),
            params={"relativePath": path},
            agent_token=agent_token,
        )
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    async def create_volume_directory(
        name: str,
        path: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Not supported on Arcane v3: directory creation needs a workspace manifest."""
        return _unsupported_workspace_write(
            action="create_volume_directory",
            target=f"volume:{name}:{path}",
            alternative=(
                "Directories appear implicitly when a file is written into them. "
                "A future release will send PATCH /volumes/{volumeName}/workspace with a manifest."
            ),
        )

    @mcp.tool()
    async def upload_to_volume(
        name: str,
        path: str,
        content: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Not supported on Arcane v3: uploads need a workspace manifest plus file parts."""
        return _unsupported_workspace_write(
            action="upload_to_volume",
            target=f"volume:{name}:{path}",
            alternative=(
                "A future release will send PATCH /volumes/{volumeName}/workspace with a "
                "manifest entry and a multipart file part. Use the Arcane UI in the meantime."
            ),
        )

    @mcp.tool()
    async def delete_volume_file(
        name: str,
        path: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Not supported on Arcane v3: file deletion needs a workspace manifest entry."""
        return _unsupported_workspace_write(
            action="delete_volume_file",
            target=f"volume:{name}:{path}",
            alternative=(
                "A future release will send PATCH /volumes/{volumeName}/workspace with a "
                "delete entry in the manifest. Use the Arcane UI in the meantime."
            ),
        )
