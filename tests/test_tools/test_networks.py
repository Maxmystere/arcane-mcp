"""Tests for network tools.

Routes target Arcane v3 only: ``/api/agents/{env_id}/...`` with connect /
disconnect carried on the ``action`` query parameter and a
``NetworkContainerRequest`` JSON body, and list endpoints going through
``paginate_all``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from arcane_mcp.safety import get_token_store
from tests.conftest import call_tool, register_operations


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


@pytest.mark.asyncio
async def test_list_networks(mcp: Any, httpx_mock: Any) -> None:
    """list_networks returns the merged paginated envelope."""
    httpx_mock.add_response(
        method="GET",
        json={"data": [{"id": "net1", "name": "bridge"}], "pagination": {"hasNextPage": False}},
    )
    result = await call_tool(mcp, "list_networks")
    assert result["data"] == [{"id": "net1", "name": "bridge"}]

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/networks"
    assert request.url.params["start"] == "0"
    assert request.url.params["limit"] == "100"


@pytest.mark.asyncio
async def test_list_networks_walks_pages(mcp: Any, httpx_mock: Any) -> None:
    """list_networks follows pagination.hasNextPage instead of stopping at 20."""
    httpx_mock.add_response(method="GET", json={"data": [{"id": "net1"}], "pagination": {"hasNextPage": True}})
    httpx_mock.add_response(method="GET", json={"data": [{"id": "net2"}], "pagination": {"hasNextPage": False}})

    result = await call_tool(mcp, "list_networks")
    assert [n["id"] for n in result["data"]] == ["net1", "net2"]
    assert [r.url.params["start"] for r in httpx_mock.get_requests()] == ["0", "1"]


@pytest.mark.asyncio
async def test_list_networks_http_error(mcp: Any, httpx_mock: Any) -> None:
    """list_networks returns an error dict on HTTP error."""
    httpx_mock.add_response(status_code=500)
    result = await call_tool(mcp, "list_networks")
    assert "error" in result
    assert result["status_code"] == 500


@pytest.mark.asyncio
async def test_create_network(mcp: Any, httpx_mock: Any) -> None:
    """create_network posts with name and driver."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/networks",
        method="POST",
        json={"id": "net2", "name": "my-net"},
    )
    result = await call_tool(mcp, "create_network", name="my-net", driver="overlay")
    assert result["name"] == "my-net"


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
    """remove_network returns a proposal and touches no endpoint."""
    result = await call_tool(mcp, "remove_network", network_id="net1")
    assert result["action"] == "remove_network"
    assert result["target"] == "network:net1"
    assert result["classification"] == "destructive_write"
    assert result["confirmation_token"]
    assert result["operation_hash"]
    assert "warning" in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_remove_network_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """remove_network executes the DELETE after confirm_operation."""
    httpx_mock.add_response(method="DELETE", json={"message": "removed"})
    proposal = await call_tool(ops_mcp, "remove_network", network_id="net1")
    assert httpx_mock.get_requests() == []

    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result == {"message": "removed"}

    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.path == "/api/agents/0/networks/net1"
    assert request.content == b""


@pytest.mark.asyncio
async def test_connect_container(mcp: Any, httpx_mock: Any) -> None:
    """connect_container_to_network posts action=connect with a containerId body."""
    httpx_mock.add_response(method="POST", json={"message": "connected"})
    result = await call_tool(mcp, "connect_container_to_network", network_id="net1", container_id="c1")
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
    result = await call_tool(mcp, "disconnect_container_from_network", network_id="net1", container_id="c1")
    assert result == {"message": "disconnected"}

    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/networks/net1"
    assert request.url.params["action"] == "disconnect"
    assert json.loads(request.content) == {"containerId": "c1", "force": False}


@pytest.mark.asyncio
async def test_prune_networks_dry_run(mcp: Any, httpx_mock: Any) -> None:
    """prune_networks defaults to a dry run and touches no endpoint."""
    result = await call_tool(mcp, "prune_networks")
    assert result["dry_run"] is True
    assert httpx_mock.get_requests() == []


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
    "connect_container_to_network": {"container_id": "c1"},
    "disconnect_container_from_network": {"container_id": "c1"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", list(NETWORK_ID_TOOLS))
@pytest.mark.parametrize("network_id", ["..", ".", "", "%2e%2e"])
async def test_network_tools_reject_dot_and_empty_ids(mcp: Any, httpx_mock: Any, tool_name: str, network_id: str) -> None:
    """A dot/empty ID is refused with an error result: no request, no confirmation token."""
    tokens_before = len(get_token_store())
    result = await call_tool(mcp, tool_name, network_id=network_id, **NETWORK_ID_TOOLS[tool_name])
    assert set(result) == {"error"}
    assert "Invalid path segment" in result["error"]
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
        result = await call_tool(mcp, tool_name, env_id=env_id, **kwargs)
        assert set(result) == {"error"}, tool_name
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
    result = await call_tool(mcp, "inspect_network", network_id=network_id)
    assert result["status_code"] == 404
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path
    assert request.url.query == b""


@pytest.mark.asyncio
async def test_connect_keeps_action_param_separate_from_hostile_id(mcp: Any, httpx_mock: Any) -> None:
    """A ``?`` in the network ID cannot turn a connect into a disconnect."""
    httpx_mock.add_response(method="POST", json={"success": True})
    await call_tool(mcp, "connect_container_to_network", network_id="n1?action=disconnect&x=", container_id="c1")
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
    proposal = await call_tool(ops_mcp, "remove_network", network_id="up/containers/abc")
    assert proposal["target"] == "network:up/containers/abc"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/0/networks/up%2Fcontainers%2Fabc"

    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result["status_code"] == 404
    requests = httpx_mock.get_requests()
    assert len(requests) == 1
    assert requests[0].method == "DELETE"
    assert requests[0].url.raw_path == b"/api/agents/0/networks/up%2Fcontainers%2Fabc"
    assert b"/containers/" not in requests[0].url.raw_path
