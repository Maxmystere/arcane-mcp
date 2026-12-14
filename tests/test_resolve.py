"""Project name -> UUID resolution (``arcane_mcp.resolve``)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from arcane_mcp import resolve
from arcane_mcp.client import InvalidPathError, handle_api_errors
from arcane_mcp.resolve import ProjectRef, ProjectResolutionError, project_summary, resolve_project
from tests.spec_utils import load_spec

URL = "http://localhost:3552/api/agents/0/projects"
RADARR = "11111111-1111-4111-8111-111111111111"
SYNC = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"

PROJECTS: list[dict[str, Any]] = [
    {"id": RADARR, "name": "radarr", "dirName": "radarr", "status": "running", "serviceCount": 1, "runningCount": 1},
    {"id": SYNC, "name": "sync-in", "dirName": "sync-in", "composeName": "ar-sync-in", "status": "running"},
    {"id": OTHER, "name": "Sonarr", "dirName": "sonarr-stack", "status": "stopped"},
]


def arcane(projects: list[dict[str, Any]], *, labels: dict[str, str] | None = None) -> Any:
    """A callback that answers ``GET /projects`` like Arcane v3.1.1 does.

    ``name`` is exact and case-sensitive on the name column; ``search`` is a
    case-insensitive substring over name and dirName (not composeName);
    ``label=com.docker.compose.project=<x>`` matches via ``labels``
    (``{compose project name: project id}``).
    """

    def respond(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        rows = projects
        if "name" in params:
            rows = [p for p in rows if p["name"] in params["name"].split(",")]
        if "search" in params:
            term = params["search"].lower()
            rows = [p for p in rows if term in p["name"].lower() or term in str(p.get("dirName", "")).lower()]
        if "label" in params:
            key, _, value = params["label"].partition("=")
            assert key == "com.docker.compose.project"
            rows = [p for p in rows if (labels or {}).get(value) == p["id"]]
        return httpx.Response(200, json={"success": True, "data": rows, "pagination": {"hasNextPage": False, "totalItems": len(rows)}})

    return respond


def queries(httpx_mock: Any) -> list[dict[str, str]]:
    return [{k: v for k, v in r.url.params.items() if k not in ("start", "limit", "archived")} for r in httpx_mock.get_requests()]


# ── the lookups only use parameters Arcane v3.1.1 has ─────────────────


@pytest.mark.parametrize("param", ["name", "search", "label", "archived", "start", "limit"])
def test_lookup_parameters_exist_in_the_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", "/agents/{id}/projects", param)


# ── success ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_uuid_passes_through_without_a_request(httpx_mock: Any) -> None:
    assert await resolve_project(RADARR) == ProjectRef(id=RADARR, name=None, matched="uuid")
    assert await resolve_project(RADARR.upper()) == ProjectRef(id=RADARR.upper(), name=None, matched="uuid")
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_exact_name_resolves_in_one_request(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    assert await resolve_project("radarr") == ProjectRef(id=RADARR, name="radarr", matched="name")
    request = httpx_mock.get_requests()[0]
    assert len(httpx_mock.get_requests()) == 1
    assert dict(request.url.params) == {"name": "radarr", "archived": "all", "start": "0", "limit": "100"}


@pytest.mark.asyncio
async def test_name_is_matched_case_insensitively_via_search(httpx_mock: Any) -> None:
    """``?name=`` is case-sensitive in Arcane; ``SONARR`` is found by search and compared case-insensitively."""
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    assert await resolve_project("SONARR") == ProjectRef(id=OTHER, name="Sonarr", matched="search")
    assert queries(httpx_mock) == [{"name": "SONARR"}, {"search": "SONARR"}]


@pytest.mark.asyncio
async def test_dir_name_resolves(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    assert (await resolve_project("sonarr-stack")).id == OTHER


@pytest.mark.asyncio
async def test_compose_name_resolves_when_search_returns_the_row(httpx_mock: Any) -> None:
    """composeName is compared too (search itself does not look at it, but may return the row for another reason)."""
    rows = [{"id": SYNC, "name": "sync-in", "dirName": "ar-sync-in-dir", "composeName": "ar-sync-in"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    assert await resolve_project("AR-SYNC-IN") == ProjectRef(id=SYNC, name="sync-in", matched="search")


@pytest.mark.asyncio
async def test_compose_project_label_is_the_documented_fallback(httpx_mock: Any) -> None:
    """``ar-sync-in`` is the compose project of project ``sync-in``: found through the container label, not by stripping ``ar-``."""
    rows = [{"id": SYNC, "name": "sync-in", "dirName": "sync-in"}]
    httpx_mock.add_callback(arcane(rows, labels={"ar-sync-in": SYNC}), is_reusable=True)
    assert await resolve_project("ar-sync-in") == ProjectRef(id=SYNC, name="sync-in", matched="compose-label")
    assert queries(httpx_mock) == [
        {"name": "ar-sync-in"},
        {"search": "ar-sync-in"},
        {"label": "com.docker.compose.project=ar-sync-in"},
    ]


@pytest.mark.asyncio
async def test_exact_name_wins_over_another_projects_dir_name(httpx_mock: Any) -> None:
    rows = [{"id": RADARR, "name": "radarr"}, {"id": OTHER, "name": "media", "dirName": "radarr"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    assert (await resolve_project("radarr")).id == RADARR


@pytest.mark.asyncio
async def test_archived_projects_are_included_in_the_lookup(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    await resolve_project("radarr")
    assert httpx_mock.get_requests()[0].url.params["archived"] == "all"


# ── not found ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_not_found_lists_search_candidates_with_ids(httpx_mock: Any) -> None:
    """Zero exact matches, but the search returned rows: they are the suggestions."""
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("arr")
    result = caught.value.result
    assert result["error"] == "No project matches 'arr' in environment 0."
    assert [c["id"] for c in result["candidates"]] == [RADARR, OTHER]
    assert result["candidates"][0] == {"id": RADARR, "name": "radarr", "status": "running", "serviceCount": 1, "runningCount": 1}
    assert "find_project" in result["hint"]


@pytest.mark.asyncio
async def test_prefix_is_never_stripped_but_the_close_name_is_suggested(httpx_mock: Any) -> None:
    """``ar-sync-in`` does not resolve to ``sync-in`` — it is offered as a candidate, with its id."""
    rows = [p for p in PROJECTS if p["id"] != SYNC] + [{"id": SYNC, "name": "sync-in", "dirName": "sync-in"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("ar-sync-in")
    result = caught.value.result
    assert result["error"].startswith("No project matches 'ar-sync-in'")
    assert result["candidates"] == [{"id": SYNC, "name": "sync-in"}]
    assert "ar-sync-in" in result["hint"] and "compose project or network name" in result["hint"]
    assert "no name prefix rule" in result["hint"]
    assert "find_project" in result["hint"] and "shorter search term" in result["hint"]
    # name, search, label, then exactly one bounded suggestion request
    assert queries(httpx_mock) == [
        {"name": "ar-sync-in"},
        {"search": "ar-sync-in"},
        {"label": "com.docker.compose.project=ar-sync-in"},
        {},
    ]
    assert httpx_mock.get_requests()[-1].url.params["limit"] == "100"


@pytest.mark.asyncio
async def test_not_found_with_nothing_similar(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("zzzzzz")
    result = caught.value.result
    assert result["candidates"] == []
    assert "find_project" in result["hint"] and "list_projects" in result["hint"]


@pytest.mark.asyncio
async def test_failing_suggestion_request_still_reports_not_found(httpx_mock: Any) -> None:
    empty = {"success": True, "data": [], "pagination": {}}
    for _ in range(3):
        httpx_mock.add_response(json=empty)
    httpx_mock.add_response(status_code=500, text="boom")
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("ghost")
    assert caught.value.result["candidates"] == []


@pytest.mark.asyncio
async def test_untracked_projects_without_id_are_not_candidates(httpx_mock: Any) -> None:
    rows = [{"id": "", "name": "ghost", "isDiscovered": True}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError):
        await resolve_project("ghost")


# ── ambiguity ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_two_projects_with_the_same_name_are_an_error_listing_both(httpx_mock: Any) -> None:
    rows = [{"id": RADARR, "name": "radarr", "dirName": "radarr"}, {"id": OTHER, "name": "radarr", "dirName": "radarr-test"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("radarr")
    result = caught.value.result
    assert result["error"] == "2 projects match 'radarr' in environment 0; not guessing."
    assert [c["id"] for c in result["candidates"]] == [RADARR, OTHER]
    assert result["candidates"][1] == {"id": OTHER, "name": "radarr", "dirName": "radarr-test"}
    assert "id" in result["hint"]


@pytest.mark.asyncio
async def test_case_insensitive_ambiguity(httpx_mock: Any) -> None:
    rows = [{"id": RADARR, "name": "Radarr"}, {"id": OTHER, "name": "RADARR"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("radarr")
    assert len(caught.value.result["candidates"]) == 2


@pytest.mark.asyncio
async def test_ambiguity_is_not_cached(httpx_mock: Any) -> None:
    rows = [{"id": RADARR, "name": "radarr"}, {"id": OTHER, "name": "radarr"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    for _ in range(2):
        with pytest.raises(ProjectResolutionError):
            await resolve_project("radarr")
    assert len(httpx_mock.get_requests()) == 2 * 2


# ── refusal before any request ────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["", "..", "../containers/abc", " radarr", "radarr\n", "%2e%2e"])
async def test_path_syntax_is_refused_before_any_lookup(httpx_mock: Any, ref: str) -> None:
    with pytest.raises(InvalidPathError):
        await resolve_project(ref)
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_bad_env_id_is_refused_even_for_a_uuid(httpx_mock: Any) -> None:
    with pytest.raises(InvalidPathError):
        await resolve_project(RADARR, "..")


# ── cache ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_success_is_cached_per_env_and_ref_for_60_seconds(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(resolve, "clock", lambda: now[0])
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)

    first = await resolve_project("radarr")
    now[0] += 59.9
    assert await resolve_project("radarr") is first
    assert len(httpx_mock.get_requests()) == 1

    await resolve_project("radarr", "7")  # another environment is another key
    assert len(httpx_mock.get_requests()) == 2
    assert httpx_mock.get_requests()[1].url.path == "/api/agents/7/projects"

    now[0] += 0.2  # 60.1 s after the first resolution
    await resolve_project("radarr")
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.asyncio
async def test_not_found_is_not_cached(httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True, "data": []}, is_reusable=True)
    for _ in range(2):
        with pytest.raises(ProjectResolutionError):
            await resolve_project("ghost")
    assert len(httpx_mock.get_requests()) == 8


@pytest.mark.asyncio
async def test_clear_cache(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    await resolve_project("radarr")
    resolve.clear_cache()
    await resolve_project("radarr")
    assert len(httpx_mock.get_requests()) == 2


# ── as a tool result ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolution_error_becomes_a_normal_error_result(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    calls: list[str] = []

    @handle_api_errors
    async def tool(project: str) -> Any:
        ref = await resolve_project(project)
        calls.append(ref.id)
        return {"ok": True}

    result = await tool("arr")
    assert set(result) == {"error", "candidates", "hint"}
    assert calls == []  # the tool body stopped at the resolution


def test_project_summary_is_compact_and_tolerant() -> None:
    full = {
        "id": SYNC,
        "name": "sync-in",
        "dirName": "sync-in",
        "composeName": "ar-sync-in",
        "status": "running",
        "serviceCount": 3,
        "runningCount": 3,
        "composeContent": "x" * 5000,
        "updateInfo": {"hasUpdate": True, "status": "has_update", "updateInfoByRef": {"a": {}}},
        "isArchived": False,
        "isDiscovered": True,
    }
    assert project_summary(full) == {
        "id": SYNC,
        "name": "sync-in",
        "composeName": "ar-sync-in",
        "status": "running",
        "hasUpdate": True,
        "updateStatus": "has_update",
        "serviceCount": 3,
        "runningCount": 3,
        "isDiscovered": True,
    }
    assert project_summary({}) == {}
    assert project_summary({"id": RADARR, "updateInfo": None}) == {"id": RADARR}
