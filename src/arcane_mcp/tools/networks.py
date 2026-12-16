"""Network management tools.

What the destructive requests do (Arcane v3.1.1, ``backend/internal/network``):

* ``POST .../networks/prune`` takes no options and calls Docker's
  ``NetworkPrune`` without filters (``service.go:419-421``).  There is no
  dry-run option; the preview is ``GET .../networks?inUse=false``, where Arcane
  counts Docker's built-in networks and every network a container (running
  or stopped) is configured for as in use (``service.go:474-487, 655-657``).
* ``DELETE .../networks/{id}`` is Docker's network remove, which refuses a
  network that still has containers connected.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick, short_id
from ..previews import ESTIMATE_NOTE, PREVIEW_SCAN, REPORT_ITEMS, category, counted, is_predefined_network, scan
from ..safety import preview_wanted, propose_operation, register_executor, report_progress, tool

_FILTERS_HINT = "Filters: search, in_use, label."

#: Most containers a ``remove_network`` preview names.
CONNECTED_ITEMS = 10
_STOPPED_ONLY = (
    "Docker prunes every network without a connected (running) container, so a network that only stopped containers "
    "belong to can be removed as well although it is not listed here; a compose project recreates its networks on the next deploy."
)


async def _prune_preview(env_id: str, agent_token: str | None) -> dict[str, Any]:
    """What ``POST .../networks/prune`` would remove right now.  GET requests only; networks hold no disk space."""
    found, incomplete = await scan(agent_path(env_id, "networks"), {"inUse": "false", "sort": "name", "order": "asc"}, agent_token)
    notes = [ESTIMATE_NOTE, _STOPPED_ONLY]
    rows: list[dict[str, Any]] = []
    for item in found:
        if is_predefined_network(item):
            continue
        row: dict[str, Any] = {}
        if item.get("id"):
            row["id"] = short_id(item["id"])
        row.update(pick(item, "name", "driver"))
        rows.append(row)
    preview = category(rows, incomplete=incomplete)
    if incomplete:
        notes.append(f"More than {PREVIEW_SCAN} unused networks: only the first {PREVIEW_SCAN} were looked at.")
    preview["notes"] = notes
    return preview


PRUNE_NETWORKS = "prune_networks"


async def _run_prune_networks(args: dict[str, Any]) -> dict[str, Any]:
    """Executor of ``prune_networks``: one POST, answered with how many networks went and their names."""
    await report_progress("Pruning unused networks")
    body = await api_request("POST", agent_path(args["env_id"], "networks", "prune"), agent_token=args.get("agent_token"))
    report = nested(body, "data")
    report = report if isinstance(report, dict) else {}
    deleted = [name for name in report.get("networksDeleted") or [] if isinstance(name, str)]
    result: dict[str, Any] = {"success": True, "deleted_count": len(deleted)}
    result["deleted"] = [clip(name, 80) for name in deleted[:REPORT_ITEMS]]
    if len(deleted) > REPORT_ITEMS:
        result["deleted_omitted"] = len(deleted) - REPORT_ITEMS
    if report.get("activityId"):
        result["activity_id"] = report["activityId"]
    if "networksDeleted" not in report:
        result["note"] = "Arcane's answer carried no prune report; check list_networks(in_use=false)."
    return result


register_executor(PRUNE_NETWORKS, _run_prune_networks)


def _connected(network: dict[str, Any]) -> list[str]:
    """Names of the containers connected to an inspected network (``containersList``, else the ``containers`` map)."""
    listed = network.get("containersList")
    endpoints: list[Any] = listed if isinstance(listed, list) else []
    by_id = network.get("containers")
    if not endpoints and isinstance(by_id, dict):
        endpoints = [
            {"id": container_id, **endpoint} if isinstance(endpoint, dict) else {"id": container_id}
            for container_id, endpoint in by_id.items()
        ]
    names: list[str] = []
    for endpoint in endpoints:
        if isinstance(endpoint, dict) and (endpoint.get("name") or endpoint.get("id")):
            names.append(str(clip(endpoint.get("name") or short_id(endpoint["id"]), 80)))
    return names


async def _removal_preview(network_id: str, env_id: str, agent_token: str | None) -> dict[str, Any]:
    """What ``remove_network`` is about to remove: name, driver and the connected containers.  One GET.

    The inspect call is not optional — a network Docker does not know is an
    error and nothing is proposed.
    """
    body = await api_request("GET", agent_path(env_id, "networks", network_id), agent_token=agent_token)
    network = nested(body, "data")
    network = network if isinstance(network, dict) else {}
    preview: dict[str, Any] = {}
    if network.get("id"):
        preview["id"] = short_id(network["id"])
    preview.update(pick(network, "name", "driver"))
    connected = _connected(network)
    preview["connected_containers"] = len(connected)
    if connected:
        preview["connected"] = connected[:CONNECTED_ITEMS]
        if len(connected) > CONNECTED_ITEMS:
            preview["connected_omitted"] = len(connected) - CONNECTED_ITEMS
    if is_predefined_network(network):
        preview["predefined"] = True
    return preview


def _removal_warning(network_id: str, preview: dict[str, Any]) -> str:
    """One or two sentences for whoever approves a ``remove_network``."""
    name, found = preview.get("name"), preview.get("id")
    label = f"'{clip(name, 80)}' ({found})" if name and found else f"'{clip(name or network_id, 80)}'"
    what = f"Removes network {label}."
    if preview.get("predefined"):
        return f"{what} It is one of Docker's built-in networks; Docker refuses to remove those."
    connected = preview.get("connected")
    if connected:
        more = f" and {preview['connected_omitted']} more" if preview.get("connected_omitted") else ""
        return (
            f"{what} {preview['connected_containers']} container(s) are connected ({', '.join(connected)}{more}): "
            "Docker refuses to remove a network with connected containers; disconnect or stop them first."
        )
    return f"{what} No running container is connected; containers configured for it fail to start until it exists again."


def _network_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact ``NetworkSummary``: short id, name, driver, scope, inUse (isDefault only when true)."""
    out: dict[str, Any] = {}
    if item.get("id"):
        out["id"] = short_id(item["id"])
    out.update(pick(item, "name", "driver", "scope", "inUse"))
    if item.get("isDefault") is True:
        out["isDefault"] = True
    return out


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def list_networks(
        env_id: str = "0",
        search: Annotated[str | None, Field(description="Substring of the name, driver or scope.")] = None,
        in_use: Annotated[
            bool | None, Field(description="true: has containers or is a Docker default network; false: unused (prune candidates).")
        ] = None,
        label: Annotated[
            str | None, Field(description='Network label, "key" or "key=value", e.g. com.docker.compose.project=<name>.')
        ] = None,
        sort: Annotated[str | None, Field(description="name, driver, scope, created, inUse, subnet or gateway.")] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List Docker networks (compact: id, name, driver, scope, inUse).

        An item's id is the `network_id` argument of the other network tools.
        """
        return await fetch_list(
            agent_path(env_id, "networks"),
            params={"search": search, "inUse": in_use, "label": label, "sort": sort, "order": order},
            limit=limit,
            start=start,
            compact=_network_summary,
            detail=detail,
            extra_keys=("counts",),
            filters_hint=_FILTERS_HINT,
            agent_token=agent_token,
        )

    @tool(mcp)
    async def create_network(name: str, driver: str = "bridge", env_id: str = "0", agent_token: str | None = None) -> Any:
        """Create a new network in the given environment."""
        payload = {"name": name, "driver": driver}
        return await api_request("POST", agent_path(env_id, "networks"), json=payload, agent_token=agent_token)

    @tool(mcp)
    async def inspect_network(network_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Inspect a specific network."""
        return await api_request("GET", agent_path(env_id, "networks", network_id), agent_token=agent_token)

    @tool(mcp)
    async def remove_network(
        network_id: Annotated[str, Field(description="Network ID (full or short) or name, as list_networks shows it.")],
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Remove a network. Asks for confirmation, showing its name and the containers connected to it."""
        endpoint = agent_path(env_id, "networks", network_id)
        warning = f"Removes network '{clip(network_id, 80)}'. Containers configured for it fail to start until it exists again."
        extra: dict[str, Any] = {}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            preview = await _removal_preview(network_id, env_id, agent_token)
            warning = _removal_warning(network_id, preview)
            extra = {"network": preview}
        return await propose_operation(
            action="remove_network",
            target=f"network:{network_id}",
            endpoint=endpoint,
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def connect_container_to_network(
        network_id: str,
        container: Annotated[str, Field(description="Container name or ID (full or short).")],
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Connect a container to a network."""
        payload = {"containerId": container}
        return await api_request(
            "POST", agent_path(env_id, "networks", network_id), params={"action": "connect"}, json=payload, agent_token=agent_token
        )

    @tool(mcp)
    async def disconnect_container_from_network(
        network_id: str,
        container: Annotated[str, Field(description="Container name or ID (full or short).")],
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Disconnect a container from a network."""
        payload = {"containerId": container, "force": False}
        return await api_request(
            "POST", agent_path(env_id, "networks", network_id), params={"action": "disconnect"}, json=payload, agent_token=agent_token
        )

    @tool(mcp)
    async def prune_networks(
        env_id: str = "0",
        agent_token: str | None = None,
        dry_run: Annotated[
            bool, Field(description="true: only report what would be removed. false: prune (asks for confirmation).")
        ] = True,
    ) -> Any:
        """Remove networks no container uses; by default a dry run that lists them. Docker's built-in networks always stay.

        The executed prune returns deleted_count and the names.
        """
        agent_path(env_id, "networks", "prune")  # a bad env_id is refused here, before anything is fetched or proposed
        if dry_run:
            preview = await _prune_preview(env_id, agent_token)
            return {
                "dry_run": True,
                "action": "prune_networks",
                **preview,
                "next_step": "Nothing was removed. Call again with dry_run=false to prune.",
            }
        warning = (
            f"Destructive: removes every network in environment {env_id} that has no connected container. "
            "Stopped containers that were attached to one fail to start until it is recreated."
        )
        extra: dict[str, Any] = {}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            preview = await _prune_preview(env_id, agent_token)
            count = counted(preview["count"], bool(preview.get("count_is_minimum")))
            warning += f" Right now {count} unused network(s) are listed."
            extra = {"would_remove": preview}
        return await propose_operation(
            action="prune_networks",
            target="unused networks",
            executor=PRUNE_NETWORKS,
            executor_args={"env_id": env_id, "agent_token": agent_token},
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def get_network_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get network counts for the given environment."""
        return await api_request("GET", agent_path(env_id, "networks", "counts"), agent_token=agent_token)

    @tool(mcp)
    async def get_network_topology(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get network topology for the given environment."""
        return await api_request("GET", agent_path(env_id, "networks", "topology"), agent_token=agent_token)
