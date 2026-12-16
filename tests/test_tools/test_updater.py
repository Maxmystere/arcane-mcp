"""Tests for updater tools."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import updater
from tests.conftest import PROPOSAL_KEYS, audit_entries, call_tool, call_tool_error, register_operations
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
    result = await call_tool_error(mcp, "get_updater_history", limit=0)
    assert "failed: " in result and "limit" in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_updater_read_http_error_shape(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/status", method="GET", status_code=500, text="boom")
    result = await call_tool_error(mcp, "get_updater_status")
    assert "failed: " in result and "HTTP" in result
    assert "HTTP 500: boom." in result


@pytest.mark.asyncio
async def test_run_updater_requires_confirmation(mcp: FastMCP, httpx_mock: Any) -> None:
    """run_updater only issues a token; the POST is sent, without a body, on confirm_operation.

    ``automatic=true`` makes the run honour the containers excluded from updates (the default of the tool).
    """
    register_operations(mcp)
    httpx_mock.add_response(url=f"{BASE}/run?automatic=true", method="POST", json={"updated": 2})
    proposal = await call_tool(mcp, "run_updater")
    assert set(proposal) == PROPOSAL_KEYS
    assert proposal["target"] == "0"
    assert proposal["action"] == "run_updater"
    assert proposal["classification"] == "destructive"
    assert httpx_mock.get_requests() == []

    result = await call_tool(mcp, "confirm_operation", token=proposal["confirmation_token"])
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
    result = await call_tool_error(mcp, tool_name, env_id=env_id)
    assert "failed: " in result
    assert "Invalid path segment" in result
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
    result = await call_tool_error(mcp, "get_updater_status", env_id=env_id)
    assert "HTTP 404" in result
    assert httpx_mock.get_requests()[0].url.raw_path == raw_path


@pytest.mark.asyncio
async def test_run_updater_replays_the_encoded_path(mcp: FastMCP, httpx_mock: Any) -> None:
    """The confirmed request goes to the encoded path stored in the token."""
    register_operations(mcp)
    httpx_mock.add_response(method="POST", status_code=404, json={"detail": "environment not found"})
    proposal = await call_tool(mcp, "run_updater", env_id="up/x")
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == "/api/agents/up%2Fx/updater/run"

    result = await call_tool_error(mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    assert httpx_mock.get_requests()[0].url.raw_path == b"/api/agents/up%2Fx/updater/run?automatic=true"


# ── run_updater: dry run and exclusions (Phase 4) ──────────────────────

#: ``UpdaterResult`` of a dry run, as the engine reports it (kit.getarcane.app/updater v0.12.4):
#: a planned resource is ``skipped`` with old / new image, one it leaves alone is ``skipped`` with a reason.
DRY_RUN = {
    "success": True,
    "data": {
        "activityId": "act-7",
        "duration": "1.2s",
        "checked": 4,
        "updated": 0,
        "skipped": 4,
        "failed": 0,
        "items": [
            {
                "resourceId": "4f9a" * 16,
                "resourceName": "radarr",
                "resourceType": "container",
                "status": "skipped",
                "updateAvailable": True,
                "oldImages": {"main": "lscr.io/linuxserver/radarr:5.2.6"},
                "newImages": {"main": "lscr.io/linuxserver/radarr:5.3.0"},
            },
            {
                "resourceId": "docker.io/library/redis:7",
                "resourceName": "docker.io/library/redis:7",
                "resourceType": "image",
                "status": "skipped",
                "oldImages": {"main": "docker.io/library/redis:7"},
                "newImages": {"main": "docker.io/library/redis:7"},
            },
            {
                "resourceId": "ab12" * 16,
                "resourceName": "db",
                "resourceType": "container",
                "status": "skipped",
                "error": "excluded by label",
            },
            {
                "resourceId": "cd34" * 16,
                "resourceName": "pinned",
                "resourceType": "container",
                "status": "skipped",
                "updateAvailable": False,
            },
        ],
    },
}


def test_dry_run_and_automatic_are_in_the_spec() -> None:
    """``UpdaterOptions.dryRun`` (body) and ``automatic`` (query) exist on POST /updater/run in v3.1.1."""
    spec = load_spec()
    assert spec.accepts_query_param("POST", "/agents/{id}/updater/run", "automatic")
    options = spec.document["components"]["schemas"]["UpdaterOptions"]["properties"]
    assert options["dryRun"]["type"] == "boolean"


@pytest.mark.asyncio
async def test_run_updater_dry_run_previews_without_confirmation(mcp: FastMCP, httpx_mock: Any) -> None:
    """dry_run=True sends ``{"dryRun": true}`` at once — nothing is pulled or recreated — and says what a run would update."""
    httpx_mock.add_response(url=f"{BASE}/run?automatic=true", method="POST", json=DRY_RUN)
    result = await call_tool(mcp, "run_updater", dry_run=True)
    assert "confirmation_token" not in result and len(get_token_store()) == 0
    (request,) = httpx_mock.get_requests()
    assert json.loads(request.content) == {"dryRun": True}

    assert result["dry_run"] is True
    assert result["would_update_count"] == 2
    assert result["would_update"] == [
        {
            "resourceType": "container",
            "resourceName": "radarr",
            "resourceId": "4f9a4f9a4f9a",
            "from": "lscr.io/linuxserver/radarr:5.2.6",
            "to": "lscr.io/linuxserver/radarr:5.3.0",
        },
        {
            "resourceType": "image",
            "resourceName": "docker.io/library/redis:7",
            "resourceId": "docker.io/library/redis:7",
            "from": "docker.io/library/redis:7",
            "to": "docker.io/library/redis:7",
        },
    ]
    assert result["not_updated_count"] == 2
    assert [(item["resourceName"], item["reason"]) for item in result["not_updated"]] == [
        ("db", "excluded by label"),
        ("pinned", "skipped"),
    ]
    assert result["checked"] == 4 and result["activityId"] == "act-7"
    assert "nothing was pulled or recreated" in result["note"] and "updater history" in result["note"]


@pytest.mark.asyncio
async def test_run_updater_dry_run_is_audited_as_a_direct_write(mcp: FastMCP, httpx_mock: Any) -> None:
    """The preview is a POST that Arcane records (activity, history rows): it is logged, with ``dryRun`` visible."""
    httpx_mock.add_response(method="POST", json=DRY_RUN)
    await call_tool(mcp, "run_updater", dry_run=True)
    (entry,) = audit_entries()
    assert (entry["event"], entry["mode"], entry["action"], entry["success"]) == ("operation_result", "direct", "run_updater", True)


@pytest.mark.asyncio
async def test_run_updater_dry_run_reports_failed_items_and_bounds_long_lists(mcp: FastMCP, httpx_mock: Any) -> None:
    items = [
        {"resourceId": f"{i:064x}", "resourceName": f"c{i}", "resourceType": "container", "status": "skipped", "updateAvailable": True}
        | {"newImages": {"main": f"app:{i}"}}
        for i in range(120)
    ]
    items.append(
        {"resourceId": "x", "resourceName": "broken", "resourceType": "container", "status": "failed", "error": "registry timeout"}
    )
    httpx_mock.add_response(method="POST", json={"success": True, "data": {"items": items, "checked": 121, "failed": 1}})
    result = await call_tool(mcp, "run_updater", dry_run=True)
    assert result["would_update_count"] == 120 and len(result["would_update"]) == updater.MAX_DRY_RUN_ITEMS
    assert result["failed"] == [{"resourceType": "container", "resourceName": "broken", "resourceId": "x", "error": "registry timeout"}]


@pytest.mark.asyncio
async def test_run_updater_honours_exclusions_unless_asked_not_to(mcp: FastMCP, httpx_mock: Any) -> None:
    """Without ``automatic=true`` Arcane's manual run also updates containers excluded from updates (updater/handler.go:55)."""
    default = await call_tool(mcp, "run_updater")
    entry = get_token_store().peek(default["confirmation_token"])
    assert entry is not None and entry.params == {"automatic": "true"} and entry.body is None
    assert "INCLUDING" not in default["warning"] and "dry_run=true" in default["warning"]

    everything = await call_tool(mcp, "run_updater", include_excluded=True)
    entry = get_token_store().peek(everything["confirmation_token"])
    assert entry is not None and entry.params is None
    assert "INCLUDING those excluded from auto-update" in everything["warning"]
    assert httpx_mock.get_requests() == []

    httpx_mock.add_response(url=f"{BASE}/run", method="POST", json=DRY_RUN)
    await call_tool(mcp, "run_updater", dry_run=True, include_excluded=True)
    assert "automatic" not in httpx_mock.get_requests()[0].url.params


@pytest.mark.asyncio
async def test_run_updater_dry_run_failure_is_an_mcp_error(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", status_code=409, json={"detail": "Failed to run updater: an update is already running"})
    text = await call_tool_error(mcp, "run_updater", dry_run=True)
    assert text.startswith("run_updater failed: POST /api/agents/0/updater/run failed: HTTP 409: Failed to run updater")


@pytest.mark.asyncio
async def test_run_updater_description_is_mode_neutral(mcp: FastMCP) -> None:
    tool = await mcp.get_tool("run_updater")
    assert "confirmation_token" not in tool.description and "Asks for confirmation" in tool.description
    assert tool.parameters["properties"]["dry_run"]["default"] is False
    assert tool.parameters["properties"]["include_excluded"]["default"] is False
