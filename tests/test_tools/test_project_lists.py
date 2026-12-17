"""list_projects filters / compact output, find_project, projects_with_updates, name resolution per tool.

Includes the Phase 3 acceptance scenario: from the name "radarr" to its UUID in
one small call, and a default ``list_projects()`` over ~40 full project records
that stays under the response budget.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from arcane_mcp import budget, resolve
from arcane_mcp.safety import get_token_store
from tests.conftest import PROJECT_ID, call_tool, call_tool_error, project_lookup
from tests.spec_utils import load_spec
from tests.test_resolve import arcane

BASE = "http://localhost:3552/api/agents/0"
COMPOSE = "services:\n" + "".join(
    f"  svc{i}:\n    image: ghcr.io/example/app{i}:latest\n    environment:\n      - KEY=value\n" for i in range(12)
)
NAMES = ["radarr", "sonarr", "sync-in", "prowlarr", "jellyfin", "immich", "paperless", "vaultwarden", "traefik", "grafana"]


def full_project(index: int, name: str | None = None, **overrides: Any) -> dict[str, Any]:
    """A project record as heavy as the real ones (~2 KB: compose content, services, update info)."""
    name = name or (NAMES[index] if index < len(NAMES) else f"stack-{index:02d}")
    image = f"ghcr.io/example/{name}:latest"
    record: dict[str, Any] = {
        "id": str(uuid.UUID(int=index + 1)),
        "name": name,
        "dirName": name,
        "path": f"/app/data/projects/{name}",
        "status": "running",
        "serviceCount": 2,
        "runningCount": 2,
        "composeContent": COMPOSE,
        "envContent": "TZ=Europe/Berlin\n" * 10,
        "services": [{"name": "app", "image": image, "environment": {"A": "b"}}, {"name": "db", "image": "postgres:16"}],
        "runtimeServices": [{"name": "app", "image": image, "containerId": "c" * 64, "status": "running"}],
        "updateInfo": {
            "hasUpdate": index % 5 == 0,
            "status": "has_update" if index % 5 == 0 else "up_to_date",
            "imageCount": 2,
            "updatedImageRefs": [image] if index % 5 == 0 else [],
            "updateInfoByRef": {image: {"currentDigest": "sha256:" + "a" * 64, "latestDigest": "sha256:" + "b" * 64}},
        },
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-12-01T00:00:00Z",
    }
    record.update(overrides)
    return record


FORTY = [full_project(i) for i in range(40)]


# ── filters ───────────────────────────────────────────────────────────

FILTERS = {
    "search": "radarr",
    "status": "running,stopped",
    "updates": "has_update",
    "name": "radarr,sonarr",
    "tags": "media",
    "label": "com.docker.compose.project=radarr",
    "archived": "all",
    "sort": "name",
    "order": "desc",
}


@pytest.mark.parametrize("param", [*FILTERS, "start", "limit"])
def test_every_list_projects_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", "/agents/{id}/projects", param)


def test_list_projects_exposes_every_filter_the_spec_has() -> None:
    """No server-side filter of GET /projects is left unexposed."""
    assert set(load_spec().query_params("GET", "/agents/{id}/projects")) == {*FILTERS, "start", "limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), list(FILTERS.items()))
async def test_each_filter_reaches_the_query_string(mcp: Any, httpx_mock: Any, argument: str, value: str) -> None:
    httpx_mock.add_response(json={"data": [], "pagination": {"hasNextPage": False, "totalItems": 0}})
    await call_tool(mcp, "list_projects", **{argument: value})
    params = dict(httpx_mock.get_requests()[0].url.params)
    assert params == {argument: value, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_all_filters_and_paging_together(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"data": [], "pagination": {"hasNextPage": False, "totalItems": 0}})
    await call_tool(mcp, "list_projects", limit=5, start=10, **FILTERS)
    assert dict(httpx_mock.get_requests()[0].url.params) == {**FILTERS, "start": "10", "limit": "5"}


@pytest.mark.asyncio
async def test_unset_filters_are_not_sent(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"data": [], "pagination": {}})
    await call_tool(mcp, "list_projects")
    assert set(httpx_mock.get_requests()[0].url.params) == {"start", "limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), [("updates", "sometimes"), ("order", "sideways"), ("archived", "false")])
async def test_enum_filters_are_validated_by_the_schema(mcp: Any, httpx_mock: Any, argument: str, value: str) -> None:
    from fastmcp.exceptions import ToolError
    from pydantic import ValidationError

    with pytest.raises((ToolError, ValidationError)):
        await call_tool(mcp, "list_projects", **{argument: value})
    assert httpx_mock.get_requests() == []


# ── compact vs detail ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_compact_items_by_default(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"data": FORTY[:2], "pagination": {"hasNextPage": False, "totalItems": 2}})
    result = await call_tool(mcp, "list_projects")
    assert result["items"][0] == {
        "id": FORTY[0]["id"],
        "name": "radarr",
        "status": "running",
        "hasUpdate": True,
        "updateStatus": "has_update",
        "serviceCount": 2,
        "runningCount": 2,
    }
    assert result["items"][0]["id"] == str(uuid.UUID(int=1))  # the full UUID, never shortened


@pytest.mark.asyncio
async def test_compose_name_is_shown_only_when_distinct(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_project(0, "sync-in", composeName="ar-sync-in"), full_project(1, "radarr", composeName="radarr")]
    httpx_mock.add_response(json={"data": rows, "pagination": {"totalItems": 2}})
    items = (await call_tool(mcp, "list_projects"))["items"]
    assert items[0]["composeName"] == "ar-sync-in"
    assert "composeName" not in items[1]
    assert "dirName" not in items[0]


@pytest.mark.asyncio
async def test_detail_returns_the_full_records(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"data": FORTY[:2], "pagination": {"hasNextPage": False, "totalItems": 2}})
    result = await call_tool(mcp, "list_projects", detail=True)
    # Full records, except that the secret-looking env values in the compose text are masked.
    assert [{**item, "composeContent": None} for item in result["items"]] == [{**item, "composeContent": None} for item in FORTY[:2]]
    assert "KEY=" in COMPOSE and "KEY=[redacted]" in result["items"][0]["composeContent"]
    assert result["items"][0]["composeContent"].splitlines()[:3] == COMPOSE.splitlines()[:3]


@pytest.mark.asyncio
async def test_compact_tolerates_sparse_records(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"data": [{"id": PROJECT_ID}, {}, {"name": "x", "updateInfo": None}], "pagination": {}})
    assert (await call_tool(mcp, "list_projects"))["items"] == [{"id": PROJECT_ID}, {}, {"name": "x"}]


# ── acceptance: list size ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_default_list_of_40_projects_stays_under_the_budget(mcp: Any, httpx_mock: Any) -> None:
    """Phase 3 acceptance: what used to be 86 KB is a few KB, complete and not truncated."""
    assert len(json.dumps(FORTY)) > 80_000  # the unprojected payload is as large as the one that broke the agent
    httpx_mock.add_response(json={"success": True, "data": FORTY, "pagination": {"hasNextPage": False, "totalItems": 40}})
    result = await call_tool(mcp, "list_projects")
    size = budget.serialized_size(result)
    assert size < budget.DEFAULT_MAX_RESPONSE_CHARS
    assert size < 8000
    assert result["returned"] == 40 and result["total"] == 40
    assert result["has_more"] is False
    assert "truncated" not in result
    assert {item["name"] for item in result["items"]} >= {"radarr", "sync-in"}


@pytest.mark.asyncio
async def test_detail_list_is_cut_to_the_budget_with_a_hint(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True, "data": FORTY, "pagination": {"hasNextPage": False, "totalItems": 40}})
    result = await call_tool(mcp, "list_projects", detail=True)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 0 < result["returned"] < 40
    assert result["has_more"] is True
    assert result["next_start"] == result["returned"]
    assert "Filters: search, status, updates" in result["hint"]


# ── find_project ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_radarr_to_uuid_in_one_small_call(mcp: Any, httpx_mock: Any) -> None:
    """Phase 3 acceptance: one tool call, under 2 KB, although Arcane answers with full records."""
    httpx_mock.add_callback(arcane(FORTY), is_reusable=True)
    result = await call_tool(mcp, "find_project", name="radarr")
    assert budget.serialized_size(result) < 2000
    assert result["count"] == 1
    assert result["matches"] == [
        {
            "id": FORTY[0]["id"],
            "name": "radarr",
            "status": "running",
            "hasUpdate": True,
            "updateStatus": "has_update",
            "serviceCount": 2,
            "runningCount": 2,
            "match": "exact",
        }
    ]


@pytest.mark.asyncio
async def test_find_project_lists_exact_matches_before_search_matches(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_project(0, "radarr-4k"), full_project(1, "radarr"), full_project(2, "my-radarr-test")]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    result = await call_tool(mcp, "find_project", name="radarr")
    assert [(m["name"], m["match"]) for m in result["matches"]] == [
        ("radarr", "exact"),
        ("radarr-4k", "search"),
        ("my-radarr-test", "search"),
    ]
    assert all(len(m["id"]) == 36 for m in result["matches"])
    assert budget.serialized_size(result) < 2000


@pytest.mark.asyncio
async def test_find_project_by_compose_project_name(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_project(2, "sync-in")]
    httpx_mock.add_callback(arcane(rows, labels={"ar-sync-in": rows[0]["id"]}), is_reusable=True)
    result = await call_tool(mcp, "find_project", name="ar-sync-in")
    assert result["count"] == 1
    assert result["matches"][0]["name"] == "sync-in"
    assert result["matches"][0]["match"] == "compose-label"


@pytest.mark.asyncio
async def test_find_project_without_match_suggests_close_names(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(FORTY), is_reusable=True)
    result = await call_tool(mcp, "find_project", name="ar-sync-in")
    assert result["count"] == 0 and result["matches"] == []
    assert [s["name"] for s in result["suggestions"]] == ["sync-in"]
    assert result["suggestions"][0]["id"] == FORTY[2]["id"]
    assert "ar-sync-in" in result["hint"]
    assert budget.serialized_size(result) < 2000


@pytest.mark.asyncio
async def test_find_project_caps_the_number_of_matches(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(FORTY), is_reusable=True)
    result = await call_tool(mcp, "find_project", name="stack")
    assert result["count"] == 30
    assert len(result["matches"]) == 10
    assert "first 10 of 30" in result["hint"]
    assert budget.serialized_size(result) < 3000


@pytest.mark.asyncio
async def test_find_project_with_a_uuid_reads_that_project(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/projects/{FORTY[0]['id']}", json={"success": True, "data": FORTY[0]})
    result = await call_tool(mcp, "find_project", name=FORTY[0]["id"])
    assert result["matches"][0]["name"] == "radarr"
    assert "composeContent" not in result["matches"][0]


@pytest.mark.asyncio
async def test_find_project_finds_a_stopped_project_by_its_exact_compose_name(mcp: Any, httpx_mock: Any) -> None:
    """Regression: the only candidate had exactly this composeName, yet the answer was count 0 and a hint denying it."""
    rows = [*FORTY[:2], full_project(2, "sync-in", composeName="ar-sync-in", status="stopped"), *FORTY[3:]]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)  # search ignores composeName; nothing runs, so no label match
    result = await call_tool(mcp, "find_project", name="ar-sync-in")
    assert result["count"] == 1 and "suggestions" not in result
    assert result["matches"][0]["id"] == rows[2]["id"]
    assert result["matches"][0]["composeName"] == "ar-sync-in" and result["matches"][0]["match"] == "exact"

    resolve.clear_cache()
    proposal = await call_tool(mcp, "project_down", project="ar-sync-in")
    assert proposal["target"] == rows[2]["id"] and proposal["project_name"] == "sync-in"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Radarr", "SYNC-IN"])
async def test_find_project_is_case_insensitive_even_when_arcanes_search_is_not(mcp: Any, httpx_mock: Any, name: str) -> None:
    """PostgreSQL-backed Arcane: ``?search=`` is a case-sensitive LIKE."""
    httpx_mock.add_callback(arcane(FORTY, case_sensitive_search=True), is_reusable=True)
    result = await call_tool(mcp, "find_project", name=name)
    assert result["count"] == 1 and result["matches"][0]["name"] == name.lower() and result["matches"][0]["match"] == "exact"
    assert (await call_tool(mcp, "get_project", project=name))["data"]["name"] == name.lower()


@pytest.mark.asyncio
async def test_find_project_with_an_uppercase_uuid(mcp: Any, httpx_mock: Any) -> None:
    project_id = "0000abcd-0000-4000-8000-00000000abcd"
    httpx_mock.add_response(url=f"{BASE}/projects/{project_id}", json={"success": True, "data": full_project(0, id=project_id)})
    result = await call_tool(mcp, "find_project", name=project_id.upper())
    assert result["matches"][0]["id"] == project_id


@pytest.mark.asyncio
async def test_find_project_with_an_unknown_uuid_falls_back_to_the_name(mcp: Any, httpx_mock: Any) -> None:
    """A project may be *named* like a UUID; and an unknown UUID gets the usual answer, not a raw 404."""
    odd = "11111111-2222-4333-8444-555555555555"
    httpx_mock.add_callback(arcane([*FORTY, full_project(41, odd)]), is_reusable=True)
    result = await call_tool(mcp, "find_project", name=odd)
    assert result["count"] == 1 and result["matches"][0]["name"] == odd

    ghost = await call_tool(mcp, "find_project", name="99999999-9999-4999-8999-999999999999")
    assert ghost["count"] == 0 and "error" not in ghost and "status_code" not in ghost


@pytest.mark.asyncio
async def test_untracked_compose_reference_is_refused_without_fuzzy_suggestions(mcp: Any, httpx_mock: Any) -> None:
    """Regression: update_project_images(project='compose:legacy-stack') offered the look-alike 'legacy-stack-v2' "with its id"."""
    for tool, key in (("update_project_images", "project"), ("get_project", "project"), ("find_project", "name")):
        result = await call_tool_error(mcp, tool, **{key: "compose:legacy-stack"})
        assert "untracked compose project" in result
        assert "Candidates:" not in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_list_projects_marks_untracked_rows_too(mcp: Any, httpx_mock: Any) -> None:
    rows = [FORTY[0], {"id": "compose:legacy-stack", "name": "legacy-stack", "isDiscovered": True, "status": "running"}]
    httpx_mock.add_response(json={"success": True, "data": rows, "pagination": {"hasNextPage": False, "totalItems": 2}})
    result = await call_tool(mcp, "list_projects", updates="has_update")
    untracked = result["items"][1]
    assert "id" not in untracked and untracked["discoveredRef"] == "compose:legacy-stack" and "note" in untracked


# ── projects_with_updates ─────────────────────────────────────────────


def test_updates_filter_exists_in_the_spec() -> None:
    assert load_spec().accepts_query_param("GET", "/agents/{id}/projects", "updates")


@pytest.mark.asyncio
async def test_projects_with_updates_uses_the_server_filter(mcp: Any, httpx_mock: Any) -> None:
    with_updates = [p for p in FORTY if p["updateInfo"]["hasUpdate"]]
    # v3.1.1 DiscoveredUpdateRows (project/children/listing/service.go:480): ID "compose:" + project name.
    discovered = {
        "id": "compose:legacy-stack",
        "name": "legacy-stack",
        "isDiscovered": True,
        "status": "running",
        "updateInfo": {"hasUpdate": True, "status": "has_update"},
    }
    httpx_mock.add_response(json={"success": True, "data": [*with_updates, discovered], "pagination": {"hasNextPage": False}})
    result = await call_tool(mcp, "projects_with_updates")
    request = httpx_mock.get_requests()[0]
    assert dict(request.url.params) == {"updates": "has_update", "start": "0", "limit": "100"}
    assert len(httpx_mock.get_requests()) == 1
    assert result["count"] == 9 and result["filtered"] == "server" and result["has_more"] is False
    first = result["items"][0]
    assert first["id"] == FORTY[0]["id"] and first["name"] == "radarr"
    assert first["updatedImages"] == ["ghcr.io/example/radarr:latest"]
    last = result["items"][-1]
    # No `id` next to a note saying there is none: the pseudo-ID is shown under its own key.
    assert last["isDiscovered"] is True and "id" not in last
    assert last["discoveredRef"] == "compose:legacy-stack"
    assert "untracked" in last["note"] and "not a project id" in last["note"]
    assert budget.serialized_size(result) < 4000


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 422])
async def test_projects_with_updates_falls_back_to_a_client_side_filter(mcp: Any, httpx_mock: Any, status: int) -> None:
    """A server that rejects ``updates=`` (older Arcane): list everything and filter on updateInfo.hasUpdate."""

    def respond(request: httpx.Request) -> httpx.Response:
        if "updates" in request.url.params:
            return httpx.Response(status, json={"detail": "unexpected query parameter"})
        return httpx.Response(200, json={"success": True, "data": FORTY, "pagination": {"hasNextPage": False, "totalItems": 40}})

    httpx_mock.add_callback(respond, is_reusable=True)
    result = await call_tool(mcp, "projects_with_updates")
    assert result["filtered"] == "client"
    assert result["count"] == 8
    assert {item["name"] for item in result["items"]} == {p["name"] for p in FORTY if p["updateInfo"]["hasUpdate"]}
    assert "truncated" not in result
    assert "updates" not in httpx_mock.get_requests()[1].url.params


@pytest.mark.asyncio
async def test_projects_with_updates_other_errors_are_reported(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=500, text="boom")
    result = await call_tool_error(mcp, "projects_with_updates")
    assert "HTTP 500" in result
    assert len(httpx_mock.get_requests()) == 1


# ── every project tool accepts a name ─────────────────────────────────

#: tool -> (method, path suffix after /projects/{id}, extra arguments)
PROJECT_TOOLS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "get_project": ("GET", "", {}),
    "build_project": ("POST", "/build", {}),
    "archive_project": ("POST", "", {}),
    "unarchive_project": ("POST", "", {}),
    "pull_project_images": ("POST", "/deploy", {}),
    "get_project_compose": ("GET", "/compose", {}),
    "get_project_file": ("GET", "/workspace/file", {"path": "config/app.yml"}),
    "get_project_runtime": ("GET", "/runtime", {}),
}
#: Gated tools whose proposal stores one request on the project itself (redeploy_project
#: and update_project_services have their own tests in test_project_safety.py).
GATED_PROJECT_TOOLS: dict[str, tuple[str, dict[str, Any]]] = {
    "remove_project": ("DELETE", {}),
    "project_down": ("POST", {}),
    "restart_project": ("POST", {}),
    "update_project": ("PATCH", {"project_name": "renamed"}),
}
#: Gated tools that read more than the project record before they propose, or run an executor.
OTHER_GATED_PROJECT_TOOLS = ("update_project_images", "redeploy_project", "project_up", "update_project_services")


def test_no_project_tool_still_takes_project_id(mcp: Any) -> None:
    import asyncio

    tools = {tool.name: tool.parameters["properties"] for tool in asyncio.run(mcp.list_tools())}
    for name in [*PROJECT_TOOLS, *GATED_PROJECT_TOOLS, *OTHER_GATED_PROJECT_TOOLS]:
        assert "project" in tools[name], name
        assert "project_id" not in tools[name], name
    offenders = [name for name, properties in tools.items() if "project_id" in properties]
    assert offenders == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", sorted(PROJECT_TOOLS))
async def test_project_tool_resolves_a_name(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    method, suffix, extra = PROJECT_TOOLS[tool_name]
    httpx_mock.add_response(url=f"{BASE}/projects?name=radarr&archived=all&start=0&limit=100", json=project_lookup("radarr"))
    httpx_mock.add_response(method=method, content=b'{"success":true,"data":{}}\n')
    await call_tool(mcp, tool_name, project="radarr", **extra)
    lookup, action = httpx_mock.get_requests()
    assert lookup.method == "GET" and lookup.url.params["name"] == "radarr"
    assert action.method == method
    assert action.url.path == f"/api/agents/0/projects/{PROJECT_ID}{suffix}"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", sorted(GATED_PROJECT_TOOLS))
async def test_gated_project_tool_resolves_a_name_before_proposing(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    method, extra = GATED_PROJECT_TOOLS[tool_name]
    httpx_mock.add_response(url=f"{BASE}/projects?name=radarr&archived=all&start=0&limit=100", json=project_lookup("radarr"))
    proposal = await call_tool(mcp, tool_name, project="radarr", **extra)
    assert proposal["target"] == PROJECT_ID
    assert proposal["project_name"] == "radarr"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.method == method
    assert entry.endpoint == f"/api/agents/0/projects/{PROJECT_ID}"
    assert len(httpx_mock.get_requests()) == 1  # only the lookup


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", sorted([*PROJECT_TOOLS, *GATED_PROJECT_TOOLS, *OTHER_GATED_PROJECT_TOOLS]))
async def test_unknown_name_sends_no_mutating_request_and_issues_no_token(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    """Resolution failure: an MCP error naming the candidates; only GET /projects lookups were sent."""
    httpx_mock.add_callback(arcane(FORTY), is_reusable=True)
    tokens_before = len(get_token_store())
    extra = {**PROJECT_TOOLS, **{k: (v[0], "", v[1]) for k, v in GATED_PROJECT_TOOLS.items()}}.get(tool_name, ("", "", {}))[2]
    result = await call_tool_error(mcp, tool_name, project="ar-sync-in", **extra)
    assert "No project matches 'ar-sync-in' in environment 0." in result
    assert f"Candidates: sync-in (id {FORTY[2]['id']}" in result
    assert len(get_token_store()) == tokens_before
    assert {(r.method, r.url.path) for r in httpx_mock.get_requests()} == {("GET", "/api/agents/0/projects")}


@pytest.mark.asyncio
async def test_ambiguous_name_lists_all_candidates(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_project(0, "radarr"), full_project(1, "radarr", dirName="radarr-test")]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    result = await call_tool_error(mcp, "restart_project", project="radarr")
    assert "2 projects match 'radarr'" in result
    assert result.index(rows[0]["id"]) < result.index(rows[1]["id"])  # both candidates, with their ids
    assert "dirName radarr-test" in result


@pytest.mark.asyncio
async def test_uuid_is_used_without_a_lookup(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/projects/{PROJECT_ID}", json={"success": True, "data": {"id": PROJECT_ID}})
    await call_tool(mcp, "get_project", project=PROJECT_ID)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_second_call_by_name_uses_the_cache(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/projects?name=radarr&archived=all&start=0&limit=100", json=project_lookup("radarr"))
    httpx_mock.add_response(url=f"{BASE}/projects/{PROJECT_ID}", json={"success": True}, is_reusable=True)
    await call_tool(mcp, "get_project", project="radarr")
    await call_tool(mcp, "get_project", project="radarr")
    assert [r.url.path.rsplit("/", 1)[-1] for r in httpx_mock.get_requests()] == ["projects", PROJECT_ID, PROJECT_ID]


@pytest.mark.asyncio
async def test_removing_a_project_forgets_cached_names(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(
        url=f"{BASE}/projects?name=radarr&archived=all&start=0&limit=100", json=project_lookup("radarr"), is_reusable=True
    )
    await call_tool(mcp, "remove_project", project="radarr")
    await call_tool(mcp, "project_down", project="radarr")
    assert len(httpx_mock.get_requests()) == 2  # looked up again after remove_project cleared the cache


@pytest.mark.asyncio
async def test_inspect_like_result_is_cut_to_the_budget(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """get_project_compose with a huge compose file: largest field shortened, wrapper intact."""
    monkeypatch.setenv(budget.ENV_VAR, "3000")
    httpx_mock.add_response(json={"success": True, "data": {"name": "radarr", "composeContent": "services:\n" + "  a: {}\n" * 5000}})
    result = await call_tool(mcp, "get_project_compose", project=PROJECT_ID)
    assert budget.serialized_size(result) <= 3000
    assert result["truncated"] is True
    assert result["secrets_redacted"] == 0
    assert result["data"]["name"] == "radarr"
    assert result["truncated_fields"] == ["data.composeContent"]


@pytest.mark.asyncio
async def test_stream_result_is_a_summary_with_the_last_log_lines(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(budget.ENV_VAR, "2000")
    lines = [json.dumps({"log": f"#{i} pulling layer {i:05d}"}) for i in range(3000)]
    body = "\n".join(['{"activityId":"a1","type":"activity"}', *lines, '{"done":true}']) + "\n"
    httpx_mock.add_response(method="POST", content=body.encode(), headers={"content-type": "application/x-json-stream"})
    result = await call_tool(mcp, "pull_project_images", project=PROJECT_ID)
    # 3000 lines in, a summary out: the count and the last lines.  Nothing needs the budget's log trimming.
    assert budget.serialized_size(result) <= 600 and "truncated" not in result
    assert result["success"] is True and result["activityId"] == "a1"
    assert result["log_lines"] == 3000
    assert result["log_tail"] == [f"#{i} pulling layer {i:05d}" for i in range(2995, 3000)]
