"""Tests for activity and event tools."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import activities
from tests.conftest import call_tool, register_operations
from tests.spec_utils import load_spec


@pytest.fixture
def mcp() -> FastMCP:
    """Return an MCP instance with the activities/events tools registered."""
    mcp = FastMCP("test-arcane")
    activities.register(mcp)
    return mcp


@pytest.fixture
def ops_mcp(mcp: FastMCP) -> FastMCP:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


def _page(data: list[dict[str, Any]], has_next: bool = False) -> dict[str, Any]:
    """Build a v3 paginated envelope."""
    return {
        "data": data,
        "pagination": {"hasNextPage": has_next, "currentPage": 1, "itemsPerPage": len(data)},
        "success": True,
    }


# ── activities ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_activities_stops_at_the_limit(mcp: Any, httpx_mock: Any) -> None:
    """list_activities asks for one bounded page (it used to merge every page); lists are in test_activity_event_lists.py."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/activities",
        method="GET",
        match_params={"start": "0", "limit": "1", "includeTotal": "true"},
        json=_page([{"id": "act1"}], has_next=True),
    )

    result = await call_tool(mcp, "list_activities", limit=1)

    assert [activity["id"] for activity in result["items"]] == ["act1"]
    assert result["has_more"] is True and result["next_start"] == 1
    assert len(httpx_mock.get_requests()) == 1


ACTIVITY_URL = "http://localhost:3552/api/agents/0/activities/act1"
ACTIVITY_DETAIL: dict[str, Any] = {
    "success": True,
    "data": {
        "activity": {
            "id": "act1",
            "type": "project_redeploy",
            "status": "failed",
            "resourceType": "project",
            "resourceId": "p1",
            "resourceName": "radarr",
            "startedAt": "2026-12-14T08:00:00Z",
            "endedAt": "2026-12-14T08:01:10Z",
            "durationMs": 70000,
            "latestMessage": "pull failed",
            "error": "manifest unknown",
            "metadata": {"services": ["radarr"]},
            "startedBy": {"id": "u1", "username": "admin"},
        },
        "messages": [
            {"id": "m1", "activityId": "act1", "createdAt": "2026-12-14T08:00:01Z", "level": "info", "message": "Pulling radarr"},
            {"id": "m2", "activityId": "act1", "createdAt": "2026-12-14T08:01:10Z", "level": "error", "message": "x" * 900},
        ],
    },
}


@pytest.mark.asyncio
async def test_get_activity_is_compact_with_the_latest_messages(mcp: Any, httpx_mock: Any) -> None:
    """One activity plus its newest log lines as short strings; `limit` is the spec's message cap."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/activities/act1", method="GET", match_params={"limit": "50"}, json=ACTIVITY_DETAIL
    )
    result = await call_tool(mcp, "get_activity", activity_id="act1")
    assert result == {
        "activity": {
            "id": "act1",
            "type": "project_redeploy",
            "status": "failed",
            "resourceType": "project",
            "resourceName": "radarr",
            "resourceId": "p1",
            "startedAt": "2026-12-14T08:00:00Z",
            "endedAt": "2026-12-14T08:01:10Z",
            "durationMs": 70000,
            "latestMessage": "pull failed",
            "error": "manifest unknown",
        },
        "messages_returned": 2,
        "messages": ["2026-12-14T08:00:01Z info Pulling radarr", "2026-12-14T08:01:10Z error " + "x" * 200 + "..."],
    }
    assert load_spec().accepts_query_param("GET", "/agents/{id}/activities/{activityId}", "limit")


@pytest.mark.asyncio
async def test_get_activity_tail_and_detail(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=ACTIVITY_URL, match_params={"limit": "2"}, json=ACTIVITY_DETAIL)
    limited = await call_tool(mcp, "get_activity", activity_id="act1", tail=2)
    assert "latest 2 messages" in limited["note"]  # there may be earlier ones
    # Arcane serves at most 500 messages; a larger tail is lowered, detail returns its answer as is.
    httpx_mock.add_response(url=ACTIVITY_URL, match_params={"limit": "500"}, json=ACTIVITY_DETAIL)
    assert await call_tool(mcp, "get_activity", activity_id="act1", tail=9999, detail=True) == ACTIVITY_DETAIL


@pytest.mark.asyncio
async def test_get_activity_rejects_a_tail_below_one(mcp: Any, httpx_mock: Any) -> None:
    result = await call_tool(mcp, "get_activity", activity_id="act1", tail=0)
    assert "tail" in result["error"]
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_get_activity_with_500_long_messages_fits_the_budget(mcp: Any, httpx_mock: Any) -> None:
    """A 700 KB activity log: the default call returns the newest 50 lines, well inside the budget."""
    messages = [
        {"id": f"m{i}", "activityId": "act1", "createdAt": "2026-12-14T08:00:01Z", "level": "info", "message": f"{i} " + "y" * 1400}
        for i in range(50)
    ]
    body = {"success": True, "data": {"activity": ACTIVITY_DETAIL["data"]["activity"], "messages": messages}}
    httpx_mock.add_response(json=body)
    result = await call_tool(mcp, "get_activity", activity_id="act1")
    assert "truncated" not in result
    assert result["messages_returned"] == 50
    assert result["messages"][-1].startswith("2026-12-14T08:00:01Z info 49 ")
    assert len(json.dumps(result)) < 15000


@pytest.mark.asyncio
async def test_cancel_activity_uses_query_param(mcp: Any, httpx_mock: Any) -> None:
    """cancel_activity is POST /activities/{id}?action=cancel (no /cancel sub-path)."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/activities/act1",
        method="POST",
        match_params={"action": "cancel"},
        json={"success": True},
    )
    result = await call_tool(mcp, "cancel_activity", activity_id="act1")
    assert result == {"success": True}

    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/activities/act1"
    assert request.url.params["action"] == "cancel"


@pytest.mark.asyncio
async def test_clear_activity_history_needs_confirm(mcp: Any, httpx_mock: Any) -> None:
    """clear_activity_history is destructive: propose first, execute on confirm."""
    proposal = await call_tool(mcp, "clear_activity_history", dry_run=False)
    assert proposal["confirmation_token"]
    assert httpx_mock.get_requests() == []

    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/activities/history",
        method="DELETE",
        json={"success": True},
    )
    ops = register_operations(mcp)
    result = await call_tool(
        ops,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result == {"success": True}
    assert httpx_mock.get_requests()[0].method == "DELETE"


# ── events ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_events_reads_the_global_collection(mcp: Any, httpx_mock: Any) -> None:
    """list_events reads one bounded page of /api/events, newest first."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/events",
        method="GET",
        match_params={"start": "0", "limit": "1", "includeTotal": "true", "sort": "timestamp", "order": "desc"},
        json=_page([{"id": "ev1"}], has_next=True),
    )

    result = await call_tool(mcp, "list_events", limit=1)

    assert [event["id"] for event in result["items"]] == ["ev1"]
    assert result["has_more"] is True
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_get_environment_events_uses_agent_route(mcp: Any, httpx_mock: Any) -> None:
    """v3 renamed /events/environment/{id} to /events/agent/{id}."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/events/agent/env-42",
        method="GET",
        match_params={"start": "0", "limit": "50", "includeTotal": "true", "sort": "timestamp", "order": "desc"},
        json=_page([{"id": "ev1"}]),
    )
    result = await call_tool(mcp, "get_environment_events", environment_id="env-42")

    assert [event["id"] for event in result["items"]] == ["ev1"]
    assert httpx_mock.get_requests()[0].url.path == "/api/events/agent/env-42"


@pytest.mark.asyncio
async def test_delete_event_needs_confirm(ops_mcp: Any, httpx_mock: Any) -> None:
    """delete_event proposes DELETE /api/events/{id} and runs it on confirm."""
    proposal = await call_tool(ops_mcp, "delete_event", event_id="ev1")
    assert proposal["classification"] == "destructive_write"
    assert httpx_mock.get_requests() == []

    httpx_mock.add_response(
        url="http://localhost:3552/api/events/ev1",
        method="DELETE",
        json={"success": True},
    )
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result == {"success": True}
    assert httpx_mock.get_requests()[0].url.path == "/api/events/ev1"


# ── path safety (review finding 4) ────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "param"),
    [
        ("get_activity", "activity_id"),
        ("cancel_activity", "activity_id"),
        ("get_environment_events", "environment_id"),
        ("delete_event", "event_id"),
        ("list_activities", "env_id"),
    ],
)
@pytest.mark.parametrize("value", ["..", ".", "", "%2e%2e"])
async def test_activity_tools_reject_dot_and_empty_ids(mcp: FastMCP, httpx_mock: Any, tool_name: str, param: str, value: str) -> None:
    """A dot/empty ID is refused with an error result: no request, no confirmation token."""
    tokens_before = len(get_token_store())
    result = await call_tool(mcp, tool_name, **{param: value})
    assert set(result) == {"error"}
    assert "Invalid path segment" in result["error"]
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
async def test_clear_activity_history_rejects_dot_env_id_before_issuing_token(mcp: FastMCP, httpx_mock: Any) -> None:
    tokens_before = len(get_token_store())
    result = await call_tool(mcp, "clear_activity_history", env_id="..", dry_run=False)
    assert set(result) == {"error"}
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activity_id", "raw_path"),
    [
        ("up/containers/abc", b"/api/agents/0/activities/up%2Fcontainers%2Fabc?limit=50"),
        ("a/b", b"/api/agents/0/activities/a%2Fb?limit=50"),
        ("a1?action=cancel", b"/api/agents/0/activities/a1%3Faction%3Dcancel?limit=50"),
    ],
)
async def test_get_activity_cannot_leave_the_activities_route(mcp: FastMCP, httpx_mock: Any, activity_id: str, raw_path: bytes) -> None:
    """Before the fix: ``get_activity("../containers/abc")`` used to send ``GET /api/agents/0/containers/abc``."""
    httpx_mock.add_response(status_code=404, json={"detail": "activity not found"})
    result = await call_tool(mcp, "get_activity", activity_id=activity_id)
    assert result["status_code"] == 404
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path


@pytest.mark.asyncio
async def test_cancel_activity_encodes_hostile_id(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", status_code=404, json={"detail": "activity not found"})
    result = await call_tool(mcp, "cancel_activity", activity_id="up/containers/abc")
    assert result["status_code"] == 404
    assert httpx_mock.get_requests()[0].url.raw_path == b"/api/agents/0/activities/up%2Fcontainers%2Fabc?action=cancel"


@pytest.mark.asyncio
async def test_get_environment_events_encodes_hostile_id(mcp: FastMCP, httpx_mock: Any) -> None:
    """Before the fix: ``environment_id="../../users"`` used to page ``GET /api/users``."""
    httpx_mock.add_response(status_code=404, json={"detail": "not found"})
    result = await call_tool(mcp, "get_environment_events", environment_id="up/up/users")
    assert result["status_code"] == 404
    assert httpx_mock.get_requests()[0].url.raw_path.startswith(b"/api/events/agent/up%2Fup%2Fusers?")


@pytest.mark.asyncio
async def test_delete_event_replays_the_encoded_path(mcp: FastMCP, httpx_mock: Any) -> None:
    """Before the fix: ``delete_event("../users/u1")`` confirmed into ``DELETE /api/users/u1``."""
    register_operations(mcp)
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "event not found"})
    proposal = await call_tool(mcp, "delete_event", event_id="up/users/u1")
    assert proposal["target"] == "up/users/u1"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/events/up%2Fusers%2Fu1"

    result = await call_tool(mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result["status_code"] == 404
    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/api/events/up%2Fusers%2Fu1"
