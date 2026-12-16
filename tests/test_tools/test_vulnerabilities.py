"""Path-safety tests for the vulnerability tools.

Route/shape tests live in ``test_registries_vulnerabilities_ports.py``; this
file covers how ``ignore_id`` and ``env_id`` are turned into URL path segments,
and (Phase 4) what ``unignore_vulnerability`` / ``ignore_vulnerability`` ask and log.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import vulnerabilities
from tests.conftest import audit_entries, call_tool, call_tool_error, register_operations

BASE = "http://localhost:3552/api/agents/0"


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
    )
    requests = httpx_mock.get_requests()
    assert len(requests) == 1
    assert requests[0].method == "DELETE"
    assert requests[0].url.raw_path == raw_path


# ── Phase 4: confirmation text and audit ──────────────────────────────


@pytest.mark.asyncio
async def test_unignore_proposal_says_what_is_lost(vuln_mcp: FastMCP, httpx_mock: Any) -> None:
    proposal = await call_tool(vuln_mcp, "unignore_vulnerability", ignore_id="ign-1")
    assert proposal["status"] == "confirmation_required" and proposal["classification"] == "destructive"
    assert proposal["warning"].startswith("Deletes the ignore record with its reason: the finding is reported and counted again.")
    assert httpx_mock.get_requests() == []
    assert [(entry["event"], entry["target"]) for entry in audit_entries()] == [("operation_proposed", "ign-1")]


@pytest.mark.asyncio
async def test_unignore_in_none_mode_runs_at_once_and_is_audited(
    vuln_mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{BASE}/vulnerabilities/ignored/ign-1", method="DELETE", json={"success": True})
    assert await call_tool(vuln_mcp, "unignore_vulnerability", ignore_id="ign-1") == {"success": True}
    done = audit_entries("operation_result")[-1]
    assert (done["action"], done["mode"], done["success"]) == ("unignore_vulnerability", "none", True)


@pytest.mark.asyncio
async def test_ignore_vulnerability_is_an_ungated_write_that_is_audited(vuln_mcp: FastMCP, httpx_mock: Any) -> None:
    """Ignoring hides a finding but deletes nothing and is undone with unignore_vulnerability: no confirmation, one audit entry."""
    httpx_mock.add_response(url=f"{BASE}/vulnerabilities/ignored", method="POST", json={"success": True, "data": {"id": "ign-1"}})
    result = await call_tool(
        vuln_mcp, "ignore_vulnerability", image_id="sha256:" + "ab" * 32, vulnerability_id="CVE-2026-0001", pkg_name="openssl"
    )
    assert result["data"]["id"] == "ign-1" and "confirmation_token" not in result
    (entry,) = audit_entries()
    assert (entry["event"], entry["action"], entry["mode"]) == ("operation_result", "ignore_vulnerability", "direct")
    assert entry["arguments"]["vulnerability_id"] == "CVE-2026-0001"
