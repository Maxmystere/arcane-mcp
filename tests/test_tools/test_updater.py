"""Tests for updater tools."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import updater
from tests.conftest import call_tool, register_operations

BASE = "http://localhost:3552/api/agents/0/updater"


@pytest.fixture
def mcp() -> FastMCP:
    """Return an MCP instance with the updater tools registered."""
    mcp = FastMCP("test-arcane")
    updater.register(mcp)
    return mcp


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "leaf"), [("get_updater_status", "status"), ("get_updater_history", "history")])
async def test_updater_reads(mcp: FastMCP, httpx_mock: Any, tool_name: str, leaf: str) -> None:
    """The read tools GET /updater/status and /updater/history and forward the agent token."""
    httpx_mock.add_response(url=f"{BASE}/{leaf}", method="GET", json={"ok": leaf})
    result = await call_tool(mcp, tool_name, agent_token="tok")
    assert result == {"ok": leaf}
    request = httpx_mock.get_requests()[0]
    assert request.headers["X-Arcane-Agent-Token"] == "tok"


@pytest.mark.asyncio
async def test_updater_read_http_error_shape(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/status", method="GET", status_code=500, text="boom")
    result = await call_tool(mcp, "get_updater_status")
    assert set(result) == {"error", "status_code", "detail"}
    assert result["status_code"] == 500
    assert result["detail"] == "boom"


@pytest.mark.asyncio
async def test_run_updater_requires_confirmation(mcp: FastMCP, httpx_mock: Any) -> None:
    """run_updater only issues a token; the POST is sent, without a body, on confirm_operation."""
    register_operations(mcp)
    httpx_mock.add_response(url=f"{BASE}/run", method="POST", json={"updated": 2})
    proposal = await call_tool(mcp, "run_updater")
    assert set(proposal) == {"warning", "confirmation_token", "classification", "operation_hash", "target", "action"}
    assert proposal["target"] == "0"
    assert proposal["action"] == "run_updater"
    assert proposal["classification"] == "destructive_write"
    assert httpx_mock.get_requests() == []

    result = await call_tool(mcp, "confirm_operation", token=proposal["confirmation_token"], operation_hash=proposal["operation_hash"])
    assert result == {"updated": 2}
    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.content == b""


# ── path safety (review finding 4) ────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["run_updater", "get_updater_status", "get_updater_history"])
@pytest.mark.parametrize("env_id", ["..", ".", "", "%2e%2e"])
async def test_updater_tools_reject_dot_and_empty_env_id(mcp: FastMCP, httpx_mock: Any, tool_name: str, env_id: str) -> None:
    """``env_id`` is a path segment: a dot/empty one is refused — no request, no confirmation token."""
    tokens_before = len(get_token_store())
    result = await call_tool(mcp, tool_name, env_id=env_id)
    assert set(result) == {"error"}
    assert "Invalid path segment" in result["error"]
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_id", "raw_path"),
    [
        ("up/up/users", b"/api/agents/up%2Fup%2Fusers/updater/status"),
        ("a/b", b"/api/agents/a%2Fb/updater/status"),
    ],
)
async def test_get_updater_status_encodes_hostile_env_id(mcp: FastMCP, httpx_mock: Any, env_id: str, raw_path: bytes) -> None:
    httpx_mock.add_response(status_code=404, json={"detail": "environment not found"})
    result = await call_tool(mcp, "get_updater_status", env_id=env_id)
    assert result["status_code"] == 404
    assert httpx_mock.get_requests()[0].url.raw_path == raw_path


@pytest.mark.asyncio
async def test_run_updater_replays_the_encoded_path(mcp: FastMCP, httpx_mock: Any) -> None:
    """The confirmed request goes to the encoded path stored in the token."""
    register_operations(mcp)
    httpx_mock.add_response(method="POST", status_code=404, json={"detail": "environment not found"})
    proposal = await call_tool(mcp, "run_updater", env_id="up/x")
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/up%2Fx/updater/run"

    result = await call_tool(mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result["status_code"] == 404
    assert httpx_mock.get_requests()[0].url.raw_path == b"/api/agents/up%2Fx/updater/run"
