"""Tests for activity and event tools."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import activities
from tests.conftest import audit_entries, call_tool, call_tool_error, register_operations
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
    result = await call_tool_error(mcp, "get_activity", activity_id="act1", tail=0)
    assert "tail" in result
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
    """clear_activity_history is destructive: propose first (with the count), execute on confirm."""
    httpx_mock.add_response(url=ACTIVITIES, method="GET", match_params=FINISHED, json=counted(37))
    proposal = await call_tool(mcp, "clear_activity_history", dry_run=False)
    assert proposal["confirmation_token"]
    assert proposal["would_delete"] == 37
    assert proposal["warning"] == (
        "Deletes every finished activity of environment 0 with its log messages; this cannot be undone. "
        "Queued and running activities stay. Right now that is 37 activities."
    )
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]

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
    )
    assert result == {"success": True}
    assert httpx_mock.get_requests()[-1].method == "DELETE"


ACTIVITIES = "http://localhost:3552/api/agents/0/activities"
FINISHED = {"status": "success,failed,cancelled", "start": "0", "limit": "1", "includeTotal": "true"}


def counted(total: int) -> dict[str, Any]:
    """One page of the activity list as ``limit=1&includeTotal=true`` returns it."""
    rows = [{"id": "act-1", "status": "success"}] if total else []
    return {"success": True, "data": rows, "pagination": {"totalItems": total, "hasNextPage": total > 1}}


def test_clear_history_statuses_are_filter_values_of_the_v311_spec() -> None:
    """The dry run counts with the list's ``status`` filter and ``includeTotal``; both must exist."""
    spec = load_spec()
    assert spec.accepts_query_param("GET", "/agents/{id}/activities", "status")
    assert spec.accepts_query_param("GET", "/agents/{id}/activities", "includeTotal")
    assert activities.FINISHED_STATUSES == ("success", "failed", "cancelled")


@pytest.mark.asyncio
async def test_clear_activity_history_dry_run_counts_what_would_go(mcp: Any, httpx_mock: Any) -> None:
    """The default call is a dry run: one GET, the number of finished activities, nothing deleted or proposed."""
    httpx_mock.add_response(url=ACTIVITIES, method="GET", match_params=FINISHED, json=counted(412))
    result = await call_tool(mcp, "clear_activity_history")
    assert result == {
        "dry_run": True,
        "action": "clear_activity_history",
        "target": "0",
        "would_delete": 412,
        "note": "Finished activities (success, failed, cancelled) and their log messages would be deleted. "
        "Queued and running activities stay.",
        "next_step": "Nothing was deleted. Call again with dry_run=false to clear the history.",
    }
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]
    assert len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_clear_activity_history_dry_run_without_a_total_says_unknown(mcp: Any, httpx_mock: Any) -> None:
    """``totalItems = -1`` (no total computed) is not reported as a count."""
    httpx_mock.add_response(method="GET", json={"success": True, "data": [], "pagination": {"totalItems": -1}})
    result = await call_tool(mcp, "clear_activity_history")
    assert result["would_delete"] == "unknown"


@pytest.mark.asyncio
async def test_clear_activity_history_dry_run_reports_a_failed_read_as_an_error(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="GET", status_code=403, json={"detail": "forbidden"})
    error = await call_tool_error(mcp, "clear_activity_history")
    assert error.startswith("clear_activity_history failed: GET /api/agents/0/activities failed: HTTP 403")


@pytest.mark.asyncio
async def test_clear_activity_history_without_confirmation_mode_is_one_request(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{ACTIVITIES}/history", method="DELETE", json={"success": True, "data": {"deleted": 412}})
    result = await call_tool(mcp, "clear_activity_history", dry_run=False)
    assert result == {"success": True, "data": {"deleted": 412}}
    assert [request.method for request in httpx_mock.get_requests()] == ["DELETE"]
    done = audit_entries("operation_result")[-1]
    assert (done["action"], done["target"], done["mode"], done["success"]) == ("clear_activity_history", "0", "none", True)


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
    assert proposal["classification"] == "destructive"
    assert proposal["warning"] == "Deletes event ev1 from Arcane's event log; the record cannot be restored."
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
    result = await call_tool_error(mcp, tool_name, **{param: value})
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
async def test_clear_activity_history_rejects_dot_env_id_before_issuing_token(mcp: FastMCP, httpx_mock: Any) -> None:
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, "clear_activity_history", env_id="..", dry_run=False)
    assert "failed: " in result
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
    result = await call_tool_error(mcp, "get_activity", activity_id=activity_id)
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path


@pytest.mark.asyncio
async def test_cancel_activity_encodes_hostile_id(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", status_code=404, json={"detail": "activity not found"})
    result = await call_tool_error(mcp, "cancel_activity", activity_id="up/containers/abc")
    assert "HTTP 404" in result
    assert httpx_mock.get_requests()[0].url.raw_path == b"/api/agents/0/activities/up%2Fcontainers%2Fabc?action=cancel"


@pytest.mark.asyncio
async def test_get_environment_events_encodes_hostile_id(mcp: FastMCP, httpx_mock: Any) -> None:
    """Before the fix: ``environment_id="../../users"`` used to page ``GET /api/users``."""
    httpx_mock.add_response(status_code=404, json={"detail": "not found"})
    result = await call_tool_error(mcp, "get_environment_events", environment_id="up/up/users")
    assert "HTTP 404" in result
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
    assert entry.endpoint == "/api/events/up%2Fusers%2Fu1"

    result = await call_tool_error(mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/api/events/up%2Fusers%2Fu1"
