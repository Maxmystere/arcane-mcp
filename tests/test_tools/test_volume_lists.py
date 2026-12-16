"""list_volumes / list_volume_backups: filters, compact output, paging, includeTotal."""

from __future__ import annotations

from typing import Any

import pytest

from arcane_mcp import budget
from tests.conftest import call_tool, call_tool_error
from tests.spec_utils import load_spec

VOLUMES_ROUTE = "/agents/{id}/volumes"
BACKUPS_ROUTE = "/agents/{id}/volumes/{volumeName}/backups"

#: python argument -> (value passed to the tool, API query name, value on the wire)
VOLUME_FILTERS: dict[str, tuple[Any, str, str]] = {
    "search": ("radarr", "search", "radarr"),
    "in_use": (False, "inUse", "false"),
    "label": ("com.docker.compose.project=media", "label", "com.docker.compose.project=media"),
    "include_internal": (True, "includeInternal", "true"),
    "sort": ("size", "sort", "size"),
    "order": ("desc", "order", "desc"),
}
BACKUP_FILTERS: dict[str, tuple[Any, str, str]] = {
    "search": ("failed", "search", "failed"),
    "backup_type": ("system", "type", "system"),
    "sort": ("size", "sort", "size"),
    "order": ("desc", "order", "desc"),
}
VOLUME_API_NAMES = [api for _, api, _ in VOLUME_FILTERS.values()]
BACKUP_API_NAMES = [api for _, api, _ in BACKUP_FILTERS.values()]


def full_volume(index: int, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"media_vol{index}",
        "name": f"media_vol{index}",
        "driver": "local",
        "mountpoint": f"/var/lib/docker/volumes/media_vol{index}/_data",
        "scope": "local",
        "createdAt": "2026-01-01T00:00:00Z",
        "containers": [f"{index:064x}"],
        "inUse": index % 2 == 0,
        "size": 0,
        "labels": {"com.docker.compose.project": "media", "com.docker.compose.volume": f"vol{index}", "note": "x" * 300},
        "options": {"type": "none", "o": "bind", "device": f"/srv/media/{index}"},
        "usageData": {"size": -1, "refCount": 1},
    }
    record.update(overrides)
    return record


def full_backup(index: int, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"0b0b0b0b-0000-4000-8000-{index:012d}",
        "volumeName": "media_vol0",
        "createdAt": f"2026-01-{index % 28 + 1:02d}T03:00:00Z",
        "updatedAt": f"2026-01-{index % 28 + 1:02d}T03:01:00Z",
        "status": "completed",
        "size": 1024 * (index + 1),
        "type": "volume",
        "trigger": "manual",
        "format": "tar.gz",
        "destination": "local",
        "localSnapshotId": f"{index:064x}",
        "remoteSnapshotId": "",
        "remoteAvailable": False,
        "policyId": "",
        "error": "",
    }
    record.update(overrides)
    return record


SIXTY_VOLUMES = [full_volume(i) for i in range(60)]
SIXTY_BACKUPS = [full_backup(i) for i in range(60)]


def envelope(rows: list[Any], total: int | None = None, has_next: bool = False, **extra: Any) -> dict[str, Any]:
    return {
        "success": True,
        "data": rows,
        "pagination": {"hasNextPage": has_next, "totalItems": len(rows) if total is None else total},
        **extra,
    }


# ── the spec ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("param", [*VOLUME_API_NAMES, "start", "limit"])
def test_every_list_volumes_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", VOLUMES_ROUTE, param)


def test_list_volumes_exposes_every_filter_the_spec_has() -> None:
    assert set(load_spec().query_params("GET", VOLUMES_ROUTE)) == {*VOLUME_API_NAMES, "start", "limit"}


@pytest.mark.parametrize("param", [*BACKUP_API_NAMES, "start", "limit", "includeTotal"])
def test_every_list_volume_backups_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", BACKUPS_ROUTE, param)


def test_list_volume_backups_exposes_every_filter_the_spec_has() -> None:
    assert set(load_spec().query_params("GET", BACKUPS_ROUTE)) == {*BACKUP_API_NAMES, "start", "limit", "includeTotal"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "filters"),
    [("list_volumes", VOLUME_FILTERS), ("list_volume_backups", BACKUP_FILTERS)],
)
async def test_tool_arguments_are_the_filters_plus_paging(mcp: Any, tool_name: str, filters: dict[str, Any]) -> None:
    tool = await mcp.get_tool(tool_name)
    expected = {*filters, "env_id", "limit", "start", "detail", "agent_token"}
    if tool_name == "list_volume_backups":
        expected.add("name")
    assert set(tool.parameters["properties"]) == expected
    for argument in filters:
        assert tool.parameters["properties"][argument].get("description"), f"{argument} has no parameter description"


# ── list_volumes ───────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", list(VOLUME_FILTERS))
async def test_each_volume_filter_reaches_the_query_string(mcp: Any, httpx_mock: Any, argument: str) -> None:
    value, api_name, wire = VOLUME_FILTERS[argument]
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_volumes", **{argument: value})
    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/volumes"
    assert dict(request.url.params) == {api_name: wire, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_all_volume_filters_and_paging_together(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_volumes", env_id="7", limit=5, start=10, **{arg: value for arg, (value, _, _) in VOLUME_FILTERS.items()})
    request = httpx_mock.get_requests()[0]
    expected = {api: wire for _, api, wire in VOLUME_FILTERS.values()}
    assert request.url.path == "/api/agents/7/volumes"
    assert dict(request.url.params) == {**expected, "start": "10", "limit": "5"}


@pytest.mark.asyncio
async def test_unset_volume_filters_are_not_sent(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_volumes")
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "0", "limit": "50"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("value", "wire"), [(True, "true"), (False, "false")])
async def test_in_use_is_sent_as_a_lowercase_word(mcp: Any, httpx_mock: Any, value: bool, wire: str) -> None:
    """``inUse`` is string-typed in the spec; the volume filter compares it with "true" / "false"."""
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_volumes", in_use=value)
    assert httpx_mock.get_requests()[0].url.params["inUse"] == wire


@pytest.mark.asyncio
async def test_volumes_are_compact_by_default(mcp: Any, httpx_mock: Any) -> None:
    rows = [
        SIXTY_VOLUMES[0],
        full_volume(1, size=4096),
        full_volume(2, usageData={"size": 2048, "refCount": 1}),
        full_volume(3, usageData=None),
        {},
    ]
    httpx_mock.add_response(json=envelope(rows, counts={"inuse": 2, "unused": 3, "total": 5}))
    result = await call_tool(mcp, "list_volumes")
    assert result["items"] == [
        {"name": "media_vol0", "driver": "local", "inUse": True},
        {"name": "media_vol1", "driver": "local", "inUse": False, "size": 4096},
        {"name": "media_vol2", "driver": "local", "inUse": True, "size": 2048},
        {"name": "media_vol3", "driver": "local", "inUse": False},
        {},
    ]
    assert result["counts"] == {"inuse": 2, "unused": 3, "total": 5}
    assert (result["total"], result["returned"], result["start"], result["limit"], result["has_more"]) == (5, 5, 0, 50, False)
    assert "next_start" not in result
    assert "data" not in result and "pagination" not in result


@pytest.mark.asyncio
async def test_volume_detail_returns_the_full_records(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY_VOLUMES[:2]))
    result = await call_tool(mcp, "list_volumes", detail=True)
    assert result["items"] == SIXTY_VOLUMES[:2]


@pytest.mark.asyncio
async def test_volumes_has_more_and_next_start(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY_VOLUMES[20:30], total=60, has_next=True))
    result = await call_tool(mcp, "list_volumes", limit=10, start=20)
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "20", "limit": "10"}
    assert (result["total"], result["returned"], result["has_more"], result["next_start"]) == (60, 10, True, 30)


@pytest.mark.asyncio
async def test_sixty_compact_volumes_fit_but_detail_is_cut_with_a_hint(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY_VOLUMES, total=60))
    compact = await call_tool(mcp, "list_volumes", limit=100)
    assert "truncated" not in compact and compact["returned"] == 60
    assert budget.serialized_size(compact) < 6000

    httpx_mock.add_response(json=envelope(SIXTY_VOLUMES, total=60))
    result = await call_tool(mcp, "list_volumes", limit=100, detail=True)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 0 < result["returned"] < 60
    assert "Filters: search, in_use, label." in result["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"limit": 0}, {"start": -1}])
async def test_bad_paging_is_an_error_without_a_request(mcp: Any, httpx_mock: Any, kwargs: dict[str, int]) -> None:
    for tool_name, extra in (("list_volumes", {}), ("list_volume_backups", {"name": "media_vol0"})):
        result = await call_tool_error(mcp, tool_name, **extra, **kwargs)
        assert "failed: " in result
    assert httpx_mock.get_requests() == []


# ── list_volume_backups ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", list(BACKUP_FILTERS))
async def test_each_backup_filter_reaches_the_query_string(mcp: Any, httpx_mock: Any, argument: str) -> None:
    value, api_name, wire = BACKUP_FILTERS[argument]
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_volume_backups", name="media_vol0", **{argument: value})
    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/volumes/media_vol0/backups"
    assert dict(request.url.params) == {api_name: wire, "start": "0", "limit": "50", "includeTotal": "true"}


@pytest.mark.asyncio
async def test_all_backup_filters_and_paging_together(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([]))
    filters = {arg: value for arg, (value, _, _) in BACKUP_FILTERS.items()}
    await call_tool(mcp, "list_volume_backups", name="media_vol0", limit=5, start=10, **filters)
    expected = {api: wire for _, api, wire in BACKUP_FILTERS.values()}
    assert dict(httpx_mock.get_requests()[0].url.params) == {**expected, "start": "10", "limit": "5", "includeTotal": "true"}


@pytest.mark.asyncio
async def test_backup_type_only_accepts_the_two_management_types(mcp: Any) -> None:
    """``type`` is matched against BackupManagementType ("system" / "volume") in volume/service.go listBackups."""
    tool = await mcp.get_tool("list_volume_backups")
    schema = tool.parameters["properties"]["backup_type"]
    enums = [option.get("enum") for option in schema.get("anyOf", [schema]) if option.get("enum")]
    assert enums == [["system", "volume"]]


@pytest.mark.asyncio
async def test_backups_are_compact_by_default(mcp: Any, httpx_mock: Any) -> None:
    rows = [SIXTY_BACKUPS[0], full_backup(1, status="failed", size=0, type="system", error="tar: " + "e" * 400), {}]
    httpx_mock.add_response(json=envelope(rows, warnings=["remote destination unreachable"]))
    result = await call_tool(mcp, "list_volume_backups", name="media_vol0")
    assert result["items"] == [
        {
            "id": "0b0b0b0b-0000-4000-8000-000000000000",
            "volumeName": "media_vol0",
            "createdAt": "2026-01-01T03:00:00Z",
            "status": "completed",
            "size": 1024,
            "type": "volume",
        },
        {
            "id": "0b0b0b0b-0000-4000-8000-000000000001",
            "volumeName": "media_vol0",
            "createdAt": "2026-01-02T03:00:00Z",
            "status": "failed",
            "size": 0,
            "type": "system",
            "error": "tar: " + "e" * 195 + "...",
        },
        {},
    ]
    assert result["warnings"] == ["remote destination unreachable"]
    assert (result["total"], result["returned"], result["has_more"]) == (3, 3, False)


@pytest.mark.asyncio
async def test_backup_detail_returns_the_full_records(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY_BACKUPS[:2]))
    result = await call_tool(mcp, "list_volume_backups", name="media_vol0", detail=True)
    assert result["items"] == SIXTY_BACKUPS[:2]


@pytest.mark.asyncio
async def test_backups_report_the_exact_total_from_include_total(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY_BACKUPS[:10], total=60, has_next=True))
    result = await call_tool(mcp, "list_volume_backups", name="media_vol0", limit=10)
    assert httpx_mock.get_requests()[0].url.params["includeTotal"] == "true"
    assert (result["total"], result["returned"], result["has_more"], result["next_start"]) == (60, 10, True, 10)


@pytest.mark.asyncio
async def test_minus_one_is_never_reported_as_a_backup_total(mcp: Any, httpx_mock: Any) -> None:
    """Without a usable total (``totalItems = -1``) ``total`` is null and has_more follows hasNextPage."""
    httpx_mock.add_response(json=envelope(SIXTY_BACKUPS[:10], total=-1, has_next=True))
    result = await call_tool(mcp, "list_volume_backups", name="media_vol0", limit=10)
    assert result["total"] is None
    assert (result["has_more"], result["next_start"]) == (True, 10)


@pytest.mark.asyncio
async def test_include_total_is_only_sent_with_the_first_page(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY_BACKUPS[:100] + SIXTY_BACKUPS[:40], total=160, has_next=True))
    httpx_mock.add_response(json=envelope(SIXTY_BACKUPS[:20], total=-1, has_next=True))
    result = await call_tool(mcp, "list_volume_backups", name="media_vol0", limit=120)
    first, second = (dict(request.url.params) for request in httpx_mock.get_requests())
    assert first == {"start": "0", "limit": "100", "includeTotal": "true"}
    assert second == {"start": "100", "limit": "20"}
    assert (result["total"], result["returned"], result["has_more"], result["next_start"]) == (160, 120, True, 120)


@pytest.mark.asyncio
async def test_backup_detail_list_is_cut_to_the_budget_with_a_hint(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_backup(i, error="x" * 1500) for i in range(50)]
    httpx_mock.add_response(json=envelope(rows, total=50))
    compact = await call_tool(mcp, "list_volume_backups", name="media_vol0")
    assert "truncated" not in compact and compact["returned"] == 50

    httpx_mock.add_response(json=envelope(rows, total=50))
    result = await call_tool(mcp, "list_volume_backups", name="media_vol0", detail=True)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 0 < result["returned"] < 50
    assert "Filters: search, backup_type." in result["hint"]
