"""Path-safety tests for the ports tools.

The route/pagination tests for ``list_ports`` live in
``test_registries_vulnerabilities_ports.py``; this file covers the only path
input the tool has, ``env_id``.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.tools import ports
from tests.conftest import call_tool


@pytest.fixture
def ports_mcp() -> FastMCP:
    """FastMCP instance with only the ports tools."""
    mcp = FastMCP("test-arcane-ports")
    ports.register(mcp)
    return mcp


@pytest.mark.asyncio
@pytest.mark.parametrize("env_id", ["..", ".", "", "%2e%2e"])
async def test_list_ports_rejects_dot_and_empty_env_id(ports_mcp: FastMCP, httpx_mock: Any, env_id: str) -> None:
    """A dot/empty environment ID is refused with an error result and no request."""
    result = await call_tool(ports_mcp, "list_ports", env_id=env_id)
    assert set(result) == {"error"}
    assert "Invalid path segment" in result["error"]
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_id", "raw_path"),
    [
        ("up/up/api/users", b"/api/agents/up%2Fup%2Fapi%2Fusers/ports"),
        ("0/containers/abc", b"/api/agents/0%2Fcontainers%2Fabc/ports"),
        ("0?x=1", b"/api/agents/0%3Fx%3D1/ports"),
        ("a/b", b"/api/agents/a%2Fb/ports"),
    ],
)
async def test_list_ports_cannot_leave_the_ports_route(ports_mcp: FastMCP, httpx_mock: Any, env_id: str, raw_path: bytes) -> None:
    """Before the fix: ``list_ports(env_id="../../api/users")`` used to send ``GET /api/api/users/ports``."""
    httpx_mock.add_response(status_code=404, json={"detail": "environment not found"})
    result = await call_tool(ports_mcp, "list_ports", env_id=env_id)
    assert result["status_code"] == 404
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path.split(b"?")[0] == raw_path
