"""list_activities, list_events and get_environment_events: filters, compact items, paging, client-side ``since``."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from arcane_mcp import budget
from arcane_mcp.events import event_summary, parse_since, parse_timestamp
from tests.conftest import call_tool
from tests.spec_utils import load_spec

ACTIVITIES_URL = "http://localhost:3552/api/agents/0/activities"
EVENT_TOOLS = [
    ("list_events", {}, "/events", "/api/events"),
    ("get_environment_events", {"environment_id": "env-42"}, "/events/agent/{environmentId}", "/api/events/agent/env-42"),
]
EVENT_TOOL_IDS = [tool[0] for tool in EVENT_TOOLS]
#: What the event tools send when no sort is given.
NEWEST_FIRST = {"sort": "timestamp", "order": "desc"}


def page(data: list[Any], has_next: bool = False, total: int = -1) -> dict[str, Any]:
    """An Arcane list envelope; ``totalItems`` is -1 unless ``includeTotal`` was honoured."""
    return {"success": True, "data": data, "pagination": {"hasNextPage": has_next, "totalItems": total}}


def full_activity(index: int = 0, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"7d0c1c8e-0000-4000-8000-{index:012d}",
        "type": "project_redeploy",
        "status": "failed",
        "resourceType": "project",
        "resourceId": "5f0c1c8e-1111-4222-8333-444455556666",
        "resourceName": "radarr",
        "environmentId": "0",
        "startedAt": "2026-12-14T08:00:00Z",
        "endedAt": "2026-12-14T08:01:00Z",
        "createdAt": "2026-12-14T08:00:00Z",
        "updatedAt": "2026-12-14T08:01:00Z",
        "durationMs": 60000,
        "progress": 40,
        "step": "pull",
        "latestMessage": "Pulling layer " + "x" * 400,
        "error": "pull access denied " + "y" * 400,
        "metadata": {"services": ["app", "db"], "log": "z" * 2000},
        "startedBy": {"id": "u1", "username": "admin"},
    }
    record.update(overrides)
    return record


def full_event(index: int = 0, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"9e0c1c8e-0000-4000-8000-{index:012d}",
        "timestamp": "2026-12-14T08:00:00Z",
        "createdAt": "2026-12-14T08:00:00Z",
        "updatedAt": "2026-12-14T08:00:00Z",
        "type": "container.die",
        "severity": "error",
        "title": "Container died",
        "description": "Container radarr exited with code 137. " + "d" * 400,
        "resourceType": "container",
        "resourceId": "c" * 64,
        "resourceName": "radarr",
        "environmentId": "0",
        "userId": "u1",
        "username": "admin",
        "metadata": {"exitCode": 137, "log": "z" * 2000},
    }
    record.update(overrides)
    return record


# ── activities: filters ───────────────────────────────────────────────

ACTIVITY_FILTERS = {
    "search": "radarr",
    "status": "running,queued",
    "activity_type": "project_redeploy",
    "resource_type": "project",
    "sort": "startedAt",
    "order": "asc",
}
ACTIVITY_API_NAMES = {"activity_type": "type", "resource_type": "resourceType"}


def _api(names: dict[str, str], filters: dict[str, str]) -> dict[str, str]:
    return {names.get(argument, argument): value for argument, value in filters.items()}


@pytest.mark.parametrize("param", [*_api(ACTIVITY_API_NAMES, ACTIVITY_FILTERS), "start", "limit", "includeTotal"])
def test_every_list_activities_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", "/agents/{id}/activities", param)


def test_list_activities_exposes_every_filter_the_spec_has() -> None:
    expected = {*_api(ACTIVITY_API_NAMES, ACTIVITY_FILTERS), "start", "limit", "includeTotal"}
    assert set(load_spec().query_params("GET", "/agents/{id}/activities")) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), list(ACTIVITY_FILTERS.items()))
async def test_each_activity_filter_reaches_the_query_string(mcp: Any, httpx_mock: Any, argument: str, value: str) -> None:
    httpx_mock.add_response(json=page([], total=0))
    await call_tool(mcp, "list_activities", **{argument: value})
    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/activities"
    assert dict(request.url.params) == {
        ACTIVITY_API_NAMES.get(argument, argument): value,
        "start": "0",
        "limit": "50",
        "includeTotal": "true",
    }


@pytest.mark.asyncio
async def test_activity_filters_and_paging_together(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=page([], total=0))
    await call_tool(mcp, "list_activities", env_id="env-7", limit=5, start=10, **ACTIVITY_FILTERS)
    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/env-7/activities"
    assert dict(request.url.params) == {**_api(ACTIVITY_API_NAMES, ACTIVITY_FILTERS), "start": "10", "limit": "5", "includeTotal": "true"}


@pytest.mark.asyncio
async def test_unset_activity_filters_are_not_sent(mcp: Any, httpx_mock: Any) -> None:
    """No sort is sent by default: Arcane's own order (active first, then newest) is the useful one."""
    httpx_mock.add_response(json=page([], total=0))
    await call_tool(mcp, "list_activities")
    assert set(httpx_mock.get_requests()[0].url.params) == {"start", "limit", "includeTotal"}


# ── activities: compact / detail / paging ─────────────────────────────


@pytest.mark.asyncio
async def test_activities_are_compact_by_default(mcp: Any, httpx_mock: Any) -> None:
    record = full_activity()
    httpx_mock.add_response(json=page([record, {}], total=2))
    result = await call_tool(mcp, "list_activities")
    assert result["items"] == [
        {
            "id": record["id"],
            "type": "project_redeploy",
            "status": "failed",
            "resourceType": "project",
            "resourceName": "radarr",
            "startedAt": "2026-12-14T08:00:00Z",
            "endedAt": "2026-12-14T08:01:00Z",
            "error": record["error"][:200] + "...",  # the error replaces the last progress message
        },
        {},
    ]
    assert result["total"] == 2 and result["returned"] == 2 and result["has_more"] is False


@pytest.mark.asyncio
async def test_running_activity_shows_progress_and_unnamed_resource_its_id(mcp: Any, httpx_mock: Any) -> None:
    record = full_activity(status="running", resourceName=None, endedAt=None, error=None, latestMessage="Pulling")
    httpx_mock.add_response(json=page([record], total=1))
    result = await call_tool(mcp, "list_activities")
    assert result["items"] == [
        {
            "id": record["id"],
            "type": "project_redeploy",
            "status": "running",
            "resourceType": "project",
            "resourceId": record["resourceId"],
            "startedAt": "2026-12-14T08:00:00Z",
            "progress": 40,
            "step": "pull",
            "latestMessage": "Pulling",
        }
    ]


@pytest.mark.asyncio
async def test_activity_detail_returns_the_records_unchanged(mcp: Any, httpx_mock: Any) -> None:
    records = [full_activity(0), full_activity(1)]
    httpx_mock.add_response(json=page(records, total=2))
    result = await call_tool(mcp, "list_activities", detail=True)
    assert result["items"] == records


@pytest.mark.asyncio
async def test_activity_total_of_minus_one_is_not_reported(mcp: Any, httpx_mock: Any) -> None:
    """A server that ignores includeTotal answers -1: total is null and has_more comes from hasNextPage."""
    httpx_mock.add_response(json=page([full_activity(0)], has_next=True, total=-1))
    result = await call_tool(mcp, "list_activities", limit=1)
    assert result["total"] is None
    assert result["has_more"] is True and result["next_start"] == 1


@pytest.mark.asyncio
async def test_activities_page_only_until_the_limit(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """limit=150 is two requests (100 + 50), includeTotal only on the first."""
    monkeypatch.setenv("ARCANE_MCP_MAX_RESPONSE_CHARS", "0")  # paging is the subject here, not the budget
    httpx_mock.add_response(
        url=ACTIVITIES_URL,
        match_params={"start": "0", "limit": "100", "includeTotal": "true"},
        json=page([full_activity(i) for i in range(100)], has_next=True, total=700),
    )
    httpx_mock.add_response(
        url=ACTIVITIES_URL,
        match_params={"start": "100", "limit": "50"},
        json=page([full_activity(i) for i in range(100, 150)], has_next=True),
    )
    result = await call_tool(mcp, "list_activities", limit=150)
    assert result["total"] == 700 and result["returned"] == 150
    assert result["has_more"] is True and result["next_start"] == 150
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_default_activity_list_fits_the_budget(mcp: Any, httpx_mock: Any) -> None:
    """50 full records (> 100 KB; the old tool merged every page, ~700 KB) come back whole and compact."""
    records = [full_activity(i, error="pull access denied for ghcr.io/example/radarr, repository does not exist") for i in range(50)]
    assert len(json.dumps(records)) > 100_000
    httpx_mock.add_response(json=page(records, has_next=True, total=300))
    result = await call_tool(mcp, "list_activities")
    assert budget.serialized_size(result) < budget.DEFAULT_MAX_RESPONSE_CHARS
    assert "truncated" not in result
    assert result["returned"] == 50 and result["total"] == 300


@pytest.mark.asyncio
async def test_activity_list_of_only_long_messages_is_trimmed_not_broken(mcp: Any, httpx_mock: Any) -> None:
    """Worst case: every item carries a 200-character message. The budget trims the page and says how to go on."""
    httpx_mock.add_response(json=page([full_activity(i) for i in range(50)], has_next=True, total=300))
    result = await call_tool(mcp, "list_activities")
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 30 <= result["returned"] < 50
    assert result["has_more"] is True and result["next_start"] == result["returned"]


@pytest.mark.asyncio
async def test_activity_detail_list_is_cut_to_the_budget_with_a_hint(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=page([full_activity(i) for i in range(50)], total=50))
    result = await call_tool(mcp, "list_activities", detail=True)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 0 < result["returned"] < 50
    assert result["has_more"] is True and result["next_start"] == result["returned"]
    assert "Filters: status, activity_type, resource_type, search" in result["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), [("limit", 0), ("start", -1)])
async def test_activity_bad_window_is_an_error_without_a_request(mcp: Any, httpx_mock: Any, argument: str, value: int) -> None:
    result = await call_tool(mcp, "list_activities", **{argument: value})
    assert argument in result["error"]
    assert httpx_mock.get_requests() == []


# ── events: filters ───────────────────────────────────────────────────

EVENT_FILTERS = {"search": "radarr", "severity": "error,warning", "event_type": "container,project.deploy"}
EVENT_API_NAMES = {"event_type": "type"}
EVENT_SPEC_PARAMS = {"search", "severity", "type", "sort", "order", "start", "limit", "includeTotal"}


@pytest.mark.parametrize("template", ["/events", "/events/agent/{environmentId}"])
@pytest.mark.parametrize("param", sorted(EVENT_SPEC_PARAMS))
def test_every_event_filter_exists_in_the_v311_spec(template: str, param: str) -> None:
    assert load_spec().accepts_query_param("GET", template, param)


@pytest.mark.parametrize("template", ["/events", "/events/agent/{environmentId}"])
def test_event_tools_expose_every_filter_the_spec_has_and_no_since(template: str) -> None:
    """`since` is ours (client-side): the spec has no such parameter, so it must never be sent."""
    params = set(load_spec().query_params("GET", template))
    assert params == EVENT_SPEC_PARAMS
    assert "since" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "extra", "_template", "path"), EVENT_TOOLS, ids=EVENT_TOOL_IDS)
@pytest.mark.parametrize(("argument", "value"), list(EVENT_FILTERS.items()))
async def test_each_event_filter_reaches_the_query_string(
    mcp: Any, httpx_mock: Any, tool: str, extra: dict[str, Any], _template: str, path: str, argument: str, value: str
) -> None:
    httpx_mock.add_response(json=page([], total=0))
    await call_tool(mcp, tool, **extra, **{argument: value})
    request = httpx_mock.get_requests()[0]
    assert request.url.path == path
    assert dict(request.url.params) == {
        EVENT_API_NAMES.get(argument, argument): value,
        **NEWEST_FIRST,
        "start": "0",
        "limit": "50",
        "includeTotal": "true",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "extra", "_template", "path"), EVENT_TOOLS, ids=EVENT_TOOL_IDS)
async def test_events_are_requested_newest_first_by_default(
    mcp: Any, httpx_mock: Any, tool: str, extra: dict[str, Any], _template: str, path: str
) -> None:
    """Without a sort column Arcane orders events by id, which is not chronological."""
    httpx_mock.add_response(json=page([], total=0))
    await call_tool(mcp, tool, **extra)
    assert dict(httpx_mock.get_requests()[0].url.params) == {**NEWEST_FIRST, "start": "0", "limit": "50", "includeTotal": "true"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "sent"),
    [
        ({"order": "asc"}, {"sort": "timestamp", "order": "asc"}),  # oldest first
        ({"sort": "severity"}, {"sort": "severity"}),  # Arcane's default direction (asc)
        ({"sort": "severity", "order": "desc"}, {"sort": "severity", "order": "desc"}),
    ],
)
async def test_event_sort_and_order_are_forwarded(mcp: Any, httpx_mock: Any, arguments: dict[str, str], sent: dict[str, str]) -> None:
    httpx_mock.add_response(json=page([], total=0))
    await call_tool(mcp, "list_events", limit=5, start=10, **arguments)
    assert dict(httpx_mock.get_requests()[0].url.params) == {**sent, "start": "10", "limit": "5", "includeTotal": "true"}


@pytest.mark.asyncio
async def test_event_order_is_validated_by_the_schema(mcp: Any, httpx_mock: Any) -> None:
    from fastmcp.exceptions import ToolError
    from pydantic import ValidationError

    with pytest.raises((ToolError, ValidationError)):
        await call_tool(mcp, "list_events", order="sideways")
    assert httpx_mock.get_requests() == []


# ── events: compact / detail / paging ─────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "extra", "_template", "_path"), EVENT_TOOLS, ids=EVENT_TOOL_IDS)
async def test_events_are_compact_by_default(
    mcp: Any, httpx_mock: Any, tool: str, extra: dict[str, Any], _template: str, _path: str
) -> None:
    record = full_event()
    httpx_mock.add_response(json=page([record, {}], total=2))
    result = await call_tool(mcp, tool, **extra)
    assert result["items"] == [
        {
            "id": record["id"],
            "timestamp": "2026-12-14T08:00:00Z",
            "type": "container.die",
            "severity": "error",
            "resourceType": "container",
            "resourceName": "radarr",
            "environmentId": "0",
            "title": "Container died",
            "description": record["description"][:160] + "...",
        },
        {},
    ]
    assert result["total"] == 2 and result["returned"] == 2 and result["has_more"] is False


def test_compact_event_falls_back_to_the_resource_id_and_drops_a_repeated_title() -> None:
    record = full_event(resourceName="", description="Container died")
    assert event_summary(record) == {
        "id": record["id"],
        "timestamp": "2026-12-14T08:00:00Z",
        "type": "container.die",
        "severity": "error",
        "resourceType": "container",
        "resourceId": "c" * 64,
        "environmentId": "0",
        "title": "Container died",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "extra", "_template", "_path"), EVENT_TOOLS, ids=EVENT_TOOL_IDS)
async def test_event_detail_returns_the_records_unchanged(
    mcp: Any, httpx_mock: Any, tool: str, extra: dict[str, Any], _template: str, _path: str
) -> None:
    records = [full_event(0), full_event(1)]
    httpx_mock.add_response(json=page(records, total=2))
    result = await call_tool(mcp, tool, detail=True, **extra)
    assert result["items"] == records


@pytest.mark.asyncio
async def test_event_paging_has_more_and_unknown_total(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=page([full_event(0), full_event(1)], has_next=True, total=-1))
    result = await call_tool(mcp, "list_events", limit=2, start=4)
    assert dict(httpx_mock.get_requests()[0].url.params) == {**NEWEST_FIRST, "start": "4", "limit": "2", "includeTotal": "true"}
    assert result["total"] is None
    assert result["returned"] == 2 and result["start"] == 4
    assert result["has_more"] is True and result["next_start"] == 6


@pytest.mark.asyncio
async def test_default_event_list_fits_the_budget(mcp: Any, httpx_mock: Any) -> None:
    records = [full_event(i, description="Container radarr exited with code 137 (OOM killed) after 3 restarts") for i in range(50)]
    assert len(json.dumps(records)) > 100_000
    httpx_mock.add_response(json=page(records, has_next=True, total=5000))
    result = await call_tool(mcp, "list_events")
    assert budget.serialized_size(result) < budget.DEFAULT_MAX_RESPONSE_CHARS
    assert "truncated" not in result
    assert result["returned"] == 50 and result["total"] == 5000


@pytest.mark.asyncio
async def test_event_list_of_only_long_descriptions_is_trimmed_not_broken(mcp: Any, httpx_mock: Any) -> None:
    """Worst case: every description fills its 200 characters. The budget trims the page and says how to go on."""
    httpx_mock.add_response(json=page([full_event(i) for i in range(50)], has_next=True, total=5000))
    result = await call_tool(mcp, "list_events")
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 30 <= result["returned"] < 50
    assert result["has_more"] is True and result["next_start"] == result["returned"]


@pytest.mark.asyncio
@pytest.mark.parametrize("since", [None, "2026-01-01T00:00:00Z"])
async def test_event_detail_list_is_cut_to_the_budget_with_a_hint(mcp: Any, httpx_mock: Any, since: str | None) -> None:
    httpx_mock.add_response(json=page([full_event(i) for i in range(50)], total=50))
    arguments = {"since": since} if since else {}
    result = await call_tool(mcp, "list_events", detail=True, **arguments)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 0 < result["returned"] < 50
    assert result["has_more"] is True and result["next_start"] == result["returned"]
    assert "Filters: severity, event_type, search, since" in result["hint"]


# ── events: since (client-side) ───────────────────────────────────────

T0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


def timeline(count: int) -> list[dict[str, Any]]:
    """`count` events, newest first, one minute apart: event i happened at T0 - i minutes."""
    return [full_event(i, timestamp=(T0 - timedelta(minutes=i)).isoformat().replace("+00:00", "Z"), description="") for i in range(count)]


def serve(events: list[dict[str, Any]]) -> Any:
    """An Arcane that pages `events` by start/limit like the real one."""

    def callback(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"])
        limit = int(request.url.params["limit"])
        rows = events[start : start + limit]
        return httpx.Response(200, json=page(rows, has_next=start + limit < len(events)))

    return callback


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "extra", "_template", "path"), EVENT_TOOLS, ids=EVENT_TOOL_IDS)
async def test_since_keeps_newer_events_and_is_never_sent(
    mcp: Any, httpx_mock: Any, tool: str, extra: dict[str, Any], _template: str, path: str
) -> None:
    httpx_mock.add_callback(serve(timeline(30)), is_reusable=True)
    result = await call_tool(mcp, tool, since="2026-12-14T11:55:00Z", severity="error", **extra)

    # Events at 12:00 .. 11:55 — the boundary is inclusive.
    assert [item["timestamp"] for item in result["items"]] == [
        f"2026-12-14T{h}:{m:02d}:00Z" for h, m in [(12, 0), *[(11, m) for m in (59, 58, 57, 56, 55)]]
    ]
    assert result["returned"] == 6
    assert result["total"] is None  # Arcane's total would count the older events too
    assert result["has_more"] is False and "next_start" not in result
    assert result["since"] == "2026-12-14T11:55:00+00:00"

    requests = httpx_mock.get_requests()
    assert len(requests) == 1
    assert requests[0].url.path == path
    assert dict(requests[0].url.params) == {"severity": "error", **NEWEST_FIRST, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_since_stops_reading_at_the_first_older_event(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Early stop: 1000 events exist, the cutoff is in the second page, the third is never requested."""
    monkeypatch.setenv("ARCANE_MCP_MAX_RESPONSE_CHARS", "0")  # the reading is the subject here, not the budget
    httpx_mock.add_callback(serve(timeline(1000)), is_reusable=True)
    result = await call_tool(mcp, "list_events", since=(T0 - timedelta(minutes=149, seconds=30)).isoformat(), limit=500)
    assert result["returned"] == 150
    assert result["has_more"] is False
    assert [dict(r.url.params)["start"] for r in httpx_mock.get_requests()] == ["0", "100"]


@pytest.mark.asyncio
async def test_since_window_larger_than_the_limit_can_be_continued(mcp: Any, httpx_mock: Any) -> None:
    events = timeline(40)
    httpx_mock.add_callback(serve(events), is_reusable=True)
    first = await call_tool(mcp, "list_events", since="2026-12-14T11:45:00Z", limit=10)
    assert first["returned"] == 10 and first["limit"] == 10
    assert first["has_more"] is True and first["next_start"] == 10

    second = await call_tool(mcp, "list_events", since="2026-12-14T11:45:00Z", limit=10, start=first["next_start"])
    assert [item["id"] for item in second["items"]] == [event["id"] for event in events[10:16]]
    assert second["start"] == 10 and second["has_more"] is False


@pytest.mark.asyncio
async def test_since_with_nothing_newer_returns_an_empty_list(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_callback(serve(timeline(30)), is_reusable=True)
    result = await call_tool(mcp, "list_events", since="2027-01-01T00:00:00Z")
    assert result["items"] == [] and result["returned"] == 0 and result["has_more"] is False
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_since_understands_offsets_and_dates(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_callback(serve(timeline(30)), is_reusable=True)
    # 12:57 at +01:00 is 11:57 UTC -> events 12:00, 11:59, 11:58, 11:57.
    offset = await call_tool(mcp, "list_events", since="2026-12-14T12:57:00+01:00")
    assert offset["returned"] == 4
    # A bare date is midnight UTC: all 30 events of that day.
    day = await call_tool(mcp, "list_events", since="2026-12-14")
    assert day["returned"] == 30 and day["since"] == "2026-12-14T00:00:00+00:00"


@pytest.mark.asyncio
async def test_since_keeps_events_whose_timestamp_cannot_be_read(mcp: Any, httpx_mock: Any) -> None:
    events = timeline(4)
    events[1]["timestamp"] = "not a time"
    del events[2]["timestamp"]
    httpx_mock.add_callback(serve(events), is_reusable=True)
    result = await call_tool(mcp, "list_events", since="2026-12-14T11:58:00Z")
    assert [item["id"] for item in result["items"]] == [event["id"] for event in events[:3]]


@pytest.mark.asyncio
async def test_since_detail_returns_full_records(mcp: Any, httpx_mock: Any) -> None:
    events = timeline(5)
    httpx_mock.add_callback(serve(events), is_reusable=True)
    result = await call_tool(mcp, "list_events", since="2026-12-14T11:59:00Z", detail=True)
    assert result["items"] == events[:2]


@pytest.mark.asyncio
@pytest.mark.parametrize("since", ["yesterday", "1h", "", "2026-13-45"])
async def test_bad_since_is_an_error_without_a_request(mcp: Any, httpx_mock: Any, since: str) -> None:
    result = await call_tool(mcp, "list_events", since=since)
    assert "since must be an ISO 8601 timestamp" in result["error"]
    assert "2026-12-14T08:00:00Z" in result["hint"]
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"sort": "severity"}, {"order": "asc"}, {"sort": "timestamp", "order": "asc"}])
async def test_since_refuses_any_other_order(mcp: Any, httpx_mock: Any, arguments: dict[str, str]) -> None:
    """The early stop is only correct newest-first, so another order is refused, not silently overridden."""
    result = await call_tool(mcp, "list_events", since="2026-12-14T00:00:00Z", **arguments)
    assert "newest-first" in result["error"]
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_since_accepts_the_explicit_default_order(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_callback(serve(timeline(3)), is_reusable=True)
    result = await call_tool(mcp, "list_events", since="2026-12-14T00:00:00Z", sort="timestamp", order="desc")
    assert result["returned"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), [("limit", 0), ("start", -1)])
@pytest.mark.parametrize("since", [None, "2026-12-14T00:00:00Z"])
async def test_event_bad_window_is_an_error_without_a_request(
    mcp: Any, httpx_mock: Any, argument: str, value: int, since: str | None
) -> None:
    arguments: dict[str, Any] = {argument: value}
    if since:
        arguments["since"] = since
    result = await call_tool(mcp, "list_events", **arguments)
    assert argument in result["error"]
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_since_limit_is_clamped_like_every_list(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_callback(serve(timeline(5)), is_reusable=True)
    result = await call_tool(mcp, "list_events", since="2026-12-14T00:00:00Z", limit=5000)
    assert result["limit"] == 1000
    assert dict(httpx_mock.get_requests()[0].url.params)["limit"] == "100"


# ── timestamp parsing ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-14T08:00:00Z", datetime(2026, 12, 14, 8, tzinfo=UTC)),
        ("2026-12-14T08:00:00.123456789Z", datetime(2026, 12, 14, 8, 0, 0, 123456, tzinfo=UTC)),  # Go's RFC3339Nano
        ("2026-12-14T09:00:00+01:00", datetime(2026, 12, 14, 9, tzinfo=timezone(timedelta(hours=1)))),
        ("2026-12-14T08:00:00", datetime(2026, 12, 14, 8, tzinfo=UTC)),  # no offset = UTC
        (" 2026-12-14 ", datetime(2026, 12, 14, tzinfo=UTC)),
    ],
)
def test_parse_timestamp(text: str, expected: datetime) -> None:
    assert parse_timestamp(text) == expected
    assert parse_since(text) == expected


@pytest.mark.parametrize("value", [None, "", "  ", "soon", 1765699200, "2026-12-14T25:00:00Z"])
def test_parse_timestamp_returns_none_for_anything_else(value: Any) -> None:
    assert parse_timestamp(value) is None
