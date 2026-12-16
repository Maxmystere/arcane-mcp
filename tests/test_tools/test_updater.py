"""Tests for updater tools."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import updater
from tests.conftest import call_tool, register_operations
from tests.spec_utils import load_spec

BASE = "http://localhost:3552/api/agents/0/updater"


@pytest.fixture
def mcp() -> FastMCP:
    """Return an MCP instance with the updater tools registered."""
    mcp = FastMCP("test-arcane")
    updater.register(mcp)
    return mcp


STATUS = {"success": True, "data": {"updatingContainers": 0, "updatingProjects": 1, "containerIds": [], "projectIds": ["p-1"]}}
JOBS = {
    "timezone": "UTC",
    "jobs": [
        {"id": "event-cleanup", "enabled": True, "schedule": "0 3 * * *"},
        {
            "id": "auto-update",
            "name": "Auto update",
            "description": "long text " * 50,
            "enabled": True,
            "schedule": "0 4 * * *",
            "nextRun": "2026-12-15T04:00:00Z",
            "lastSuccess": "2026-12-14T04:00:12Z",
            "lastError": "",
            "lastRun": {
                "id": "run-9",
                "status": "succeeded",
                "trigger": "schedule",
                "startedAt": "2026-12-14T04:00:00Z",
                "attempts": [{}] * 20,
            },
        },
    ],
}
SCHEDULES = {"autoUpdateInterval": "0 4 * * *", "pollingInterval": "0 */6 * * *"}
JOBS_BASE = "http://localhost:3552/api/agents/0/jobs"


def test_schedule_endpoints_exist_in_the_spec() -> None:
    spec = load_spec()
    assert spec.has_route("GET", "/agents/{id}/updater/status")
    assert spec.has_route("GET", "/agents/{id}/jobs")
    assert spec.has_route("GET", "/agents/{id}/jobs/schedules")
    assert "autoUpdateInterval" in spec.schema("JobScheduleConfig")["properties"]
    assert {"id", "enabled", "schedule", "nextRun", "lastRun", "lastSuccess", "lastError"} <= set(spec.schema("JobStatus")["properties"])
    assert spec.accepts_query_param("GET", "/agents/{id}/updater/history", "limit")
    assert not spec.accepts_query_param("GET", "/agents/{id}/updater/history", "start")
    assert "projectId" not in spec.schema("AutoUpdateRecord")["properties"]


@pytest.mark.asyncio
async def test_updater_status_includes_the_schedule(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/status", json=STATUS)
    httpx_mock.add_response(url=f"{JOBS_BASE}/schedules", json=SCHEDULES)
    httpx_mock.add_response(url=JOBS_BASE, json=JOBS)
    result = await call_tool(mcp, "get_updater_status", agent_token="tok")
    assert result["data"] == STATUS["data"]
    assert result["schedule"] == {
        "cron": "0 4 * * *",
        "job": {
            "id": "auto-update",
            "enabled": True,
            "schedule": "0 4 * * *",
            "nextRun": "2026-12-15T04:00:00Z",
            "lastSuccess": "2026-12-14T04:00:12Z",
            "lastRun": {"status": "succeeded", "trigger": "schedule", "startedAt": "2026-12-14T04:00:00Z"},
        },
    }
    assert "autoUpdate and pollingEnabled" in result["schedule_note"]
    assert all(request.headers["X-Arcane-Agent-Token"] == "tok" for request in httpx_mock.get_requests())
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.asyncio
async def test_updater_status_accepts_enveloped_job_responses(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/status", json=STATUS)
    httpx_mock.add_response(url=f"{JOBS_BASE}/schedules", json={"success": True, "data": SCHEDULES})
    httpx_mock.add_response(url=JOBS_BASE, json={"success": True, "data": JOBS})
    result = await call_tool(mcp, "get_updater_status")
    assert result["schedule"]["cron"] == "0 4 * * *"
    assert result["schedule"]["job"]["nextRun"] == "2026-12-15T04:00:00Z"


@pytest.mark.asyncio
async def test_updater_status_says_so_when_the_schedule_is_unavailable(mcp: FastMCP, httpx_mock: Any) -> None:
    """Both schedule calls fail: the status still comes back, with schedule null and the reason."""
    httpx_mock.add_response(url=f"{BASE}/status", json=STATUS)
    httpx_mock.add_response(url=f"{JOBS_BASE}/schedules", status_code=403, text="forbidden")
    httpx_mock.add_response(url=JOBS_BASE, status_code=500, text="boom")
    result = await call_tool(mcp, "get_updater_status")
    assert result["data"] == STATUS["data"]
    assert result["schedule"] is None
    note = result["schedule_note"]
    assert note.startswith("The auto-update schedule is not available.")
    assert "Could not read the job schedules" in note and "403" in note
    assert "Could not read the scheduler jobs" in note and "500" in note
    assert "error" not in result


@pytest.mark.asyncio
async def test_updater_status_with_partial_schedule(mcp: FastMCP, httpx_mock: Any) -> None:
    """The cron is known, the job list has no auto-update job: report what there is and say what is missing."""
    httpx_mock.add_response(url=f"{BASE}/status", json=STATUS)
    httpx_mock.add_response(url=f"{JOBS_BASE}/schedules", json=SCHEDULES)
    httpx_mock.add_response(url=JOBS_BASE, json={"jobs": [{"id": "event-cleanup"}]})
    result = await call_tool(mcp, "get_updater_status")
    assert result["schedule"] == {"cron": "0 4 * * *"}
    assert "lists no 'auto-update' job" in result["schedule_note"]


def _record(i: int, **overrides: Any) -> dict[str, Any]:
    record = {
        "id": f"rec-{i}",
        "resourceType": "container",
        "resourceId": f"{i:064x}",
        "resourceName": f"radarr-{i}",
        "status": "completed",
        "updateAvailable": True,
        "updateApplied": True,
        "startTime": "2026-12-14T04:00:00Z",
        "endTime": "2026-12-14T04:01:00Z",
        "oldImageVersions": {"radarr": "6.0.4"},
        "newImageVersions": {"radarr": "6.1.0"},
        "details": {"big": "x" * 400},
        "createdAt": "2026-12-14T04:00:00Z",
        "updatedAt": "2026-12-14T04:01:00Z",
    }
    record.update(overrides)
    return record


@pytest.mark.asyncio
async def test_updater_history_is_compact_and_limited(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True, "data": [_record(i) for i in range(6)]})
    result = await call_tool(mcp, "get_updater_history", limit=5)
    # The endpoint only has `limit`; one extra record reveals whether there is more.
    assert dict(httpx_mock.get_requests()[0].url.params) == {"limit": "6"}
    assert result["returned"] == 5 and result["limit"] == 5 and result["start"] == 0
    assert result["total"] is None
    assert result["has_more"] is True and result["next_start"] == 5
    assert result["items"][0] == {
        "id": "rec-0",
        "resourceType": "container",
        "resourceName": "radarr-0",
        "resourceId": "0" * 12,
        "status": "completed",
        "updateAvailable": True,
        "updateApplied": True,
        "startTime": "2026-12-14T04:00:00Z",
        "endTime": "2026-12-14T04:01:00Z",
        "oldImageVersions": {"radarr": "6.0.4"},
        "newImageVersions": {"radarr": "6.1.0"},
    }
    assert "not projects" in result["note"]
    assert "not an activity id" in result["note"]
    assert 'activity_type="auto_update"' in result["note"]  # the argument list_activities really has


@pytest.mark.asyncio
async def test_updater_history_defaults_and_paging(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True, "data": [_record(i) for i in range(12)]}, is_reusable=True)
    default = await call_tool(mcp, "get_updater_history")
    assert dict(httpx_mock.get_requests()[0].url.params) == {"limit": "51"}
    assert default["returned"] == 12 and default["has_more"] is False

    page = await call_tool(mcp, "get_updater_history", limit=5, start=10)
    assert dict(httpx_mock.get_requests()[1].url.params) == {"limit": "16"}
    assert [item["id"] for item in page["items"]] == ["rec-10", "rec-11"]
    assert page["has_more"] is False


@pytest.mark.asyncio
async def test_updater_history_detail_and_project_records(mcp: FastMCP, httpx_mock: Any) -> None:
    project_id = "6b1f0c1e-7a3d-4c55-9e0f-2a6f3b1c9d10"
    rows = [_record(0, resourceType="project", resourceId=project_id, updateApplied=False, error="e" * 900)]
    httpx_mock.add_response(json={"success": True, "data": rows}, is_reusable=True)
    compact = (await call_tool(mcp, "get_updater_history"))["items"][0]
    assert compact["resourceId"] == project_id  # a project UUID is never shortened
    assert "oldImageVersions" not in compact  # nothing was applied
    assert len(compact["error"]) == 203
    assert "details" not in compact

    full = await call_tool(mcp, "get_updater_history", detail=True)
    assert full["items"] == rows
    assert "not projects" in full["note"]


@pytest.mark.asyncio
async def test_updater_history_bad_limit(mcp: FastMCP, httpx_mock: Any) -> None:
    result = await call_tool(mcp, "get_updater_history", limit=0)
    assert set(result) == {"error"} and "limit" in result["error"]
    assert httpx_mock.get_requests() == []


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
