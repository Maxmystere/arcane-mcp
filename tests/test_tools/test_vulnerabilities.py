"""Path-safety tests for the vulnerability tools.

Route/shape tests live in ``test_registries_vulnerabilities_ports.py``; this
file covers how ``ignore_id`` and ``env_id`` are turned into URL path segments.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import vulnerabilities
from tests.conftest import call_tool, call_tool_error, register_operations


@pytest.fixture
def vuln_mcp() -> FastMCP:
    """FastMCP instance with the vulnerability tools and ``confirm_operation``."""
    mcp = FastMCP("test-arcane-vulnerabilities-paths")
    vulnerabilities.register(mcp)
    return register_operations(mcp)


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_id", ["..", ".", "", "%2e%2e"])
async def test_unignore_vulnerability_rejects_dot_and_empty_ids(vuln_mcp: FastMCP, httpx_mock: Any, ignore_id: str) -> None:
    """A dot/empty ignore ID is refused before a confirmation token exists."""
    tokens_before = len(get_token_store())
    result = await call_tool_error(vuln_mcp, "unignore_vulnerability", ignore_id=ignore_id)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize("env_id", ["..", "", "%2e%2e"])
async def test_vulnerability_tools_reject_dot_env_id(vuln_mcp: FastMCP, httpx_mock: Any, env_id: str) -> None:
    """``env_id`` is a path segment too."""
    tokens_before = len(get_token_store())
    for tool_name in ("get_vulnerability_summary_all", "list_all_vulnerabilities", "list_ignored_vulnerabilities", "get_scanner_status"):
        result = await call_tool_error(vuln_mcp, tool_name, env_id=env_id)
        assert "failed: " in result, tool_name
    result = await call_tool_error(vuln_mcp, "ignore_vulnerability", image_id="i", vulnerability_id="CVE-1", pkg_name="p", env_id=env_id)
    assert "failed: " in result
    result = await call_tool_error(vuln_mcp, "unignore_vulnerability", ignore_id="ign-1", env_id=env_id)
    assert "failed: " in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
async def test_hostile_env_id_is_encoded_into_one_segment(vuln_mcp: FastMCP, httpx_mock: Any) -> None:
    """Before the fix: ``env_id="0/../../users"`` used to resolve to another API root."""
    httpx_mock.add_response(status_code=404, json={"detail": "environment not found"})
    result = await call_tool_error(vuln_mcp, "get_scanner_status", env_id="0/up/up/users")
    assert "HTTP 404" in result
    assert httpx_mock.get_requests()[0].url.raw_path == b"/api/agents/0%2Fup%2Fup%2Fusers/vulnerabilities/scanner"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ignore_id", "raw_path"),
    [
        ("up/up/containers/abc", b"/api/agents/0/vulnerabilities/ignored/up%2Fup%2Fcontainers%2Fabc"),
        ("a/b", b"/api/agents/0/vulnerabilities/ignored/a%2Fb"),
        ("ign?x=1", b"/api/agents/0/vulnerabilities/ignored/ign%3Fx%3D1"),
    ],
)
async def test_unignore_vulnerability_hostile_id_stays_on_ignored_route_when_confirmed(
    vuln_mcp: FastMCP, httpx_mock: Any, ignore_id: str, raw_path: bytes
) -> None:
    """Before the fix: a confirmed ``unignore_vulnerability("../../containers/abc")`` used to ``DELETE /api/agents/0/containers/abc``."""
    httpx_mock.add_response(status_code=404, json={"detail": "ignore not found"})
    proposal = await call_tool(vuln_mcp, "unignore_vulnerability", ignore_id=ignore_id)
    assert proposal["target"] == ignore_id
    assert httpx_mock.get_requests() == []

    await call_tool_error(
        vuln_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    requests = httpx_mock.get_requests()
    assert len(requests) == 1
    assert requests[0].method == "DELETE"
    assert requests[0].url.raw_path == raw_path
