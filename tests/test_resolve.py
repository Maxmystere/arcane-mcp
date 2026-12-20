"""Project name -> UUID resolution (``arcane_mcp.resolve``)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from arcane_mcp import resolve
from arcane_mcp.client import InvalidPathError, ToolFailure, handle_api_errors
from arcane_mcp.resolve import ProjectRef, ProjectResolutionError, project_summary, resolve_project
from tests.spec_utils import load_spec


def parts(failure: ToolFailure) -> dict[str, Any]:
    """The three parts of a resolution failure (they are joined into the MCP error text)."""
    return {"error": failure.message, "candidates": failure.candidates, "hint": failure.hint}


URL = "http://localhost:3552/api/agents/0/projects"
RADARR = "11111111-1111-4111-8111-111111111111"
SYNC = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"

PROJECTS: list[dict[str, Any]] = [
    {"id": RADARR, "name": "radarr", "dirName": "radarr", "status": "running", "serviceCount": 1, "runningCount": 1},
    {"id": SYNC, "name": "sync-in", "dirName": "sync-in", "composeName": "ar-sync-in", "status": "running"},
    {"id": OTHER, "name": "Sonarr", "dirName": "sonarr-stack", "status": "stopped"},
]


def arcane(projects: list[dict[str, Any]], *, labels: dict[str, str] | None = None, case_sensitive_search: bool = False) -> Any:
    """A callback that answers ``GET /projects`` like Arcane v3.1.1 does.

    ``name`` is exact and case-sensitive on the name column; ``search`` is a
    substring over name and dirName (not composeName) — case-insensitive as on
    SQLite, or case-sensitive as on PostgreSQL (``case_sensitive_search``);
    ``label=com.docker.compose.project=<x>`` matches via ``labels``
    (``{compose project name: project id}``).  A project that is fetched by ID
    (``GET /projects/{id}``) is answered too, and lists are paged with
    ``start`` / ``limit`` and ``pagination.hasNextPage``.
    """

    def fold(text: str) -> str:
        return text if case_sensitive_search else text.lower()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/agents/0/projects" and "/projects/" in request.url.path:
            wanted = request.url.path.rsplit("/", 1)[1]
            for project in projects:
                if project["id"] == wanted:
                    return httpx.Response(200, json={"success": True, "data": project})
            return httpx.Response(404, json={"detail": "project not found"})
        params = request.url.params
        rows = projects
        if "name" in params:
            rows = [p for p in rows if p["name"] in params["name"].split(",")]
        if "search" in params:
            term = fold(params["search"])
            rows = [p for p in rows if term in fold(p["name"]) or term in fold(str(p.get("dirName", "")))]
        if "label" in params:
            key, _, value = params["label"].partition("=")
            assert key == "com.docker.compose.project"
            rows = [p for p in rows if (labels or {}).get(value) == p["id"]]
        start, limit = int(params.get("start", 0)), int(params.get("limit", 20))
        page = rows[start : start + limit]
        more = start + limit < len(rows)
        return httpx.Response(200, json={"success": True, "data": page, "pagination": {"hasNextPage": more, "totalItems": len(rows)}})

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
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_uppercase_uuid_is_lowercased(httpx_mock: Any) -> None:
    """Arcane IDs are lower-case and ``WHERE id = ?`` is case-sensitive: an upper-case UUID would be a 404."""
    upper = "ABCDEF12-ABCD-4ABC-8ABC-ABCDEFABCDEF"
    assert await resolve_project(upper) == ProjectRef(id=upper.lower(), name=None, matched="uuid")
    assert httpx_mock.get_requests() == []


# ── verify=True: gated tools check a UUID before they hand out a token ─


@pytest.mark.asyncio
async def test_verified_uuid_costs_one_list_request_and_learns_the_name(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    assert await resolve_project(RADARR.upper(), verify=True) == ProjectRef(id=RADARR, name="radarr", matched="uuid")
    (request,) = httpx_mock.get_requests()
    assert request.url.path == "/api/agents/0/projects"
    assert dict(request.url.params) == {"archived": "all", "start": "0", "limit": "100"}


@pytest.mark.asyncio
async def test_verify_never_reads_the_project_record(httpx_mock: Any) -> None:
    """Regression: the check was ``GET /projects/{id}``, whose answer carries the compose and .env files.

    A deployment that filters Arcane routes refuses that route, so ``redeploy_project(<uuid>)`` failed.
    """
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    await resolve_project(RADARR, verify=True)
    with pytest.raises(ProjectResolutionError):
        await resolve_project("99999999-9999-4999-8999-999999999999", verify=True)
    assert all(not r.url.path.startswith("/api/agents/0/projects/") for r in httpx_mock.get_requests())


@pytest.mark.asyncio
async def test_verify_refuses_an_id_beyond_the_rows_it_can_read(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """More projects than the scan reads and the ID not among them: unknown, so not guessed either way."""
    monkeypatch.setattr(resolve, "_MAX_PAGES", 1)
    rows = many_projects(122)
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    beyond = str(rows[110]["id"])
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project(beyond, verify=True)
    result = parts(caught.value)
    assert "could not be checked" in result["error"] and "name" in result["hint"]
    assert await resolve_project(str(rows[5]["id"]), verify=True) == ProjectRef(id=str(rows[5]["id"]), name=rows[5]["name"], matched="uuid")


@pytest.mark.asyncio
async def test_verified_uuid_that_does_not_exist_is_a_resolution_error_not_a_token(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    ghost = "99999999-9999-4999-8999-999999999999"
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project(ghost, verify=True)
    result = parts(caught.value)
    assert set(result) == {"error", "candidates", "hint"}
    assert result["error"] == f"No project matches {ghost!r} in environment 0."
    assert f"No project has the ID {ghost!r}" in result["hint"]


@pytest.mark.asyncio
async def test_project_named_like_a_uuid_is_found_by_name_when_verified(httpx_mock: Any) -> None:
    """A UUID-shaped *name*: the ID lookup is a 404, the name lookup finds it."""
    odd_name = "11111111-2222-4333-8444-555555555555"
    httpx_mock.add_callback(arcane([*PROJECTS, {"id": "44444444-4444-4444-8444-444444444444", "name": odd_name}]), is_reusable=True)
    ref = await resolve_project(odd_name, verify=True)
    assert ref == ProjectRef(id="44444444-4444-4444-8444-444444444444", name=odd_name, matched="name")


@pytest.mark.asyncio
async def test_verify_surfaces_a_server_error_instead_of_guessing(httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=502, text="bad gateway")
    with pytest.raises(httpx.HTTPStatusError) as caught:  # a tool turns it into an MCP error (handle_api_errors)
        await resolve_project(RADARR, verify=True)
    assert caught.value.response.status_code == 502
    assert len(httpx_mock.get_requests()) == 1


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
async def test_stopped_project_is_found_by_its_compose_name_through_the_list_scan(httpx_mock: Any) -> None:
    """The brief's case: project ``sync-in`` with composeName ``ar-sync-in``, not running.

    ``?search=`` does not look at compose_project_name and the label filter
    needs running containers, so only the scan of the project list finds it.
    """
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)  # no labels: nothing is running
    assert await resolve_project("ar-sync-in") == ProjectRef(id=SYNC, name="sync-in", matched="list-scan")
    assert queries(httpx_mock) == [
        {"name": "ar-sync-in"},
        {"search": "ar-sync-in"},
        {"label": "com.docker.compose.project=ar-sync-in"},
        {},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("ref", "expected"), [("Radarr", RADARR), ("SYNC-IN", SYNC), ("SONARR", OTHER)])
async def test_name_differing_in_case_resolves_when_search_is_case_sensitive(httpx_mock: Any, ref: str, expected: str) -> None:
    """PostgreSQL-backed Arcane: ``LIKE`` is case-sensitive, so ``?search=Radarr`` does not return ``radarr``."""
    httpx_mock.add_callback(arcane(PROJECTS, case_sensitive_search=True), is_reusable=True)
    resolved = await resolve_project(ref)
    assert (resolved.id, resolved.matched) == (expected, "list-scan")


@pytest.mark.asyncio
async def test_list_scan_ambiguity_is_an_error(httpx_mock: Any) -> None:
    rows = [{"id": RADARR, "name": "a", "composeName": "stack"}, {"id": OTHER, "name": "b", "composeName": "STACK"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("stack")
    assert parts(caught.value)["error"].startswith("2 projects match 'stack'")
    assert [c["id"] for c in parts(caught.value)["candidates"]] == [RADARR, OTHER]


def many_projects(count: int) -> list[dict[str, Any]]:
    """``count`` projects that all match ``search=app`` through their directory name."""
    return [{"id": f"00000000-0000-4000-8000-{i:012d}", "name": f"svc-{i}", "dirName": f"app-{i}"} for i in range(count)]


@pytest.mark.asyncio
async def test_ambiguity_beyond_the_first_page_is_still_found(httpx_mock: Any) -> None:
    """122 search hits: ``App`` is in the first 100 rows, ``APP`` after them.  Both pages are read: an error, not a guess."""
    rows = many_projects(122)
    rows[3]["name"], rows[110]["name"] = "App", "APP"
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("app")
    assert parts(caught.value)["error"].startswith("2 projects match 'app'")
    assert [c["name"] for c in parts(caught.value)["candidates"]] == ["App", "APP"]
    assert [q.get("search") for q in queries(httpx_mock)] == [None, "app", "app"]
    assert [r.url.params["start"] for r in httpx_mock.get_requests()] == ["0", "0", "100"]


@pytest.mark.asyncio
async def test_single_match_is_not_trusted_when_the_lookup_could_not_be_read_completely(
    httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More matching rows than the lookup reads: a second project with the name may be among the unread ones."""
    monkeypatch.setattr(resolve, "_MAX_PAGES", 1)
    rows = many_projects(122)
    rows[3]["name"], rows[110]["name"] = "App", "APP"
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("app")
    result = parts(caught.value)
    assert result["error"].startswith("Too many projects match the lookup for 'app'")
    assert [c["name"] for c in result["candidates"]] == ["App"]
    assert "id" in result["hint"]
    with pytest.raises(ProjectResolutionError):  # and the refusal is not cached
        await resolve_project("app")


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
    result = parts(caught.value)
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
    result = parts(caught.value)
    assert result["error"].startswith("No project matches 'ar-sync-in'")
    assert result["candidates"] == [{"id": SYNC, "name": "sync-in"}]
    assert "ar-sync-in" in result["hint"] and "compose project or network name" in result["hint"]
    assert "no name prefix rule" in result["hint"]
    assert "find_project" in result["hint"] and "shorter search term" in result["hint"]
    # name, search, label, then the scan of the project list (which also feeds the suggestions)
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
    result = parts(caught.value)
    assert result["candidates"] == []
    assert "find_project" in result["hint"] and "list_projects" in result["hint"]


@pytest.mark.asyncio
async def test_failing_list_scan_is_reported_as_that_failure(httpx_mock: Any) -> None:
    """The scan is a lookup, not decoration: if it fails, "no such project" would be a guess."""
    empty = {"success": True, "data": [], "pagination": {}}
    for _ in range(3):
        httpx_mock.add_response(json=empty)
    httpx_mock.add_response(status_code=500, text="boom")
    with pytest.raises(httpx.HTTPStatusError):
        await resolve_project("ghost")


@pytest.mark.asyncio
async def test_untracked_compose_projects_are_never_matches_or_candidates(httpx_mock: Any) -> None:
    """Arcane v3.1.1 lists an untracked compose project as ``id: "compose:<name>"``, ``isDiscovered: true``."""
    rows = [{"id": "compose:ghost", "name": "ghost", "isDiscovered": True}, {"id": "", "name": "ghost"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("ghost")
    assert parts(caught.value)["candidates"] == []


@pytest.mark.asyncio
async def test_compose_pseudo_id_is_refused_before_any_lookup(httpx_mock: Any) -> None:
    """``compose:legacy-stack`` must not run the fuzzy path and suggest the look-alike ``legacy-stack-v2``."""
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("compose:legacy-stack")
    result = parts(caught.value)
    assert "untracked compose project" in result["error"]
    assert result["candidates"] == []
    assert "isDiscovered" in result["hint"]
    assert httpx_mock.get_requests() == []


# ── ambiguity ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_two_projects_with_the_same_name_are_an_error_listing_both(httpx_mock: Any) -> None:
    rows = [{"id": RADARR, "name": "radarr", "dirName": "radarr"}, {"id": OTHER, "name": "radarr", "dirName": "radarr-test"}]
    httpx_mock.add_callback(arcane(rows), is_reusable=True)
    with pytest.raises(ProjectResolutionError) as caught:
        await resolve_project("radarr")
    result = parts(caught.value)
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
    assert len(parts(caught.value)["candidates"]) == 2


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
async def test_fresh_resolution_ignores_the_cache_and_sees_a_rename(httpx_mock: Any) -> None:
    """Tools that change a project pass fresh=True: the name must mean what it means *now*."""
    projects = [dict(p) for p in PROJECTS]
    httpx_mock.add_callback(arcane(projects), is_reusable=True)
    assert (await resolve_project("radarr")).id == RADARR
    projects[0]["name"], projects[2]["name"] = "radarr-old", "radarr"  # renamed in the Arcane UI
    assert (await resolve_project("radarr")).id == RADARR  # a read may still be served from the cache
    assert (await resolve_project("radarr", fresh=True)).id == OTHER
    assert (await resolve_project("radarr")).id == OTHER  # and the fresh answer replaced the cached one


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
async def test_resolution_error_becomes_an_mcp_error_with_candidates_and_hint(httpx_mock: Any) -> None:
    httpx_mock.add_callback(arcane(PROJECTS), is_reusable=True)
    calls: list[str] = []

    @handle_api_errors
    async def tool(project: str) -> Any:
        ref = await resolve_project(project)
        calls.append(ref.id)
        return {"ok": True}

    with pytest.raises(ToolFailure) as caught:
        await tool("arr")
    text = str(caught.value)
    assert text.startswith("tool failed: No project matches 'arr' in environment 0. Candidates: radarr (id " + RADARR)
    assert OTHER in text and "Hint: " in text and "find_project" in text
    assert len(text) < 1500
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
    }
    assert project_summary({}) == {}
    assert project_summary({"id": RADARR, "updateInfo": None}) == {"id": RADARR}


def test_project_summary_of_an_untracked_compose_project_has_no_id() -> None:
    """v3.1.1 ``DiscoveredUpdateRows``: ``id: "compose:<name>"``.  Shown as discoveredRef so it is not taken for a project id."""
    row = {"id": "compose:legacy-stack", "name": "legacy-stack", "status": "running", "isDiscovered": True, "serviceCount": 2}
    summary = project_summary(row)
    assert "id" not in summary
    assert summary["discoveredRef"] == "compose:legacy-stack"
    assert summary["isDiscovered"] is True
    assert "not an Arcane project" in summary["note"] and "not a project id" in summary["note"]
    # the prefix alone marks the row, should the flag be missing
    assert "id" not in project_summary({"id": "compose:x", "name": "x"})
