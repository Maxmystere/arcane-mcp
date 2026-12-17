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

Secrets: a container's ``config.env`` and labels routinely hold credentials.
``inspect_container`` and ``list_containers(detail=True)`` return them masked
(:func:`arcane_mcp.safety.secret_bearing_result`, ``fetch_list``); ``inspect_container(reveal_secrets=True)``
returns the values and is written to the audit log.  ``redeploy_container``
answers with the new container's full details, so it runs as a named executor
that returns a compact summary instead.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import DEFAULT_ENV_ID, ToolFailure, agent_path, api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, labels_to_dict, nested, pick, short_id, split_command
from ..safety import RevealSecrets, preview_wanted, propose_operation, register_executor, secret_bearing_result, tool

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


def _details_summary(details: Any) -> dict[str, Any]:
    """Compact ``ContainerDetails``: short id, name, image, state, compose project/service."""
    if not isinstance(details, dict):
        return {}
    out: dict[str, Any] = {}
    if details.get("id"):
        out["id"] = short_id(details["id"])
    name = details.get("name")
    if isinstance(name, str) and name:
        out["name"] = name.removeprefix("/")
    out.update(pick(details, "image"))
    state = nested(details, "state", "status")
    if state:
        out["state"] = state
    project = nested(details, "composeInfo", "projectName") or nested(details, "labels", COMPOSE_PROJECT_LABEL)
    if project:
        out["project"] = project
    service = nested(details, "composeInfo", "serviceName") or nested(details, "labels", COMPOSE_SERVICE_LABEL)
    if service:
        out["service"] = service
    return out


async def _lookup(container: str, env_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """One inspect call: ``(full Docker ID, compact summary, full details)``.

    What a gated tool shows before it acts, and the ID for the endpoints that
    match IDs only.  An unknown container is the inspect request's 404, so
    nothing is proposed for it; an answer without an ID keeps the reference.
    """
    body = await api_request("GET", agent_path(env_id, "containers", container))
    details = nested(body, "data")
    details = details if isinstance(details, dict) else {}
    found = details.get("id")
    return (found if isinstance(found, str) and found else container), _details_summary(details), details


def _label(container: str, summary: dict[str, Any]) -> str:
    """``'web' (1a2b3c4d5e6f)`` for a warning text; the bare reference when the lookup told nothing."""
    name, found = summary.get("name"), summary.get("id")
    if name and found:
        return f"'{clip(name, 80)}' ({clip(found, 80)})"
    return f"'{clip(name or found or container, 80)}'"


async def _shown(container: str, env_id: str) -> tuple[str, dict[str, Any]]:
    """``(label for the warning, extra for the proposal)`` of a tool that takes the reference as it is.

    One inspect call when somebody will read the result (an unknown container
    is then that request's 404 and nothing is proposed); none in ``none`` mode,
    where the tool sends exactly its one changing request.
    """
    if not preview_wanted():
        return f"'{clip(container, 80)}'", {}
    _, summary, _ = await _lookup(container, env_id)
    return _label(container, summary), {"container": summary}


REDEPLOY_CONTAINER = "redeploy_container"
#: What Docker accepts as a kill signal: a name with or without SIG (``SIGRTMIN+3``), or a number.
_SIGNAL = re.compile(r"(?:SIG)?[A-Za-z][A-Za-z0-9+-]{1,15}|[0-9]{1,3}")


async def _run_redeploy_container(args: dict[str, Any]) -> dict[str, Any]:
    """Executor of ``redeploy_container``: one POST, answered with a compact summary.

    The endpoint returns the new container's ``ContainerDetails`` — env vars
    included — which must not reach the model unmasked, and is far more than
    "it worked, this is the new container" needs.
    """
    body = await api_request(
        "POST",
        agent_path(args["env_id"], "containers", args["container_id"], "redeploy"),
    )
    result: dict[str, Any] = {"success": True, "replaced": short_id(args["container_id"])}
    summary = _details_summary(nested(body, "data"))
    if summary:
        result["container"] = summary
    return result


register_executor(REDEPLOY_CONTAINER, _run_redeploy_container)


def _environment(env: list[str] | dict[str, str] | None) -> list[str]:
    """Arcane's ``environment``: a list of ``KEY=value`` strings, from that list or from a ``{KEY: value}`` map."""
    if not env:
        return []
    entries = [f"{key}={value}" for key, value in env.items()] if isinstance(env, dict) else list(env)
    for entry in entries:
        key, separator, _ = entry.partition("=")
        if not separator or not key.strip():
            # The value may be a secret: name the variable, never the entry.
            raise ToolFailure(
                f"env entry {clip(key, 40)!r} has no '='." if not separator else "An env entry has no variable name before '='.",
                hint="Nothing was sent. Write each variable as NAME=value.",
            )
    return entries


_STUB_HINT = "No request was sent; do not retry this tool. Use SSH to the Docker host instead."


def register(mcp: FastMCP) -> None:
    """Register all container tools."""

    @tool(mcp)
    async def list_containers(
        env_id: str = DEFAULT_ENV_ID,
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
    ) -> Any:
        """List containers, running and stopped (compact: id, name, image, state, status, project, service, hasUpdate).

        An item's id or name is the `container` argument of the other container tools.
        """
        if project is not None and label is not None:
            raise ValueError("Use either project or label, not both: Arcane filters on one label only.")
        if project is not None:
            # v3.1.1 has no project parameter on this list; the compose project is a container label.
            label = f"{COMPOSE_PROJECT_LABEL}={project}"
        listing = await fetch_list(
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
        )
        return listing

    @tool(mcp)
    async def inspect_container(
        container: Container,
        env_id: str = DEFAULT_ENV_ID,
        reveal_secrets: RevealSecrets = False,
    ) -> Any:
        """Get one container's full details: config, env vars, labels, mounts, networks, state. Secret values are redacted."""
        result = await api_request("GET", agent_path(env_id, "containers", container))
        return secret_bearing_result(result, reveal=reveal_secrets, action="inspect_container", target=container, env_id=env_id)

    @tool(mcp)
    async def start_container(container: Container, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Start a stopped container."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "start"})

    @tool(mcp)
    async def stop_container(container: Container, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Stop a running container gracefully (Docker's stop timeout applies, 10 s unless the container sets one)."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "stop"})

    @tool(mcp)
    async def restart_container(container: Container, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Restart a running container."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "restart"})

    @tool(mcp)
    async def remove_container(
        container: Container,
        force: Annotated[bool, Field(description="true: also remove a running container (it is killed first).")] = False,
        env_id: str = DEFAULT_ENV_ID,
    ) -> Any:
        """Remove a container. Asks for confirmation."""
        endpoint = agent_path(env_id, "containers", container)
        label, extra = await _shown(container, env_id)
        warning = f"Destructive: removes container {label}; everything written inside it outside its volumes is lost."
        if nested(extra, "container", "state") == "running":
            warning += " It is running" + (" and force=true stops it first." if force else ": Docker refuses that unless force=true.")
        return await propose_operation(
            action="remove_container",
            target=container,
            endpoint=endpoint,
            method="DELETE",
            params={"force": str(force).lower()},
            env_id=env_id,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def create_container(
        image: Annotated[str, Field(description="Image reference, e.g. nginx:1.27; pulled when it is not on the host.")],
        name: Annotated[str, Field(description="Name of the new container.")],
        env_id: str = DEFAULT_ENV_ID,
        command: Annotated[
            str | None,
            Field(description="Command line replacing the image's CMD; split like a shell does: quote arguments with spaces."),
        ] = None,
        env: Annotated[
            list[str] | dict[str, str] | None, Field(description='Environment variables: ["KEY=value", ...] or {"KEY": "value"}.')
        ] = None,
        labels: Annotated[dict[str, str] | str | None, Field(description='Labels: {"key": "value"} or "a=1,b=2".')] = None,
    ) -> Any:
        """Create a container from an image and start it (Arcane starts every container it creates)."""
        payload: dict[str, Any] = {"image": image, "name": name}
        if command and command.strip():
            payload["command"] = split_command(command)
        environment = _environment(env)
        if environment:
            payload["environment"] = environment
        label_map = labels_to_dict(labels)
        if label_map:
            payload["labels"] = label_map
        return await api_request("POST", agent_path(env_id, "containers"), json=payload)

    @tool(mcp)
    async def exec_in_container(container: Container, command: str, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Not supported: Arcane's API has no exec endpoint (websocket only). Always fails; use SSH to the Docker host."""
        raise ToolFailure("Arcane API does not expose a container exec endpoint.", hint=_STUB_HINT)

    @tool(mcp)
    async def get_container_logs(container: Container, tail: int = 100, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Not supported yet: Arcane offers container logs only as a file download. Always fails; use SSH to the Docker host."""
        raise ToolFailure("Logs endpoint not available in Arcane API (only a /logs/download file).", hint=_STUB_HINT)

    @tool(mcp)
    async def get_container_stats(container: Container, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Not supported: Arcane's API has no stats endpoint (websocket only). Always fails; use SSH to the Docker host."""
        raise ToolFailure("Stats endpoint not available in Arcane API.", hint=_STUB_HINT)

    @tool(mcp)
    async def kill_container(
        container: Container,
        signal: Annotated[str | None, Field(description='Signal to send, e.g. "SIGTERM"; default SIGKILL.')] = None,
        env_id: str = DEFAULT_ENV_ID,
    ) -> Any:
        """Force-kill a running container (SIGKILL). Asks for confirmation."""
        params = {"action": "kill"}
        if signal:
            # The signal is shown to whoever approves ("sends SIGHUP to ..."): only a signal can stand there.
            if _SIGNAL.fullmatch(signal) is None:
                raise ToolFailure(
                    "signal must be a signal name or number, e.g. SIGTERM, HUP or 9.",
                    hint="Nothing was sent. Leave signal out for SIGKILL.",
                )
            params["signal"] = signal
        endpoint = agent_path(env_id, "containers", container)
        label, extra = await _shown(container, env_id)
        return await propose_operation(
            action="kill_container",
            target=container,
            endpoint=endpoint,
            method="POST",
            params=params,
            env_id=env_id,
            warning=f"Destructive: sends {signal or 'SIGKILL'} to container {label}; its process gets no chance to shut down cleanly "
            "(unsaved state is lost, a restart policy may start it again).",
            extra=extra,
        )

    @tool(mcp)
    async def pause_container(container: Container, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Pause a running container (freeze its processes)."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "pause"})

    @tool(mcp)
    async def unpause_container(container: Container, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Unpause a paused container."""
        return await api_request("POST", agent_path(env_id, "containers", container), params={"action": "unpause"})

    @tool(mcp)
    async def redeploy_container(container: Container, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Pull a container's image, remove the container and create it again with the same configuration. Asks for confirmation."""
        container_id, summary, _ = await _lookup(container, env_id)
        agent_path(env_id, "containers", container_id, "redeploy")  # a bad segment is refused here, before anything is proposed
        return await propose_operation(
            action="redeploy_container",
            target=container_id,
            executor=REDEPLOY_CONTAINER,
            executor_args={"env_id": env_id, "container_id": container_id},
            env_id=env_id,
            warning=f"Destructive: pulls the image of container {_label(container, summary)}, removes the container and creates it again "
            "with the same configuration. Everything written inside the container outside its volumes is lost; it is down meanwhile.",
            extra={"container": summary},
        )

    @tool(mcp)
    async def commit_container(
        container: Container,
        repository: Annotated[str, Field(description='Repository (name) of the new image, e.g. "web-snapshot".')],
        tag: Annotated[str, Field(description="Tag of the new image.")] = "latest",
        env_id: str = DEFAULT_ENV_ID,
    ) -> Any:
        """Save a container's current filesystem as a new image; the container is paused while Docker copies it."""
        if not repository.strip():
            raise ToolFailure("repository must not be empty.", hint="Nothing was sent. Name the new image, e.g. repository='web-snapshot'.")
        payload = {"repository": repository.strip(), "tag": tag.strip() or "latest"}
        return await api_request("POST", agent_path(env_id, "containers", container, "commit"), json=payload)

    @tool(mcp)
    async def update_container(container: Container, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Pull the newest image for one container and recreate the container on it. Asks for confirmation."""
        # The update endpoint only matches IDs (module docstring), so a name is looked up first.
        container_id, summary, details = await _lookup(container, env_id)
        info = details.get("updateInfo")
        update = pick(info, "hasUpdate", "currentVersion", "latestVersion", "updateType") if isinstance(info, dict) else {}
        return await propose_operation(
            action="update_container",
            target=container_id,
            endpoint=agent_path(env_id, "containers", container_id, "update"),
            method="POST",
            env_id=env_id,
            warning=f"Destructive: pulls the newest image for container {_label(container, summary)} and recreates the container on it. "
            "Everything written inside the container outside its volumes is lost; it is down meanwhile.",
            extra={"container": summary, "update": update},
        )

    @tool(mcp)
    async def set_container_auto_update(
        container: Container,
        enabled: Annotated[bool, Field(description="false: Arcane's updater skips this container.")],
        env_id: str = DEFAULT_ENV_ID,
    ) -> Any:
        """Enable or disable automatic updates for a container."""
        payload = {"enabled": enabled}
        return await api_request("PUT", agent_path(env_id, "containers", container, "autoupdate"), json=payload)

    @tool(mcp)
    async def get_container_counts(env_id: str = DEFAULT_ENV_ID) -> Any:
        """Get container counts by status (running, stopped, paused, etc.)."""
        return await api_request("GET", agent_path(env_id, "containers", "counts"))
