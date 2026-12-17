"""list_containers filters / compact output / paging, and "container: name or ID" on every container tool."""

from __future__ import annotations

import json
from typing import Any

import pytest

from arcane_mcp import budget
from tests.conftest import call_tool, call_tool_error
from tests.spec_utils import load_spec

ROUTE = "/agents/{id}/containers"
FULL_ID = "4f9a1c2b3d4e" + "0" * 52

#: python argument -> (value passed to the tool, API query name, value on the wire)
FILTERS: dict[str, tuple[Any, str, str]] = {
    "search": ("radarr", "search", "radarr"),
    "status": ("exited,dead", "status", "exited,dead"),
    "updates": ("has_update", "updates", "has_update"),
    "label": ("com.docker.compose.project=media", "label", "com.docker.compose.project=media"),
    "standalone": (True, "standalone", "true"),
    "include_internal": (True, "includeInternal", "true"),
    "include_hidden": (False, "includeHidden", "false"),
    "sort": ("created", "sort", "created"),
    "order": ("desc", "order", "desc"),
}
API_NAMES = [api for _, api, _ in FILTERS.values()]
#: Spec parameters that are deliberately not exposed, with the reason.
NOT_EXPOSED = {
    "groupBy": "groupBy=project pages by project group, not by container: start/limit/total would mean something else",
}


def full_container(index: int, **overrides: Any) -> dict[str, Any]:
    """A ``ContainerSummary`` about as heavy as a real one (labels, mounts, ports, network settings)."""
    name = f"media-app{index}-1"
    record: dict[str, Any] = {
        "id": f"{index:012x}" + "a" * 52,
        "names": [f"/{name}"],
        "image": f"ghcr.io/example/app{index}:latest",
        "imageId": "sha256:" + "b" * 64,
        "command": "/init",
        "created": 1760000000 + index,
        "state": "running",
        "status": "Up 3 days (healthy)",
        "labels": {
            "com.docker.compose.project": "media",
            "com.docker.compose.service": f"app{index}",
            "com.docker.compose.config-hash": "c" * 64,
            **{f"traefik.http.routers.app{index}.rule{n}": "Host(`example.invalid`)" for n in range(8)},
        },
        "mounts": [{"type": "bind", "source": f"/srv/app{index}/config", "destination": "/config", "rw": True}] * 3,
        "ports": [{"ip": "0.0.0.0", "privatePort": 8080, "publicPort": 8000 + index, "type": "tcp"}],
        "networkSettings": {"networks": {"media_default": {"ipAddress": f"172.20.0.{index % 250}", "gateway": "172.20.0.1"}}},
        "hostConfig": {"networkMode": "media_default"},
        "updateInfo": {
            "hasUpdate": index % 4 == 0,
            "updateType": "digest",
            "currentVersion": "latest",
            "checkTime": "2026-12-01T00:00:00Z",
        },
        "autoUpdateEnabled": True,
        "updateStrategy": "recreate",
    }
    record.update(overrides)
    return record


SIXTY = [full_container(i) for i in range(60)]


def envelope(rows: list[Any], total: int | None = None, has_next: bool = False, **extra: Any) -> dict[str, Any]:
    return {
        "success": True,
        "data": rows,
        "pagination": {"hasNextPage": has_next, "totalItems": len(rows) if total is None else total},
        **extra,
    }


# ── filters ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("param", [*API_NAMES, "start", "limit"])
def test_every_list_containers_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", ROUTE, param)


def test_list_containers_exposes_every_filter_the_spec_has_except_group_by() -> None:
    assert set(load_spec().query_params("GET", ROUTE)) == {*API_NAMES, "start", "limit", *NOT_EXPOSED}


def test_the_spec_has_no_all_parameter_and_the_tool_has_no_all_argument(mcp: Any) -> None:
    """Review finding: ``all`` was sent although v3.1.1 has no such parameter."""
    import asyncio

    assert not load_spec().accepts_query_param("GET", ROUTE, "all")
    tool = asyncio.run(mcp.get_tool("list_containers"))
    assert "all" not in tool.parameters["properties"]
    assert "group_by" not in tool.parameters["properties"]


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", list(FILTERS))
async def test_each_filter_reaches_the_query_string(mcp: Any, httpx_mock: Any, argument: str) -> None:
    value, api_name, wire = FILTERS[argument]
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_containers", **{argument: value})
    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/containers"
    assert dict(request.url.params) == {api_name: wire, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_all_filters_and_paging_together(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_containers", limit=5, start=10, **{arg: value for arg, (value, _, _) in FILTERS.items()})
    expected = {api: wire for _, api, wire in FILTERS.values()}
    assert dict(httpx_mock.get_requests()[0].url.params) == {**expected, "start": "10", "limit": "5"}


@pytest.mark.asyncio
async def test_project_filter_is_sent_as_the_compose_project_label(mcp: Any, httpx_mock: Any) -> None:
    """v3.1.1 has no project parameter on this list; ``label`` (one "key=value") is what filters on it."""
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_containers", project="radarr", status="running")
    assert dict(httpx_mock.get_requests()[0].url.params) == {
        "label": "com.docker.compose.project=radarr",
        "status": "running",
        "start": "0",
        "limit": "50",
    }
    assert not load_spec().accepts_query_param("GET", ROUTE, "project")


@pytest.mark.asyncio
async def test_project_and_label_together_are_refused(mcp: Any, httpx_mock: Any) -> None:
    """Arcane's label filter takes a single label (``pagination.LabelFilter``, NoSplit), so one of the two would be lost."""
    result = await call_tool_error(mcp, "list_containers", project="radarr", label="tier=web")
    assert "either project or label" in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_unset_filters_are_not_sent(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_containers")
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "0", "limit": "50"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), [("updates", "not_pulled"), ("order", "sideways"), ("all", True)])
async def test_bad_enum_values_and_the_removed_all_argument_are_rejected(mcp: Any, httpx_mock: Any, argument: str, value: Any) -> None:
    from fastmcp.exceptions import ToolError
    from pydantic import ValidationError

    with pytest.raises((ToolError, ValidationError)):
        await call_tool(mcp, "list_containers", **{argument: value})
    assert httpx_mock.get_requests() == []


# ── compact vs detail ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_compact_items_by_default(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY[:2], counts={"runningContainers": 2, "stoppedContainers": 0, "totalContainers": 2}))
    result = await call_tool(mcp, "list_containers")
    assert result["items"][0] == {
        "id": "000000000000",
        "name": "media-app0-1",
        "image": "ghcr.io/example/app0:latest",
        "state": "running",
        "status": "Up 3 days (healthy)",
        "project": "media",
        "service": "app0",
        "hasUpdate": True,
    }
    assert result["items"][1]["hasUpdate"] is False
    assert result["counts"] == {"runningContainers": 2, "stoppedContainers": 0, "totalContainers": 2}
    assert {key: result[key] for key in ("total", "returned", "start", "limit", "has_more")} == {
        "total": 2,
        "returned": 2,
        "start": 0,
        "limit": 50,
        "has_more": False,
    }


@pytest.mark.asyncio
async def test_compact_projection_tolerates_sparse_records(mcp: Any, httpx_mock: Any) -> None:
    rows = [
        {},
        {"id": FULL_ID, "names": None, "labels": None, "updateInfo": None},
        {"id": "sha256:" + FULL_ID, "names": ["/solo", "/alias"], "state": "exited", "labels": {}, "updateInfo": {"error": "denied"}},
    ]
    httpx_mock.add_response(json=envelope(rows))
    result = await call_tool(mcp, "list_containers")
    assert result["items"] == [{}, {"id": "4f9a1c2b3d4e"}, {"id": "4f9a1c2b3d4e", "name": "solo", "state": "exited"}]


@pytest.mark.asyncio
async def test_detail_returns_the_full_records(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY[:2]))
    result = await call_tool(mcp, "list_containers", detail=True)
    assert result["items"] == SIXTY[:2]


# ── paging / budget ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_has_more_and_next_start(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY[20:30], total=60, has_next=True))
    result = await call_tool(mcp, "list_containers", limit=10, start=20)
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "20", "limit": "10"}
    assert (result["total"], result["returned"], result["has_more"], result["next_start"]) == (60, 10, True, 30)


@pytest.mark.asyncio
async def test_default_limit_stops_after_one_page(mcp: Any, httpx_mock: Any) -> None:
    """No more "fetch everything": 50 by default, one request, and the rest is announced."""
    httpx_mock.add_response(json=envelope(SIXTY[:50], total=60, has_next=True))
    result = await call_tool(mcp, "list_containers")
    assert len(httpx_mock.get_requests()) == 1
    assert (result["returned"], result["has_more"], result["next_start"]) == (50, True, 50)


@pytest.mark.asyncio
async def test_default_list_of_60_containers_stays_small(mcp: Any, httpx_mock: Any) -> None:
    assert len(json.dumps(SIXTY)) > 80_000
    httpx_mock.add_response(json=envelope(SIXTY[:50], total=60, has_next=True))
    result = await call_tool(mcp, "list_containers")
    assert budget.serialized_size(result) < 12_000
    assert "truncated" not in result


@pytest.mark.asyncio
async def test_detail_list_is_cut_to_the_budget_with_a_hint(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY[:50], total=60, has_next=True))
    result = await call_tool(mcp, "list_containers", detail=True)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 0 < result["returned"] < 50
    assert result["next_start"] == result["returned"]
    assert "Filters: search, status, project, updates, label, standalone." in result["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"limit": 0}, {"start": -1}])
async def test_bad_paging_is_an_error_without_a_request(mcp: Any, httpx_mock: Any, kwargs: dict[str, int]) -> None:
    result = await call_tool_error(mcp, "list_containers", **kwargs)
    assert "failed: " in result
    assert httpx_mock.get_requests() == []


# ── container: name or ID ─────────────────────────────────────────────

#: tool -> (method, path suffix after /containers/{ref}, extra arguments)
CONTAINER_TOOLS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "inspect_container": ("GET", "", {}),
    "start_container": ("POST", "", {}),
    "stop_container": ("POST", "", {}),
    "restart_container": ("POST", "", {}),
    "pause_container": ("POST", "", {}),
    "unpause_container": ("POST", "", {}),
    "commit_container": ("POST", "/commit", {"repository": "snap"}),
    "set_container_auto_update": ("PUT", "/autoupdate", {"enabled": True}),
}
ALL_CONTAINER_REF_TOOLS = [
    *CONTAINER_TOOLS,
    "remove_container",
    "kill_container",
    "redeploy_container",
    "update_container",
    "exec_in_container",
    "get_container_logs",
    "get_container_stats",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ALL_CONTAINER_REF_TOOLS)
async def test_container_tools_take_container_not_container_id(mcp: Any, tool_name: str) -> None:
    """Breaking rename: the argument is ``container`` and is described as a name or ID."""
    tool = await mcp.get_tool(tool_name)
    properties = tool.parameters["properties"]
    assert "container" in properties
    assert "container_id" not in properties
    assert "container" in tool.parameters["required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", [*CONTAINER_TOOLS, "remove_container", "kill_container", "redeploy_container", "update_container"])
async def test_container_argument_is_described_as_name_or_id(mcp: Any, tool_name: str) -> None:
    """The guidance lives on the parameter (one short schema description), not in every docstring."""
    tool = await mcp.get_tool(tool_name)
    assert "name or ID" in tool.parameters["properties"]["container"]["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", list(CONTAINER_TOOLS))
@pytest.mark.parametrize("reference", ["radarr", "4f9a1c2b3d4e"])
async def test_name_or_short_id_goes_into_the_path_unchanged(mcp: Any, httpx_mock: Any, tool_name: str, reference: str) -> None:
    """Arcane hands the path segment to Docker's inspect, which takes a name, an ID or an ID prefix (docs/api-notes.md §1.4)."""
    method, suffix, extra = CONTAINER_TOOLS[tool_name]
    httpx_mock.add_response(method=method, json={"success": True, "data": {}})
    await call_tool(mcp, tool_name, container=reference, **extra)
    requests = httpx_mock.get_requests()
    assert len(requests) == 1
    assert requests[0].url.path == f"/api/agents/0/containers/{reference}{suffix}"


@pytest.mark.asyncio
async def test_update_container_resolves_a_name_to_the_docker_id(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The update endpoint matches Docker's ``id`` filter only, so a name is looked up first."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")  # one call; the confirmation path is covered in test_container_safety.py
    httpx_mock.add_response(method="GET", json={"success": True, "data": {"id": FULL_ID, "name": "radarr"}})
    httpx_mock.add_response(method="POST", json={"success": True, "data": {"updated": 1}})
    result = await call_tool(mcp, "update_container", container="radarr")
    assert result == {"success": True, "data": {"updated": 1}}
    lookup, update = httpx_mock.get_requests()
    assert (lookup.method, lookup.url.path) == ("GET", "/api/agents/0/containers/radarr")
    assert (update.method, update.url.path) == ("POST", f"/api/agents/0/containers/{FULL_ID}/update")
    assert update.content == b""  # the endpoint takes no body (it used to get a stray "{}")


@pytest.mark.asyncio
async def test_update_container_stops_when_the_container_is_unknown(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="GET", status_code=404, json={"detail": "container not found"})
    result = await call_tool_error(mcp, "update_container", container="nope")
    assert "HTTP 404" in result
    assert [r.method for r in httpx_mock.get_requests()] == ["GET"]


@pytest.mark.asyncio
async def test_update_container_keeps_the_reference_when_inspect_has_no_id(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(method="GET", json={"success": True, "data": {}})
    httpx_mock.add_response(method="POST", json={"success": True})
    await call_tool(mcp, "update_container", container="4f9a1c2b3d4e")
    assert httpx_mock.get_requests()[1].url.path == "/api/agents/0/containers/4f9a1c2b3d4e/update"
