"""Tests for the ports tools: path safety of ``env_id``, then filters, compact items and paging of ``list_ports``."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp import budget
from arcane_mcp.tools import ports
from tests.conftest import call_tool, call_tool_error
from tests.spec_utils import load_spec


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
    result = await call_tool_error(ports_mcp, "list_ports", env_id=env_id)
    assert "failed: " in result
    assert "Invalid path segment" in result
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
    result = await call_tool_error(ports_mcp, "list_ports", env_id=env_id)
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path.split(b"?")[0] == raw_path


# ── list_ports: filters, compact items, paging ────────────────────────

ROUTE = "/agents/{id}/ports"
FILTERS = {"search": "8080", "sort": "hostPort", "order": "desc"}
CONTAINER_ID = "4f9a1c2b3d4e" + "0" * 52


def full_port(index: int, **overrides: Any) -> dict[str, Any]:
    """A ``PortMapping`` record as Arcane builds it (``backend/internal/port/service.go``)."""
    record: dict[str, Any] = {
        "id": f"{CONTAINER_ID}:0.0.0.0:{8000 + index}:80:tcp",
        "containerId": CONTAINER_ID,
        "containerName": f"app{index}",
        "hostIp": "0.0.0.0",
        "hostPort": 8000 + index,
        "containerPort": 80,
        "protocol": "tcp",
        "isPublished": True,
        "environmentId": "0",
        "environmentName": "Local Docker",
    }
    record.update(overrides)
    return record


def envelope(rows: list[Any], total: int | None = None, has_next: bool = False) -> dict[str, Any]:
    return {"success": True, "data": rows, "pagination": {"hasNextPage": has_next, "totalItems": len(rows) if total is None else total}}


@pytest.mark.parametrize("param", [*FILTERS, "start", "limit"])
def test_every_list_ports_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", ROUTE, param)


def test_list_ports_exposes_every_filter_the_spec_has() -> None:
    assert set(load_spec().query_params("GET", ROUTE)) == {*FILTERS, "start", "limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), list(FILTERS.items()))
async def test_each_filter_reaches_the_query_string(ports_mcp: FastMCP, httpx_mock: Any, argument: str, value: str) -> None:
    httpx_mock.add_response(json=envelope([]))
    await call_tool(ports_mcp, "list_ports", **{argument: value})
    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/ports"
    assert dict(request.url.params) == {argument: value, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_unset_filters_are_not_sent(ports_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([]))
    await call_tool(ports_mcp, "list_ports")
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_compact_items_by_default(ports_mcp: FastMCP, httpx_mock: Any) -> None:
    unpublished = full_port(1, hostPort=0, hostIp="", isPublished=False)
    httpx_mock.add_response(json=envelope([full_port(0), unpublished, {}]))
    result = await call_tool(ports_mcp, "list_ports")
    assert result["items"] == [
        {
            "hostPort": 8000,
            "hostIp": "0.0.0.0",
            "containerPort": 80,
            "protocol": "tcp",
            "isPublished": True,
            "containerName": "app0",
            "containerId": "4f9a1c2b3d4e",
        },
        # exposed only: no host port / host IP, and isPublished false says so
        {"containerPort": 80, "protocol": "tcp", "isPublished": False, "containerName": "app1", "containerId": "4f9a1c2b3d4e"},
        {},
    ]
    assert (result["total"], result["returned"], result["has_more"]) == (3, 3, False)


@pytest.mark.asyncio
async def test_detail_returns_the_full_records(ports_mcp: FastMCP, httpx_mock: Any) -> None:
    rows = [full_port(0), full_port(1)]
    httpx_mock.add_response(json=envelope(rows))
    result = await call_tool(ports_mcp, "list_ports", detail=True)
    assert result["items"] == rows


@pytest.mark.asyncio
async def test_has_more_and_next_start(ports_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([full_port(i) for i in range(20, 30)], total=300, has_next=True))
    result = await call_tool(ports_mcp, "list_ports", limit=10, start=20)
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "20", "limit": "10"}
    assert (result["total"], result["returned"], result["has_more"], result["next_start"]) == (300, 10, True, 30)


@pytest.mark.asyncio
async def test_a_large_list_is_cut_to_the_budget_with_a_hint(ports_mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_MAX_RESPONSE_CHARS", "1500")
    httpx_mock.add_response(json=envelope([full_port(i) for i in range(50)], total=300, has_next=True))
    result = await call_tool(ports_mcp, "list_ports", detail=True)
    assert budget.serialized_size(result) <= 1500
    assert result["truncated"] is True
    assert 0 < result["returned"] < 50
    assert "Filter: search" in result["hint"]
