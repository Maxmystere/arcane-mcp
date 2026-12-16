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

What the destructive requests do (Arcane v3.1.1, ``backend/internal/volume``):

* ``POST .../volumes/prune`` takes no options and calls Docker's ``VolumePrune``
  without ``all`` (``service.go:587-607``): on Docker 23+ that removes only
  unused **anonymous** volumes (the ones Docker labels
  ``com.docker.volume.anonymous``); unused named volumes stay, as do Arcane's
  own volumes.  There is no dry-run option, so the preview is built from
  ``GET .../volumes?inUse=false`` and is an estimate.
* ``DELETE .../volumes/{name}`` hands the name to Docker's ``VolumeRemove``
  (``service.go:520-585``); the volume's backup policies go with it.
* ``POST .../backups/{id}?action=restore`` stops the containers that use the
  volume, replaces its contents and starts them again
  (``children/backup/children/restore/service.go:103-135``).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import ToolFailure, agent_path, api_request, try_api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick, short_id
from ..previews import (
    ESTIMATE_NOTE,
    PREVIEW_SCAN,
    REPORT_ITEMS,
    byte_count,
    category,
    container_name,
    counted,
    human_size,
    is_anonymous_volume,
    scan,
)
from ..safety import (
    RevealSecrets,
    preview_wanted,
    propose_operation,
    register_executor,
    report_progress,
    secret_bearing_result,
    tool,
)

#: Most containers a ``remove_volume`` preview names.
USED_BY_ITEMS = 10
#: Containers read to turn the IDs of a volume's users into names (one request).
_CONTAINER_LOOKUP = 100
_NAMED_KEPT = (
    "{kept} unused named volume(s) stay: Arcane's volume prune only takes anonymous volumes "
    "(Docker older than 23.0 has no such distinction and prunes those too). remove_volume removes one by name."
)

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


def _volume_size(item: dict[str, Any]) -> int | None:
    """The volume's size in bytes when Arcane has one, else ``None``.

    ``Volume.size`` is always serialised and is ``0`` until the size cache is
    filled; ``usageData.Size`` is Docker's own figure (``-1`` when unknown,
    Docker's capitalised field names: ``types/volume.go:17``).  So only a
    positive number is a size — an empty volume reads as "unknown", never the
    other way round.
    """
    for size in (item.get("size"), nested(item, "usageData", "Size"), nested(item, "usageData", "size")):
        if isinstance(size, int) and not isinstance(size, bool) and size > 0:
            return size
    return None


def _volume_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact volume: ``name``, ``driver``, ``inUse`` and ``size`` when Arcane has computed one."""
    out = pick(item, "name", "driver", "inUse")
    size = _volume_size(item)
    if size is not None:
        out["size"] = size
    return out


async def _computed_sizes(env_id: str, agent_token: str | None) -> dict[str, int]:
    """``{volume name: bytes}`` from ``GET .../volumes/sizes``; empty when that (slow, optional) call fails."""
    body, _ = await try_api_request("GET", agent_path(env_id, "volumes", "sizes"), agent_token=agent_token)
    rows = nested(body, "data")
    sizes: dict[str, int] = {}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(row.get("name"), str):
            size = byte_count(row.get("size"))
            if size is not None:
                sizes[row["name"]] = size
    return sizes


async def _prune_preview(env_id: str, agent_token: str | None) -> dict[str, Any]:
    """What ``POST .../volumes/prune`` would remove right now.  GET requests only.

    Candidates are the volumes no container references (``inUse=false``;
    Arcane's own volumes are not listed and not pruned).  Of those the prune
    takes the anonymous ones; the named ones are counted as kept.
    """
    found, incomplete = await scan(agent_path(env_id, "volumes"), {"inUse": "false", "sort": "size", "order": "desc"}, agent_token)
    unused = [item for item in found if isinstance(item.get("name"), str)]
    selected = [item for item in unused if is_anonymous_volume(item)]
    notes = [ESTIMATE_NOTE]

    sizes = {item["name"]: _volume_size(item) for item in selected}
    if any(size is None for size in sizes.values()):
        computed = await _computed_sizes(env_id, agent_token)
        sizes = {name: computed.get(name) if size is None else size for name, size in sizes.items()}
    unknown = sum(1 for size in sizes.values() if size is None)
    total = sum(size for size in sizes.values() if size is not None)

    rows: list[dict[str, Any]] = []
    for item in sorted(selected, key=lambda item: sizes[item["name"]] or 0, reverse=True):
        row: dict[str, Any] = {"name": clip(item["name"], 80)}
        size = sizes[item["name"]]
        if size is not None:
            row["size"] = size
        rows.append(row)
    preview = category(rows, incomplete=incomplete, size=total)
    if incomplete:
        notes.append(f"More than {PREVIEW_SCAN} unused volumes: only the first {PREVIEW_SCAN} were looked at.")
    if unknown:
        preview["size_unknown"] = unknown
        notes.append(f"Arcane has no size for {unknown} of them, so the reclaimable size is a minimum.")
    kept = len(unused) - len(selected)
    if kept:
        preview["unused_named_volumes_kept"] = kept
        notes.append(_NAMED_KEPT.format(kept=kept))
    preview["notes"] = notes
    return preview


PRUNE_VOLUMES = "prune_volumes"


async def _run_prune_volumes(args: dict[str, Any]) -> dict[str, Any]:
    """Executor of ``prune_volumes``: one POST, answered with how many volumes went and the space freed."""
    await report_progress("Pruning unused anonymous volumes")
    body = await api_request("POST", agent_path(args["env_id"], "volumes", "prune"), agent_token=args.get("agent_token"))
    report = nested(body, "data")
    report = report if isinstance(report, dict) else {}
    deleted = [name for name in report.get("volumesDeleted") or [] if isinstance(name, str)]
    result: dict[str, Any] = {"success": True, "deleted_count": len(deleted)}
    reclaimed = byte_count(report.get("spaceReclaimed"))
    if reclaimed is not None:
        result["space_reclaimed_bytes"] = reclaimed
        result["space_reclaimed"] = human_size(reclaimed)
    result["deleted"] = [clip(name, 80) for name in deleted[:REPORT_ITEMS]]
    if len(deleted) > REPORT_ITEMS:
        result["deleted_omitted"] = len(deleted) - REPORT_ITEMS
    if report.get("activityId"):
        result["activity_id"] = report["activityId"]
    if "volumesDeleted" not in report:
        result["note"] = "Arcane's answer carried no prune report; check list_volumes(in_use=false)."
    return result


register_executor(PRUNE_VOLUMES, _run_prune_volumes)


async def _container_names(ids: list[str], env_id: str, agent_token: str | None) -> list[str]:
    """Names for the container IDs a volume reports as its users (one optional request; an unknown ID stays a short ID)."""
    body, _ = await try_api_request(
        "GET", agent_path(env_id, "containers"), params={"start": 0, "limit": _CONTAINER_LOOKUP}, agent_token=agent_token
    )
    rows = nested(body, "data")
    known: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else []:
        name = container_name(row) if isinstance(row, dict) else None
        if name and isinstance(row.get("id"), str):
            known[row["id"]] = name
    return [known.get(container_id) or str(short_id(container_id)) for container_id in ids]


async def _removal_preview(name: str, env_id: str, agent_token: str | None) -> dict[str, Any]:
    """What ``remove_volume`` is about to delete: driver, size, and the containers that reference it.  GET requests only.

    The inspect call is not optional — a volume Docker does not know is an
    error and nothing is proposed.  Size and container names are best effort.
    """
    body = await api_request("GET", agent_path(env_id, "volumes", name), agent_token=agent_token)
    volume = nested(body, "data")
    volume = volume if isinstance(volume, dict) else {}
    preview: dict[str, Any] = {"name": clip(volume.get("name") if isinstance(volume.get("name"), str) else name, 80)}
    preview.update(pick(volume, "driver"))
    size = _volume_size(volume)
    if size is None:
        size = (await _computed_sizes(env_id, agent_token)).get(name)
    if size is None:
        preview["size"] = "unknown"
    else:
        preview["size_bytes"] = size
        preview["size"] = human_size(size)
    users = [container_id for container_id in volume.get("containers") or [] if isinstance(container_id, str)]
    preview["in_use"] = bool(volume.get("inUse")) or bool(users)
    if users:
        names = await _container_names(users[:USED_BY_ITEMS], env_id, agent_token)
        preview["used_by"] = names
        if len(users) > USED_BY_ITEMS:
            preview["used_by_omitted"] = len(users) - USED_BY_ITEMS
    return preview


def _removal_warning(preview: dict[str, Any]) -> str:
    """One or two sentences for whoever approves a ``remove_volume``."""
    size = preview.get("size")
    held = "size unknown" if size == "unknown" else f"{size} of data"
    what = f"Deletes volume '{preview['name']}' and everything stored in it ({held}). Only a backup can bring it back."
    users = preview.get("used_by")
    if users:
        more = f" and {preview['used_by_omitted']} more" if preview.get("used_by_omitted") else ""
        return (
            f"{what} It is referenced by container(s) {', '.join(users)}{more}: Docker refuses to remove a volume a container still uses."
        )
    if preview.get("in_use"):
        return f"{what} A container references it: Docker refuses to remove a volume a container still uses."
    return f"{what} No container references it."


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


def _unsupported_workspace_write(action: str, target: str, alternative: str) -> ToolFailure:
    """Uniform 'not supported on v3' failure. Sends no HTTP request and creates no proposal."""
    return ToolFailure(
        f"{action} is not supported ({target}). {_WORKSPACE_WRITE_REASON}",
        hint=f"No request was sent; do not retry this tool. {alternative}",
    )


def register(mcp: FastMCP) -> None:
    @tool(mcp)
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

    @tool(mcp)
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

    @tool(mcp)
    async def inspect_volume(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Inspect a volume by name."""
        return await api_request("GET", agent_path(env_id, "volumes", name), agent_token=agent_token)

    @tool(mcp)
    async def remove_volume(
        name: Annotated[str, Field(description="Volume name, as list_volumes shows it.")],
        force: Annotated[
            bool, Field(description="Passed to Docker's volume remove; it does not detach the volume from a container.")
        ] = False,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Remove a volume and the data in it. Asks for confirmation, showing its size and the containers that use it."""
        endpoint = agent_path(env_id, "volumes", name)
        warning = f"Deletes volume '{clip(name, 80)}' and everything stored in it. Only a backup can bring it back."
        extra: dict[str, Any] = {"force": force}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            preview = await _removal_preview(name, env_id, agent_token)
            warning = _removal_warning(preview)
            extra = {"volume": preview, "force": force}
        return await propose_operation(
            action="remove_volume",
            target=f"volume:{name}",
            endpoint=endpoint,
            method="DELETE",
            params={"force": str(force).lower()},
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def prune_volumes(
        env_id: str = "0",
        agent_token: str | None = None,
        dry_run: Annotated[
            bool, Field(description="true: only report what would be removed. false: prune (asks for confirmation).")
        ] = True,
    ) -> Any:
        """Remove unused anonymous volumes; by default a dry run that lists them and the space they hold.

        Unused named volumes are never pruned (remove_volume does that). The executed prune returns deleted_count and space_reclaimed.
        """
        agent_path(env_id, "volumes", "prune")  # a bad env_id is refused here, before anything is fetched or proposed
        if dry_run:
            preview = await _prune_preview(env_id, agent_token)
            return {
                "dry_run": True,
                "action": "prune_volumes",
                **preview,
                "next_step": "Nothing was removed. Call again with dry_run=false to prune.",
            }
        warning = f"Destructive: deletes every unused anonymous volume in environment {env_id} with its data. This cannot be undone."
        extra: dict[str, Any] = {}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            preview = await _prune_preview(env_id, agent_token)
            count = counted(preview["count"], bool(preview.get("count_is_minimum")))
            warning += f" Right now that is {count} volume(s), about {preview['reclaimable']}."
            extra = {"would_remove": preview}
        return await propose_operation(
            action="prune_volumes",
            target="unused anonymous volumes",
            executor=PRUNE_VOLUMES,
            executor_args={"env_id": env_id, "agent_token": agent_token},
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    # ── Volume counts & sizes ──────────────────────────────────────────────

    @tool(mcp)
    async def get_volume_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get volume counts (in use vs total) for the given environment."""
        return await api_request("GET", agent_path(env_id, "volumes", "counts"), agent_token=agent_token)

    @tool(mcp)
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

    @tool(mcp)
    async def get_volume_usage(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get disk usage for a specific volume."""
        return await api_request("GET", agent_path(env_id, "volumes", name, "usage"), agent_token=agent_token)

    # ── Volume backups ─────────────────────────────────────────────────────

    @tool(mcp)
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

    @tool(mcp)
    async def create_volume_backup(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Create a new backup of a volume. Streams progress; returns the collected log."""
        return await api_request("POST", agent_path(env_id, "volumes", name, "backups"), stream=True, agent_token=agent_token)

    @tool(mcp)
    async def restore_volume_backup(
        volume_name: Annotated[str, Field(description="Name of the volume the backup was made of.")],
        backup_id: Annotated[str, Field(description="Backup id from list_volume_backups.")],
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Replace a volume's current contents with one of its backups. Asks for confirmation.

        Arcane stops the containers that use the volume for the restore and starts them again.
        """
        endpoint = agent_path(env_id, "volumes", volume_name, "backups", backup_id)
        shown = clip(volume_name, 80)
        warning = (
            f"Replaces everything in volume '{shown}' with backup {clip(backup_id, 80)}; what the volume holds now is lost. "
            "Containers using the volume are stopped for the restore and started again."
        )
        extra: dict[str, Any] = {}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            found = await fetch_list(
                agent_path(env_id, "volumes", volume_name, "backups"),
                params={"search": backup_id},
                limit=20,
                detail=True,
                apply_budget=False,
                agent_token=agent_token,
            )
            row = next((item for item in found["items"] if isinstance(item, dict) and item.get("id") == backup_id), None)
            if row is None:
                extra = {"backup": f"not found in the backup list of volume '{shown}'; check list_volume_backups"}
            else:
                extra = {"backup": _backup_summary(row)}
        return await propose_operation(
            action="restore_volume_backup",
            target=f"volume:{volume_name}/backup:{backup_id}",
            endpoint=endpoint,
            method="POST",
            params={"action": "restore"},
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def delete_volume_backup(
        backup_id: Annotated[str, Field(description="Backup id from list_volume_backups.")],
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Delete one volume backup for good; the volume itself is not touched. Asks for confirmation."""
        return await propose_operation(
            action="delete_volume_backup",
            target=f"backup:{backup_id}",
            endpoint=agent_path(env_id, "volumes", "backups", backup_id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
            warning=f"Deletes volume backup {clip(backup_id, 80)} for good; this cannot be undone. The volume is not touched.",
        )

    @tool(mcp)
    async def download_volume_backup(backup_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Download a volume backup."""
        return await api_request("GET", agent_path(env_id, "volumes", "backups", backup_id, "download"), agent_token=agent_token)

    # ── Volume workspace (read side of the v2 file browser) ────────────────

    @tool(mcp)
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

    @tool(mcp)
    async def read_volume_file(
        name: str,
        path: str,
        env_id: str = "0",
        reveal_secrets: RevealSecrets = False,
        agent_token: str | None = None,
    ) -> Any:
        """Read a file inside a volume. Values of secret-looking NAME=value / NAME: value lines are redacted."""
        result = await api_request(
            "GET",
            agent_path(env_id, "volumes", name, "workspace", "file"),
            params={"relativePath": path},
            agent_token=agent_token,
        )
        return secret_bearing_result(result, reveal=reveal_secrets, action="read_volume_file", target=f"volume:{name}", env_id=env_id)

    @tool(mcp)
    async def create_volume_directory(
        name: str,
        path: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Not supported on Arcane v3: directory creation needs a workspace manifest."""
        raise _unsupported_workspace_write(
            action="create_volume_directory",
            target=f"volume:{name}:{path}",
            alternative=(
                "Directories appear implicitly when a file is written into them. "
                "A future release will send PATCH /volumes/{volumeName}/workspace with a manifest."
            ),
        )

    @tool(mcp)
    async def upload_to_volume(
        name: str,
        path: str,
        content: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Not supported on Arcane v3: uploads need a workspace manifest plus file parts."""
        raise _unsupported_workspace_write(
            action="upload_to_volume",
            target=f"volume:{name}:{path}",
            alternative=(
                "A future release will send PATCH /volumes/{volumeName}/workspace with a "
                "manifest entry and a multipart file part. Use the Arcane UI in the meantime."
            ),
        )

    @tool(mcp)
    async def delete_volume_file(
        name: str,
        path: str,
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Not supported on Arcane v3: file deletion needs a workspace manifest entry."""
        raise _unsupported_workspace_write(
            action="delete_volume_file",
            target=f"volume:{name}:{path}",
            alternative=(
                "A future release will send PATCH /volumes/{volumeName}/workspace with a "
                "delete entry in the manifest. Use the Arcane UI in the meantime."
            ),
        )
