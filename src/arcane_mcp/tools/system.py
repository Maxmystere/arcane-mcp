"""System-level tools: Docker info, health, prune, upgrade and the bulk container actions.

``prune_system`` — what the request means (``PruneAllRequest``, checked in
``backend/internal/system/children/prune/service.go`` of Arcane v3.1.1):

* each category is an object ``{"mode": ...}``; a category that is left out is
  not touched.  The tool never sends ``images: all`` or a volume mode unless
  asked: the defaults are stopped containers, **dangling** images and unused
  networks;
* ``POST .../system/prune`` starts a background activity and answers at once
  with ``{"success": true, "activityId": ...}`` — what was removed is in that
  activity (``get_activity``), not in the tool result;
* no dry-run exists on the API.  ``dry_run=True`` (the default) builds the
  preview from GETs: the lists of stopped containers, unused images, unused
  volumes and unused networks, and ``GET .../system/df`` for sizes.  It is an
  estimate — nothing locks the state between preview and prune — and the build
  cache has no list endpoint, only a size.

The bulk container actions show how many containers they would touch before
they ask for confirmation (not in ``none`` mode, where nobody reads a preview).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import ToolFailure, agent_path, api_request, try_api_request
from ..listing import clip, fetch_list, nested, pick, short_id
from ..previews import (
    ANONYMOUS_VOLUME_LABEL,
    ESTIMATE_NOTE,
    PREVIEW_ITEMS,
    byte_count,
    category,
    container_name,
    human_size,
    image_tags,
    is_dangling_image,
    is_predefined_network,
    one_line,
    scan,
)
from ..safety import preview_wanted, propose_operation, tool

#: States ``docker container prune`` removes.  Arcane's ``status=stopped`` filter
#: means "not running", which would include paused and restarting containers.
PRUNABLE_STATES = "exited,created,dead"

_CASCADE = (
    "Arcane removes the stopped containers first: images, volumes and networks used only by them become unused in the "
    "same run and are removed too, so those counts are minimums."
)


def _volumes_of(containers: list[dict[str, Any]], mode: str) -> list[str]:
    """Names of the volumes the given (stopped) containers mount and that prune mode ``mode`` may delete.

    ``runSystemPrune`` (prune/service.go) prunes containers first and plans the
    volumes afterwards, so a volume that only a stopped container holds is
    gone in the same run.  The container list names each mount; whether
    another container shares the volume is not known here, hence "may".
    A 64-digit hex name is how Docker names an anonymous volume.
    """
    names: list[str] = []
    for item in containers:
        for mount in item.get("mounts") or []:
            name = mount.get("name") if isinstance(mount, dict) and mount.get("type") == "volume" else None
            if not isinstance(name, str) or not name or name in names:
                continue
            anonymous = len(name) == 64 and all(char in "0123456789abcdef" for char in name)
            if mode == "all" or anonymous:
                names.append(name)
    return names


def _container_row(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if item.get("id"):
        out["id"] = short_id(item["id"])
    name = container_name(item)
    if name:
        out["name"] = name
    out.update(pick(item, "image", "state", "status"))
    return out


def _image_row(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if item.get("id"):
        out["id"] = short_id(item["id"])
    tags = image_tags(item)
    if tags:
        out["tags"] = tags[:3]
    out.update(pick(item, "size"))
    return out


async def _prune_preview(body: dict[str, dict[str, str]], env_id: str, agent_token: str | None) -> dict[str, Any]:
    """What ``POST .../system/prune`` with ``body`` would remove right now.  GET requests only.

    One :func:`arcane_mcp.previews.category` per selected kind, each with a
    one-line ``summary`` (the line a confirmation shows).
    """
    usage, usage_failure = await try_api_request("GET", agent_path(env_id, "system", "df"), agent_token=agent_token)
    sizes = nested(usage, "data")
    sizes = sizes if isinstance(sizes, dict) else {}
    would: dict[str, Any] = {}
    notes: list[str] = []
    stopped: list[dict[str, Any]] = []
    if usage_failure is not None:
        notes.append(f"Sizes are incomplete: {usage_failure.message}")

    if "containers" in body:
        # Docker's prune does not know Arcane's "hidden" / "internal" marks: list those too.
        params = {"status": PRUNABLE_STATES, "includeInternal": True, "includeHidden": True}
        found, more = await scan(agent_path(env_id, "containers"), params, agent_token)
        stopped = found
        rows = [_container_row(item) for item in found]
        would["containers"] = category(rows, incomplete=more, size=byte_count(sizes.get("stoppedContainersBytes")), mode="stopped")

    if "images" in body:
        mode = body["images"]["mode"]
        found, more = await scan(agent_path(env_id, "images"), {"inUse": "false"}, agent_token)
        unused = [item for item in found if mode == "all" or is_dangling_image(item)]
        if mode == "all":
            size = byte_count(sizes.get("unusedImagesBytes"))
        else:
            # No server-side total for dangling images only: the sum of their sizes, shared layers counted in full.
            size = sum(byte_count(item.get("size")) or 0 for item in unused)
        would["images"] = category([_image_row(item) for item in unused], incomplete=more or bool(stopped), size=size, mode=mode)

    if "volumes" in body:
        mode = body["volumes"]["mode"]
        params = {"inUse": "false", "label": ANONYMOUS_VOLUME_LABEL if mode == "anonymous" else None}
        found, more = await scan(agent_path(env_id, "volumes"), params, agent_token)
        if mode == "all":
            size = byte_count(sizes.get("unusedVolumesBytes"))
        else:
            known = [value for value in (byte_count(item.get("size")) for item in found) if value is not None]
            size = sum(known) if known else None
        would["volumes"] = category(
            [pick(item, "name", "driver", "size") for item in found], incomplete=more or bool(stopped), size=size, mode=mode
        )
        listed = {item.get("name") for item in found}
        at_risk = [name for name in _volumes_of(stopped, mode) if name not in listed]
        if at_risk:
            # Not counted above (they are in use by a stopped container right now), but deleted in the same run.
            would["volumes"]["also_removed_with_their_containers"] = [clip(name, 80) for name in at_risk[:PREVIEW_ITEMS]]
            if len(at_risk) > PREVIEW_ITEMS:
                would["volumes"]["also_removed_omitted"] = len(at_risk) - PREVIEW_ITEMS

    if "networks" in body:
        found, more = await scan(agent_path(env_id, "networks"), {"inUse": "false"}, agent_token)
        rows = [
            {**({"id": short_id(item["id"])} if item.get("id") else {}), **pick(item, "name", "driver")}
            for item in found
            if not is_predefined_network(item)
        ]
        would["networks"] = category(rows, incomplete=more or bool(stopped), mode="unused")

    for name, entry in would.items():
        entry["summary"] = one_line(entry, label="tags" if name == "images" else "name")
        also = entry.get("also_removed_with_their_containers")
        if also:
            more_names = ", ..." if len(also) > 3 or entry.get("also_removed_omitted") else ""
            entry["summary"] += (
                f"; plus the volumes of the stopped containers unless another container uses them: {', '.join(also[:3])}{more_names}"
            )
    cascade = bool(stopped) and any(kind in would for kind in ("images", "volumes", "networks"))
    if cascade:
        notes.append(_CASCADE)

    if "buildCache" in body:
        size = byte_count(sizes.get("buildCacheBytes"))
        entry = {"mode": body["buildCache"]["mode"]}
        if size is not None:
            entry["reclaimable_bytes"] = size
            entry["reclaimable"] = human_size(size)
        entry["summary"] = f"up to {human_size(size)}" if size is not None else "size unknown"
        entry["note"] = "Arcane has no list of build cache records: only the size of the unused ones is known."
        would["build_cache"] = entry

    known_sizes = [entry["reclaimable_bytes"] for entry in would.values() if "reclaimable_bytes" in entry]
    preview: dict[str, Any] = {"would_remove": would}
    if known_sizes:
        preview["reclaimable_bytes"] = sum(known_sizes)
        preview["reclaimable"] = human_size(sum(known_sizes))
    preview["notes"] = [ESTIMATE_NOTE, *notes]
    preview["cascade"] = cascade
    return preview


async def _containers_in(states: str, env_id: str, agent_token: str | None) -> dict[str, Any]:
    """Preview of a bulk container action: how many containers are in ``states`` now, and the first names."""
    found = await fetch_list(
        agent_path(env_id, "containers"),
        params={"status": states, "includeHidden": True},  # hidden containers are started / stopped as well
        limit=PREVIEW_ITEMS,
        compact=_container_row,
        apply_budget=False,
        agent_token=agent_token,
    )
    names = [str(row.get("name") or row.get("id") or "?") for row in found["items"] if isinstance(row, dict)]
    total = found["total"] if isinstance(found["total"], int) else len(names)
    return {"count": total, "containers": names, **({"containers_omitted": total - len(names)} if total > len(names) else {})}


async def _bulk_extra(what: str, states: str, env_id: str, agent_token: str | None) -> tuple[str, dict[str, Any]]:
    """``(sentence for the warning, extra for the proposal)``; nothing is fetched when nobody would read it."""
    if not preview_wanted():
        return "", {}
    preview = await _containers_in(states, env_id, agent_token)
    return f" Right now that is {preview['count']} {what} container(s).", preview


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def get_docker_info(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the Docker daemon's information for an environment (version, counts, storage driver, resources)."""
        return await api_request("GET", agent_path(env_id, "system", "docker", "info"), agent_token=agent_token)

    @tool(mcp)
    async def get_docker_version(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get Docker version for the given environment."""
        return await api_request("GET", agent_path(env_id, "version"), agent_token=agent_token)

    @tool(mcp)
    async def prune_system(
        containers: Annotated[bool, Field(description="Remove stopped containers (exited, created, dead).")] = True,
        images: Annotated[
            Literal["dangling", "all", "none"],
            Field(description="dangling: only untagged images no container uses. all: every image no container uses. none: keep images."),
        ] = "dangling",
        volumes: Annotated[
            Literal["anonymous", "all", "none"],
            Field(
                description="none: keep volumes. anonymous: unused unnamed volumes. all: every unused volume, named ones too (data loss)."
            ),
        ] = "none",
        networks: Annotated[bool, Field(description="Remove networks no container is attached to.")] = True,
        build_cache: Annotated[
            Literal["unused", "all", "none"],
            Field(description="none: keep the build cache. unused: records not in use. all: the whole cache."),
        ] = "none",
        env_id: str = "0",
        agent_token: str | None = None,
        dry_run: Annotated[
            bool, Field(description="true: only report what would be removed. false: prune (asks for confirmation).")
        ] = True,
    ) -> Any:
        """Prune unused Docker resources; by default a dry run that lists what would be removed and how much space it frees.

        The real prune runs in the background: the result carries an activityId for get_activity.
        """
        body: dict[str, dict[str, str]] = {}
        if containers:
            body["containers"] = {"mode": "stopped"}
        if images != "none":
            body["images"] = {"mode": images}
        if volumes != "none":
            body["volumes"] = {"mode": volumes}
        if networks:
            body["networks"] = {"mode": "unused"}
        if build_cache != "none":
            body["buildCache"] = {"mode": build_cache}
        endpoint = agent_path(env_id, "system", "prune")
        if not body:
            raise ToolFailure(
                "Nothing is selected to prune.", hint="Enable at least one of containers, images, volumes, networks, build_cache."
            )
        target = f"system:{env_id}"
        if dry_run:
            preview = await _prune_preview(body, env_id, agent_token)
            preview.pop("cascade")
            return {
                "dry_run": True,
                "action": "prune_system",
                "target": target,
                **preview,
                "next_step": "Nothing was removed. Call again with dry_run=false and the same arguments to prune.",
            }
        extra: dict[str, Any] = {}
        cascade = ""
        if preview_wanted():  # whoever approves sees one line per category
            preview = await _prune_preview(body, env_id, agent_token)
            extra = {"would_remove": {name: entry["summary"] for name, entry in preview["would_remove"].items()}}
            if "reclaimable" in preview:
                extra["reclaimable"] = preview["reclaimable"]
            if preview["cascade"]:
                cascade = f" {_CASCADE}"
                if body.get("volumes", {}).get("mode") == "all":
                    cascade += " With volumes=all that includes the named data volumes of stopped containers."
        selected = ", ".join(f"{name} ({options['mode']})" for name, options in body.items())
        return await propose_operation(
            action="prune_system",
            target=target,
            endpoint=endpoint,
            method="POST",
            body=body,
            env_id=env_id,
            agent_token=agent_token,
            warning=f"Destructive: permanently removes unused Docker resources in environment {env_id}: {selected}.{cascade} "
            "Runs in the background; the outcome is in the activity the result names.",
            extra=extra,
        )

    @tool(mcp)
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

    @tool(mcp)
    async def check_system_upgrade(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Check if a system upgrade is available for the given environment."""
        return await api_request("GET", agent_path(env_id, "system", "upgrade", "check"), agent_token=agent_token)

    @tool(mcp)
    async def trigger_upgrade(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Upgrade Arcane itself to the newest version (it restarts). Asks for confirmation."""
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
            warning=f"Destructive: upgrades Arcane in environment {env_id}. Its container is replaced and the API is "
            "unavailable while it restarts; there is no downgrade through this server.",
        )

    @tool(mcp)
    async def start_all_containers(
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Start every container that is not running (exited or created). Asks for confirmation."""
        endpoint = agent_path(env_id, "system", "containers")
        now, extra = await _bulk_extra("exited or created", "exited,created", env_id, agent_token)
        return await propose_operation(
            action="start_all_containers",
            target=f"system:{env_id}",
            endpoint=endpoint,
            method="POST",
            params={"action": "startall"},
            env_id=env_id,
            agent_token=agent_token,
            warning=f"Starts every exited or created container in environment {env_id}, also ones that were stopped on purpose.{now}",
            extra=extra,
        )

    @tool(mcp)
    async def start_stopped_containers(
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Start every exited container (not ones that were created but never started). Asks for confirmation."""
        endpoint = agent_path(env_id, "system", "containers")
        now, extra = await _bulk_extra("exited", "exited", env_id, agent_token)
        return await propose_operation(
            action="start_stopped_containers",
            target=f"system:{env_id}",
            endpoint=endpoint,
            method="POST",
            params={"action": "startstopped"},
            env_id=env_id,
            agent_token=agent_token,
            warning=f"Starts every exited container in environment {env_id}, also ones that were stopped on purpose.{now}",
            extra=extra,
        )

    @tool(mcp)
    async def stop_all_containers(
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Stop every container in the environment except Arcane's own. Asks for confirmation."""
        endpoint = agent_path(env_id, "system", "containers")
        now, extra = await _bulk_extra("running", "running", env_id, agent_token)
        return await propose_operation(
            action="stop_all_containers",
            target=f"system:{env_id}",
            endpoint=endpoint,
            method="POST",
            params={"action": "stopall"},
            env_id=env_id,
            agent_token=agent_token,
            warning=f"Destructive: stops every container in environment {env_id} except Arcane's own; every service on it goes down.{now}",
            extra=extra,
        )
