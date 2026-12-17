"""Tests for network tools.

Routes target Arcane v3 only: ``/api/agents/{env_id}/...`` with connect /
disconnect carried on the ``action`` query parameter and a
``NetworkContainerRequest`` JSON body.  ``list_networks`` (filters, compact
items, paging) is covered in ``test_network_lists.py``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client

from arcane_mcp.safety import get_token_store
from tests.conftest import audit_entries, build_full_server, call_tool, call_tool_error, register_operations
from tests.spec_utils import load_spec
from tests.test_confirmation import User


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


NETWORKS = "http://localhost:3552/api/agents/0/networks"


def inspected_network(**fields: Any) -> dict[str, Any]:
    """``GET .../networks/{id}``: a compose network nothing is connected to unless told otherwise."""
    record: dict[str, Any] = {"id": "abcdef0123456789" * 4, "name": "media_default", "driver": "bridge", "containersList": []}
    record.update(fields)
    return {"success": True, "data": record}


def changes(httpx_mock: Any) -> list[Any]:
    """The requests that are not reads."""
    return [request for request in httpx_mock.get_requests() if request.method not in ("GET", "HEAD")]


@pytest.mark.asyncio
async def test_list_networks_http_error(mcp: Any, httpx_mock: Any) -> None:
    """list_networks returns an error dict on HTTP error."""
    httpx_mock.add_response(status_code=500)
    result = await call_tool_error(mcp, "list_networks")
    assert "failed: " in result
    assert "HTTP 500" in result


@pytest.mark.asyncio
async def test_create_network(mcp: Any, httpx_mock: Any) -> None:
    """create_network posts ``{name, options: {driver}}``: v3.1.1 has no top-level ``driver``."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/networks",
        method="POST",
        json={"success": True, "data": {"id": "net2", "warning": ""}},
    )
    result = await call_tool(mcp, "create_network", name="my-net", driver="overlay")
    assert result["data"]["id"] == "net2"
    assert json.loads(httpx_mock.get_requests()[0].content) == {"name": "my-net", "options": {"driver": "overlay"}}


@pytest.mark.asyncio
async def test_create_network_defaults_to_a_bridge(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", json={"success": True, "data": {"id": "net3"}})
    await call_tool(mcp, "create_network", name="n")
    assert json.loads(httpx_mock.get_requests()[0].content) == {"name": "n", "options": {"driver": "bridge"}}
    spec = load_spec()
    body = spec.request_body_schema("POST", "/agents/{id}/networks")
    assert body is not None and "driver" not in body["properties"]
    assert "driver" in spec.resolve_ref(body["properties"]["options"])["properties"]


@pytest.mark.asyncio
async def test_inspect_network(mcp: Any, httpx_mock: Any) -> None:
    """inspect_network returns network details."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/networks/net1",
        method="GET",
        json={"id": "net1", "name": "bridge"},
    )
    result = await call_tool(mcp, "inspect_network", network_id="net1")
    assert result["id"] == "net1"


@pytest.mark.asyncio
async def test_remove_network_needs_confirm(mcp: Any, httpx_mock: Any) -> None:
    """remove_network returns a proposal with what it found; it only reads."""
    httpx_mock.add_response(url=f"{NETWORKS}/net1", method="GET", json=inspected_network())
    result = await call_tool(mcp, "remove_network", network_id="net1")
    assert result["action"] == "remove_network"
    assert result["target"] == "network:net1"
    assert result["classification"] == "destructive"
    assert result["confirmation_token"]
    assert result["network"] == {"id": "abcdef012345", "name": "media_default", "driver": "bridge", "connected_containers": 0}
    assert result["warning"] == (
        "Removes network 'media_default' (abcdef012345). No running container is connected; "
        "containers configured for it fail to start until it exists again."
    )
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]


@pytest.mark.asyncio
async def test_remove_network_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """remove_network executes the DELETE after confirm_operation."""
    httpx_mock.add_response(method="DELETE", json={"message": "removed"})
    httpx_mock.add_response(method="GET", json=inspected_network())
    proposal = await call_tool(ops_mcp, "remove_network", network_id="net1")
    assert changes(httpx_mock) == []

    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result == {"message": "removed"}

    (request,) = changes(httpx_mock)
    assert request.method == "DELETE"
    assert request.url.path == "/api/agents/0/networks/net1"
    assert request.content == b""


@pytest.mark.asyncio
async def test_connect_container(mcp: Any, httpx_mock: Any) -> None:
    """connect_container_to_network posts action=connect with a containerId body."""
    httpx_mock.add_response(method="POST", json={"message": "connected"})
    result = await call_tool(mcp, "connect_container_to_network", network_id="net1", container="c1")
    assert result == {"message": "connected"}

    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/networks/net1"
    assert request.url.params["action"] == "connect"
    assert json.loads(request.content) == {"containerId": "c1"}


@pytest.mark.asyncio
async def test_disconnect_container(mcp: Any, httpx_mock: Any) -> None:
    """disconnect_container_from_network posts action=disconnect with force=false."""
    httpx_mock.add_response(method="POST", json={"message": "disconnected"})
    result = await call_tool(mcp, "disconnect_container_from_network", network_id="net1", container="c1")
    assert result == {"message": "disconnected"}

    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/networks/net1"
    assert request.url.params["action"] == "disconnect"
    assert json.loads(request.content) == {"containerId": "c1", "force": False}


UNUSED = {"inUse": "false", "sort": "name", "order": "asc", "start": "0", "limit": "100"}


def unused_network(name: str, index: int = 0, **fields: Any) -> dict[str, Any]:
    record: dict[str, Any] = {"id": f"{index:02x}" * 32, "name": name, "driver": "bridge", "scope": "local", "inUse": False}
    record.update(fields)
    return record


def listed(rows: list[dict[str, Any]], has_next: bool = False) -> dict[str, Any]:
    return {"success": True, "data": rows, "pagination": {"hasNextPage": has_next, "totalItems": len(rows)}}


@pytest.mark.asyncio
async def test_prune_networks_dry_run_lists_what_would_go(mcp: Any, httpx_mock: Any) -> None:
    """Regression (review finding 11): the dry run was a canned warning that previewed nothing.

    It lists the networks no container uses; Docker's built-in ones never
    appear, whatever the list says about them.
    """
    rows = [
        unused_network("old_default", 1),
        unused_network("bridge", 2, isDefault=True),
        unused_network("host", 3, driver="host"),  # by name, should a server not flag it
        unused_network("scratch", 4, driver="macvlan"),
    ]
    httpx_mock.add_response(url=NETWORKS, method="GET", match_params=UNUSED, json=listed(rows))
    result = await call_tool(mcp, "prune_networks")

    assert result["dry_run"] is True and result["action"] == "prune_networks"
    assert result["count"] == 2
    assert result["items"] == [
        {"id": "010101010101", "name": "old_default", "driver": "bridge"},
        {"id": "040404040404", "name": "scratch", "driver": "macvlan"},
    ]
    assert any("stopped containers" in note for note in result["notes"])
    assert "dry_run=false" in result["next_step"]
    assert "confirmation_token" not in result
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]
    assert audit_entries() == []


@pytest.mark.asyncio
async def test_prune_networks_dry_run_is_bounded(mcp: Any, httpx_mock: Any) -> None:
    """700 unused networks: five pages are read, ten are listed, and the count says it is a minimum."""
    import httpx

    from arcane_mcp import budget
    from arcane_mcp.previews import PREVIEW_ITEMS, PREVIEW_SCAN

    def page(request: Any) -> Any:
        start = int(request.url.params["start"])
        rows = [unused_network(f"net-{index:04d}", index % 256) for index in range(start, min(start + 100, 700))]
        return httpx.Response(200, json=listed(rows, has_next=start + 100 < 700))

    httpx_mock.add_callback(page, method="GET", is_reusable=True)
    result = await call_tool(mcp, "prune_networks")
    assert len(httpx_mock.get_requests()) == PREVIEW_SCAN // 100
    assert result["count"] == PREVIEW_SCAN and result["count_is_minimum"] is True
    assert len(result["items"]) == PREVIEW_ITEMS
    assert result["items_omitted"] == PREVIEW_SCAN - PREVIEW_ITEMS
    assert len(json.dumps(result)) < budget.max_response_chars() // 4


@pytest.mark.asyncio
async def test_prune_networks_dry_run_reports_a_failed_read_as_an_error(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="GET", status_code=500, json={"detail": "docker is down"})
    error = await call_tool_error(mcp, "prune_networks")
    assert error.startswith("prune_networks failed: GET /api/agents/0/networks failed: HTTP 500")


@pytest.mark.asyncio
async def test_prune_networks_proposal_carries_the_preview(ops_mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=NETWORKS, method="GET", match_params=UNUSED, json=listed([unused_network("old_default", 1)]))
    proposal = await call_tool(ops_mcp, "prune_networks", dry_run=False)
    assert proposal["confirmation_token"] and proposal["target"] == "unused networks"
    assert proposal["warning"].endswith("Right now 1 unused network(s) are listed.")
    assert proposal["would_remove"]["items"] == [{"id": "010101010101", "name": "old_default", "driver": "bridge"}]
    assert changes(httpx_mock) == []

    deleted = [f"net-{index}" for index in range(23)]
    httpx_mock.add_response(
        url=f"{NETWORKS}/prune",
        method="POST",
        json={"success": True, "data": {"networksDeleted": deleted, "spaceReclaimed": 0, "activityId": "act-2"}},
    )
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {"success": True, "deleted_count": 23, "deleted": deleted[:10], "deleted_omitted": 13, "activity_id": "act-2"}
    (request,) = changes(httpx_mock)
    assert (request.method, request.url.path, request.content) == ("POST", "/api/agents/0/networks/prune", b"")
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_approved", "operation_result"]


@pytest.mark.asyncio
async def test_prune_networks_in_none_mode_reads_nothing_first(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{NETWORKS}/prune", method="POST", json={"success": True, "data": {"networksDeleted": None}})
    result = await call_tool(mcp, "prune_networks", dry_run=False)
    assert result == {"success": True, "deleted_count": 0, "deleted": []}
    assert [request.method for request in httpx_mock.get_requests()] == ["POST"]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_result"]


@pytest.mark.asyncio
async def test_prune_networks_rejects_a_bad_env_id_before_reading(mcp: Any, httpx_mock: Any) -> None:
    for dry_run in (True, False):
        assert "Invalid path segment" in await call_tool_error(mcp, "prune_networks", env_id="..", dry_run=dry_run)
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0


# ── remove_network: what the confirmation shows ────────────────────────


@pytest.mark.asyncio
async def test_remove_network_preview_names_the_connected_containers(mcp: Any, httpx_mock: Any) -> None:
    endpoints = [{"id": f"{index:02x}" * 32, "name": f"app-{index}", "ipv4Address": "172.18.0.2/16"} for index in range(12)]
    httpx_mock.add_response(url=f"{NETWORKS}/net1", method="GET", json=inspected_network(containersList=endpoints))
    proposal = await call_tool(mcp, "remove_network", network_id="net1")
    assert proposal["network"]["connected_containers"] == 12
    assert proposal["network"]["connected"] == [f"app-{index}" for index in range(10)]
    assert proposal["network"]["connected_omitted"] == 2
    assert "12 container(s) are connected (app-0, app-1," in proposal["warning"]
    assert proposal["warning"].endswith("Docker refuses to remove a network with connected containers; disconnect or stop them first.")
    assert "172.18" not in json.dumps(proposal)


@pytest.mark.asyncio
async def test_remove_network_preview_reads_the_containers_map_too(mcp: Any, httpx_mock: Any) -> None:
    """Docker's own inspect shape: ``containers`` keyed by container ID."""
    by_id = {"aa" * 32: {"name": "radarr"}, "bb" * 32: {}}
    httpx_mock.add_response(method="GET", json=inspected_network(containersList=None, containers=by_id))
    proposal = await call_tool(mcp, "remove_network", network_id="net1")
    assert proposal["network"]["connected"] == ["radarr", "bbbbbbbbbbbb"]


@pytest.mark.asyncio
async def test_remove_network_says_a_builtin_network_cannot_go(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="GET", json=inspected_network(name="bridge"))
    proposal = await call_tool(mcp, "remove_network", network_id="bridge")
    assert proposal["network"]["predefined"] is True
    assert proposal["warning"].endswith("It is one of Docker's built-in networks; Docker refuses to remove those.")


@pytest.mark.asyncio
async def test_remove_network_of_an_unknown_network_proposes_nothing(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{NETWORKS}/nope", method="GET", status_code=404, json={"detail": "network not found"})
    error = await call_tool_error(mcp, "remove_network", network_id="nope")
    assert error.startswith("remove_network failed: GET /api/agents/0/networks/nope failed: HTTP 404")
    assert len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_remove_network_asks_the_user_with_the_preview(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``elicit`` mode: the user sees the name and who is connected; yes runs the DELETE in the same call."""
    monkeypatch.delenv("ARCANE_MCP_CONFIRM")
    httpx_mock.add_response(method="GET", json=inspected_network(containersList=[{"id": "aa" * 32, "name": "radarr"}]))
    httpx_mock.add_response(url=f"{NETWORKS}/net1", method="DELETE", json={"message": "removed"})
    user = User("yes")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = await session.call_tool("remove_network", {"network_id": "net1"})
    assert result.data == {"message": "removed"}
    assert "media_default" in user.messages[0] and "radarr" in user.messages[0]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_approved", "operation_result"]


@pytest.mark.asyncio
async def test_remove_network_without_confirmation_mode_is_one_request(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{NETWORKS}/net1", method="DELETE", json={"message": "removed"})
    assert await call_tool(mcp, "remove_network", network_id="net1") == {"message": "removed"}
    assert [request.method for request in httpx_mock.get_requests()] == ["DELETE"]
    done = audit_entries("operation_result")[-1]
    assert (done["action"], done["target"], done["mode"], done["success"]) == ("remove_network", "network:net1", "none", True)


@pytest.mark.asyncio
async def test_get_network_counts(mcp: Any, httpx_mock: Any) -> None:
    """get_network_counts hits the counts route."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/networks/counts",
        method="GET",
        json={"total": 3},
    )
    result = await call_tool(mcp, "get_network_counts")
    assert result == {"total": 3}


@pytest.mark.asyncio
async def test_get_network_topology(mcp: Any, httpx_mock: Any) -> None:
    """get_network_topology hits the topology route."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/networks/topology",
        method="GET",
        json={"nodes": []},
    )
    result = await call_tool(mcp, "get_network_topology")
    assert result == {"nodes": []}


# ── path safety (review finding 4) ────────────────────────────────────

NETWORK_ID_TOOLS: dict[str, dict[str, Any]] = {
    "inspect_network": {},
    "remove_network": {},
    "connect_container_to_network": {"container": "c1"},
    "disconnect_container_from_network": {"container": "c1"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", list(NETWORK_ID_TOOLS))
@pytest.mark.parametrize("network_id", ["..", ".", "", "%2e%2e"])
async def test_network_tools_reject_dot_and_empty_ids(mcp: Any, httpx_mock: Any, tool_name: str, network_id: str) -> None:
    """A dot/empty ID is refused with an error result: no request, no confirmation token."""
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, tool_name, network_id=network_id, **NETWORK_ID_TOOLS[tool_name])
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize("env_id", ["..", "", "%2e%2e"])
async def test_network_tools_reject_dot_env_id(mcp: Any, httpx_mock: Any, env_id: str) -> None:
    """``env_id`` is a path segment too; a refused prune issues no token."""
    tokens_before = len(get_token_store())
    for tool_name, kwargs in (
        ("list_networks", {}),
        ("get_network_counts", {}),
        ("get_network_topology", {}),
        ("create_network", {"name": "n1"}),
        ("prune_networks", {"dry_run": False}),
    ):
        result = await call_tool_error(mcp, tool_name, env_id=env_id, **kwargs)
        assert "failed: " in result, tool_name
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_id", "raw_path"),
    [
        ("up/containers/abc", b"/api/agents/0/networks/up%2Fcontainers%2Fabc"),
        ("n1/up/up/volumes/v", b"/api/agents/0/networks/n1%2Fup%2Fup%2Fvolumes%2Fv"),
        ("n1?action=connect", b"/api/agents/0/networks/n1%3Faction%3Dconnect"),
        ("a/b", b"/api/agents/0/networks/a%2Fb"),
        ("réseau", b"/api/agents/0/networks/r%C3%A9seau"),
    ],
)
async def test_inspect_network_cannot_leave_the_networks_route(mcp: Any, httpx_mock: Any, network_id: str, raw_path: bytes) -> None:
    """Before the fix: ``inspect_network("../containers/abc")`` used to send ``GET /api/agents/0/containers/abc``."""
    httpx_mock.add_response(status_code=404, json={"detail": "network not found"})
    result = await call_tool_error(mcp, "inspect_network", network_id=network_id)
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path
    assert request.url.query == b""


@pytest.mark.asyncio
async def test_connect_keeps_action_param_separate_from_hostile_id(mcp: Any, httpx_mock: Any) -> None:
    """A ``?`` in the network ID cannot turn a connect into a disconnect."""
    httpx_mock.add_response(method="POST", json={"success": True})
    await call_tool(mcp, "connect_container_to_network", network_id="n1?action=disconnect&x=", container="c1")
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == b"/api/agents/0/networks/n1%3Faction%3Ddisconnect%26x%3D?action=connect"
    assert dict(request.url.params) == {"action": "connect"}
    assert json.loads(request.content) == {"containerId": "c1"}


@pytest.mark.asyncio
async def test_remove_network_replays_the_encoded_path(ops_mcp: Any, httpx_mock: Any) -> None:
    """The confirmed request goes to the path the token describes.

    Before the fix: ``remove_network("../containers/abc")`` issued a token for
    ``network:../containers/abc`` and then sent ``DELETE /api/agents/0/containers/abc``.
    """
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "network not found"})
    httpx_mock.add_response(method="GET", json=inspected_network())
    proposal = await call_tool(ops_mcp, "remove_network", network_id="up/containers/abc")
    assert httpx_mock.get_requests()[0].url.raw_path == b"/api/agents/0/networks/up%2Fcontainers%2Fabc"  # the preview read too
    assert proposal["target"] == "network:up/containers/abc"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == "/api/agents/0/networks/up%2Fcontainers%2Fabc"

    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    requests = changes(httpx_mock)
    assert len(requests) == 1
    assert requests[0].method == "DELETE"
    assert requests[0].url.raw_path == b"/api/agents/0/networks/up%2Fcontainers%2Fabc"
    assert b"/containers/" not in requests[0].url.raw_path
