"""Path-safety tests for the registry tools.

Route/shape tests live in ``test_registries_vulnerabilities_ports.py``; this
file covers how ``registry_id`` is turned into a URL path segment.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import registries
from tests.conftest import call_tool, call_tool_error, register_operations


@pytest.fixture
def reg_mcp() -> FastMCP:
    """FastMCP instance with the registry tools and ``confirm_operation``."""
    mcp = FastMCP("test-arcane-registries-paths")
    registries.register(mcp)
    return register_operations(mcp)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["get_registry", "delete_registry", "test_registry", "update_registry"])
@pytest.mark.parametrize("registry_id", ["..", ".", "", "%2e%2e"])
async def test_registry_tools_reject_dot_and_empty_ids(reg_mcp: FastMCP, httpx_mock: Any, tool_name: str, registry_id: str) -> None:
    """A dot/empty registry ID is refused with an error result: no request, no confirmation token."""
    tokens_before = len(get_token_store())
    extra = {"name": "x"} if tool_name == "update_registry" else {}
    result = await call_tool_error(reg_mcp, tool_name, registry_id=registry_id, **extra)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("registry_id", "raw_path"),
    [
        ("up/users/1", b"/api/registries/up%2Fusers%2F1"),
        ("a/b", b"/api/registries/a%2Fb"),
        ("r1?action=test", b"/api/registries/r1%3Faction%3Dtest"),
        ("données", b"/api/registries/donn%C3%A9es"),
    ],
)
async def test_get_registry_cannot_leave_the_registries_route(reg_mcp: FastMCP, httpx_mock: Any, registry_id: str, raw_path: bytes) -> None:
    """Before the fix: ``get_registry("../users/1")`` used to send ``GET /api/users/1``."""
    httpx_mock.add_response(status_code=404, json={"detail": "registry not found"})
    result = await call_tool_error(reg_mcp, "get_registry", registry_id=registry_id)
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path
    assert request.url.query == b""


@pytest.mark.asyncio
async def test_test_registry_hostile_id_keeps_only_the_action_query(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True})
    await call_tool(reg_mcp, "test_registry", registry_id="r1?action=delete&x=/y")
    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.raw_path == b"/api/registries/r1%3Faction%3Ddelete%26x%3D%2Fy?action=test"


@pytest.mark.asyncio
async def test_delete_registry_hostile_id_stays_on_registries_route_when_confirmed(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    """Before the fix: a confirmed ``delete_registry("../users/1")`` used to ``DELETE /api/users/1``."""
    httpx_mock.add_response(method="GET", json={"success": True, "data": {"id": "up/users/1", "url": "ghcr.io"}})
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "registry not found"})
    proposal = await call_tool(reg_mcp, "delete_registry", registry_id="up/users/1")
    assert proposal["target"] == "up/users/1"

    await call_tool_error(
        reg_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    requests = httpx_mock.get_requests()
    assert [request.method for request in requests] == ["GET", "DELETE"]  # the lookup for the preview, then the delete
    assert [request.url.raw_path for request in requests] == [b"/api/registries/up%2Fusers%2F1"] * 2
