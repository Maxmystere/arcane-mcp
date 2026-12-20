"""Tests for Compose project tools.

Targets Arcane v3+ only: routes live under ``/api/agents/{env_id}``, project
actions travel as an ``action`` query parameter, and up/redeploy/pull share
``POST /projects/{projectId}/deploy``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from arcane_mcp.safety import get_token_store
from tests.conftest import PROJECT_ID as P1
from tests.conftest import PROPOSAL_KEYS, call_tool, call_tool_error, parse_multipart, project_listed, project_lookup, register_operations
from tests.spec_utils import load_spec

BASE = "http://localhost:3552/api/agents/0"
COMPOSE = "services:\n  a:\n    image: hello-world\n"
#: ``GET .../updates`` of a project whose service ``app`` has a newer tag.
UPDATES = {
    "success": True,
    "data": {
        "id": P1,
        "name": "myapp",
        "status": "running",
        "updateInfo": {
            "hasUpdate": True,
            "serviceUpdates": {
                "app": {
                    "imageRef": "ghcr.io/x/app:1.0",
                    "updateInfo": {"hasUpdate": True, "updateType": "tag", "currentVersion": "1.0", "latestVersion": "1.1"},
                },
                "db": {"imageRef": "postgres:16", "updateInfo": {"hasUpdate": False}},
            },
        },
    },
}


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


def exists(httpx_mock: Any, name: str = "myapp") -> None:
    """Answer the project-list lookup with which a gated tool verifies a UUID before it hands out a token."""
    project_listed(httpx_mock, P1, name)


def sent(httpx_mock: Any) -> list[Any]:
    """The requests that changed something (everything but the lookups)."""
    return [request for request in httpx_mock.get_requests() if request.method != "GET"]


# ── read-only tools ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_projects(mcp: Any, httpx_mock: Any) -> None:
    """list_projects asks for one bounded page and returns the list shape with compact items."""
    httpx_mock.add_response(
        url=f"{BASE}/projects?start=0&limit=50",
        method="GET",
        json={"data": [{"id": P1, "name": "myapp", "composeContent": "x" * 500}], "pagination": {"hasNextPage": False, "totalItems": 1}},
    )
    result = await call_tool(mcp, "list_projects")
    assert result == {"total": 1, "returned": 1, "start": 0, "limit": 50, "has_more": False, "items": [{"id": P1, "name": "myapp"}]}


@pytest.mark.asyncio
async def test_list_projects_follows_pages_up_to_limit(mcp: Any, httpx_mock: Any) -> None:
    """A limit above one page is collected over several requests — and no further."""
    httpx_mock.add_response(
        url=f"{BASE}/projects?start=0&limit=100",
        method="GET",
        json={"data": [{"id": f"p{i}"} for i in range(100)], "pagination": {"hasNextPage": True, "totalItems": 300}},
    )
    httpx_mock.add_response(
        url=f"{BASE}/projects?start=100&limit=20",
        method="GET",
        json={"data": [{"id": f"p{i}"} for i in range(100, 120)], "pagination": {"hasNextPage": True, "totalItems": 300}},
    )
    result = await call_tool(mcp, "list_projects", limit=120)
    assert result["returned"] == 120
    assert result["total"] == 300
    assert result["has_more"] is True
    assert result["next_start"] == 120
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_get_project(mcp: Any, httpx_mock: Any) -> None:
    """get_project returns project details."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}",
        method="GET",
        json={"id": "p1", "name": "myapp"},
    )
    result = await call_tool(mcp, "get_project", project=P1)
    assert result == {"secrets_redacted": 0, "data": {"id": "p1", "name": "myapp"}}


@pytest.mark.asyncio
async def test_get_project_counts(mcp: Any, httpx_mock: Any) -> None:
    """get_project_counts hits the v3 counts route."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/counts",
        method="GET",
        json={"running": 1, "stopped": 2},
    )
    result = await call_tool(mcp, "get_project_counts")
    assert result == {"running": 1, "stopped": 2}


@pytest.mark.asyncio
async def test_get_project_compose(mcp: Any, httpx_mock: Any) -> None:
    """get_project_compose returns the compose payload, masked by default (nothing to mask in this file)."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}/compose",
        method="GET",
        json={"composeContent": COMPOSE},
    )
    result = await call_tool(mcp, "get_project_compose", project=P1)
    assert result == {"secrets_redacted": 0, "data": {"composeContent": COMPOSE}}


@pytest.mark.asyncio
async def test_get_project_file_names_the_file(mcp: Any, httpx_mock: Any) -> None:
    """``relativePath`` says which file: 1.x sent none, i.e. asked for the project directory (400 "workspace path is a directory")."""
    record = {"relativePath": "config/app.yml", "name": "app.yml", "content": "debug: false\n", "size": 13, "editable": True}
    httpx_mock.add_response(method="GET", json={"success": True, "data": record})
    result = await call_tool(mcp, "get_project_file", project=P1, path="config/app.yml")
    assert result["data"]["content"] == "debug: false\n"
    (request,) = httpx_mock.get_requests()
    assert request.url.path == f"/api/agents/0/projects/{P1}/workspace/file"
    assert dict(request.url.params) == {"relativePath": "config/app.yml"}
    assert load_spec().accepts_query_param("GET", "/agents/{id}/projects/{projectId}/workspace/file", "relativePath")
    assert "path" in (await mcp.get_tool("get_project_file")).parameters["required"]


@pytest.mark.asyncio
async def test_get_project_runtime(mcp: Any, httpx_mock: Any) -> None:
    """get_project_runtime is unchanged on v3."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}/runtime",
        method="GET",
        json={"status": "running"},
    )
    assert await call_tool(mcp, "get_project_runtime", project=P1) == {"secrets_redacted": 0, "data": {"status": "running"}}


# ── deploy / redeploy / pull ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_deploy_project_proposes(mcp: Any, httpx_mock: Any) -> None:
    """deploy_project returns a proposal with a token and makes no HTTP call."""
    result = await call_tool(mcp, "deploy_project", compose_content=COMPOSE, project_name="myapp")
    assert result["action"] == "deploy_project"
    assert result["target"] == "myapp"
    assert result["confirmation_token"]
    assert "plan" in result
    assert httpx_mock.get_requests() == []

    entry = get_token_store().peek(result["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == "/api/agents/0/projects"
    assert entry.method == "POST"
    assert entry.encoding == "multipart"


@pytest.mark.asyncio
async def test_deploy_project_sends_multipart(ops_mcp: Any, httpx_mock: Any) -> None:
    """Confirmed deploy posts multipart with project/manifest parts."""
    httpx_mock.add_response(
        url=f"{BASE}/projects",
        method="POST",
        json={"success": True, "data": {"id": "p1", "name": "myapp"}},
    )

    proposal = await call_tool(ops_mcp, "deploy_project", compose_content=COMPOSE, project_name="myapp")
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result["data"]["id"] == "p1"

    request = httpx_mock.get_requests()[0]
    assert request.headers["content-type"].startswith("multipart/form-data")

    parts = parse_multipart(request)
    assert set(parts) == {"project", "manifest"}

    project = json.loads(parts["project"])
    assert "compose" not in project
    assert project["name"] == "myapp"
    assert project["composeContent"] == COMPOSE

    assert json.loads(parts["manifest"]) == {"fileChanges": []}


@pytest.mark.asyncio
async def test_redeploy_project(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """redeploy posts to /deploy?action=redeploy with build enabled and returns a short summary of the stream."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    exists(httpx_mock)
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}/deploy?action=redeploy",
        method="POST",
        content=b'{"activityId":"a1","type":"activity"}\n{"log":"recreated"}\n{"done":true}\n',
        headers={"content-type": "application/x-json-stream"},
    )
    result = await call_tool(mcp, "redeploy_project", project=P1)
    assert result == {
        "success": True,
        "action": "redeploy_project",
        "project": {"id": P1, "name": "myapp"},
        "activityId": "a1",
        "log_lines": 1,
        "log_tail": ["recreated"],
    }

    request = sent(httpx_mock)[0]
    assert request.url.params["action"] == "redeploy"
    assert json.loads(request.content) == {"build": True}


@pytest.mark.asyncio
async def test_pull_project_images(mcp: Any, httpx_mock: Any) -> None:
    """pull posts to /deploy?action=pull with an empty options body."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}/deploy?action=pull",
        method="POST",
        content=b'{"log":"pulled"}\n{"done":true}\n',
        headers={"content-type": "application/x-json-stream"},
    )
    result = await call_tool(mcp, "pull_project_images", project=P1)
    assert result == {
        "success": True,
        "action": "pull_project_images",
        "project": {"id": P1, "name": None},
        "log_lines": 1,
        "log_tail": ["pulled"],
    }

    request = httpx_mock.get_requests()[0]
    assert request.url.params["action"] == "pull"
    assert json.loads(request.content) == {}


@pytest.mark.asyncio
async def test_build_project(mcp: Any, httpx_mock: Any) -> None:
    """build keeps its own route and stream parsing."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}/build",
        method="POST",
        content=b'{"log":"built"}\n{"done":true}\n',
        headers={"content-type": "application/x-json-stream"},
    )
    result = await call_tool(mcp, "build_project", project=P1)
    assert result["success"] is True and result["action"] == "build_project" and result["log_tail"] == ["built"]
    assert httpx_mock.get_requests()[0].url.path == f"/api/agents/0/projects/{P1}/build"


# ── project actions as query params ───────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["project_down", "restart_project"])
async def test_action_tools_propose_with_token(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    """Token-gated actions propose the v3 path plus their action param; the only request verifies the project."""
    expected_action = {"project_down": "down", "restart_project": "restart"}[tool_name]
    exists(httpx_mock)
    result = await call_tool(mcp, tool_name, project=P1)
    assert result["action"] == tool_name
    assert result["target"] == P1
    assert result["project_name"] == "myapp"  # a UUID is verified, so the proposal can name the project
    assert result["confirmation_token"]
    assert sent(httpx_mock) == []

    entry = get_token_store().peek(result["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == f"/api/agents/0/projects/{P1}"
    assert entry.method == "POST"
    assert entry.params == {"action": expected_action}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["project_down", "restart_project"])
async def test_action_tools_confirmed(ops_mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    """Confirmed actions replay the action query parameter."""
    expected_action = {"project_down": "down", "restart_project": "restart"}[tool_name]
    exists(httpx_mock)
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}?action={expected_action}",
        method="POST",
        json={"success": True},
    )
    proposal = await call_tool(ops_mcp, tool_name, project=P1)
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result == {"success": True}

    request = sent(httpx_mock)[0]
    assert request.method == "POST"
    assert request.url.path == f"/api/agents/0/projects/{P1}"
    assert request.url.params["action"] == expected_action


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "action"),
    [("archive_project", "archive"), ("unarchive_project", "unarchive")],
)
async def test_archive_tools_use_action_param(mcp: Any, httpx_mock: Any, tool_name: str, action: str) -> None:
    """archive/unarchive moved from sub-paths to ?action=..."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}?action={action}",
        method="POST",
        json={"archived": action == "archive"},
    )
    result = await call_tool(mcp, tool_name, project=P1)
    assert "archived" in result

    request = httpx_mock.get_requests()[0]
    assert request.url.path == f"/api/agents/0/projects/{P1}"
    assert request.url.params["action"] == action


@pytest.mark.asyncio
async def test_update_project_services_uses_action_param(ops_mcp: Any, httpx_mock: Any) -> None:
    """update_project_services is ?action=updateservices with no services filter, sent once confirmed."""
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/updates", method="GET", json=UPDATES)
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}?action=updateservices",
        method="POST",
        json={"success": True},
    )
    proposal = await call_tool(ops_mcp, "update_project_services", project=P1)
    assert proposal["status"] == "confirmation_required" and sent(httpx_mock) == []
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {"success": True}

    request = sent(httpx_mock)[0]
    assert request.url.params["action"] == "updateservices"
    assert "services" not in request.url.params


@pytest.mark.asyncio
async def test_update_project_services_can_target_services(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.spec_utils import load_spec

    assert load_spec().accepts_query_param("POST", "/agents/{id}/projects/{projectId}", "services")
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/updates", method="GET", json=UPDATES)
    httpx_mock.add_response(method="POST", json={"success": True})
    await call_tool(mcp, "update_project_services", project=P1, services=["app", "db"])
    request = sent(httpx_mock)[0]
    # Huma `query:"services,explode"`: one parameter per service
    assert request.url.params.get_list("services") == ["app", "db"]
    assert request.url.params["action"] == "updateservices"


@pytest.mark.asyncio
async def test_update_project_services_says_what_the_endpoint_does(mcp: Any) -> None:
    """Regression: it was described as "from the current compose config".

    Arcane v3.1.1 ``handler.go`` "updateservices" runs UpdateProjectServices with
    DiscoverTags: it looks up newer tags, writes them into the compose file,
    pulls and recreates.
    """
    description = (await mcp.get_tool("update_project_services")).description
    assert "REWRITE image tags in the compose file" in description
    assert "pulls and recreates" in description
    assert "current compose config" not in description


# ── remove_project ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_remove_project_needs_confirm(mcp: Any, httpx_mock: Any) -> None:
    """remove_project returns a proposal token without changing anything; by default files and volumes are kept."""
    exists(httpx_mock)
    result = await call_tool(mcp, "remove_project", project=P1)
    assert result["confirmation_token"]
    assert sent(httpx_mock) == []
    assert "'myapp'" in result["warning"] and P1 in result["warning"]
    assert "its files on disk and its volumes are kept" in result["warning"]
    assert result["remove_files"] is False and result["remove_volumes"] is False

    entry = get_token_store().peek(result["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == f"/api/agents/0/projects/{P1}"
    assert entry.method == "DELETE"
    assert entry.params is None
    assert entry.body == {"removeFiles": False, "removeVolumes": False}


def test_remove_project_body_fields_are_in_the_spec() -> None:
    from tests.spec_utils import load_spec

    schema = load_spec().request_body_schema("DELETE", "/agents/{id}/projects/{projectId}")
    assert schema is not None and set(schema["properties"]) >= {"removeFiles", "removeVolumes"}


@pytest.mark.asyncio
async def test_remove_project_always_sends_remove_files_false_by_default(ops_mcp: Any, httpx_mock: Any) -> None:
    """Regression: with no body Arcane v3.1.1 defaults removeFiles to TRUE and deletes the project directory.

    ``project/handler.go`` DestroyProject: ``mo.PointerToOption(...RemoveFiles).OrElse(true)``.
    """
    exists(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}", method="DELETE", json={"success": True})
    proposal = await call_tool(ops_mcp, "remove_project", project=P1)
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    request = sent(httpx_mock)[0]
    assert request.method == "DELETE"
    assert request.headers["content-type"].startswith("application/json")
    assert json.loads(request.content) == {"removeFiles": False, "removeVolumes": False}


@pytest.mark.asyncio
async def test_remove_project_deleting_files_and_volumes_is_explicit_and_spelled_out(ops_mcp: Any, httpx_mock: Any) -> None:
    exists(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}", method="DELETE", json={"success": True})
    proposal = await call_tool(ops_mcp, "remove_project", project=P1, remove_files=True, remove_volumes=True)
    assert "AND DELETES its directory on disk and its named volumes" in proposal["warning"]
    assert proposal["remove_files"] is True and proposal["remove_volumes"] is True
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert json.loads(sent(httpx_mock)[0].content) == {"removeFiles": True, "removeVolumes": True}


@pytest.mark.asyncio
async def test_remove_project_description_states_what_is_kept(mcp: Any) -> None:
    tool = await mcp.get_tool("remove_project")
    assert "Files and volumes stay unless asked for" in tool.description
    assert "directory on disk" in tool.parameters["properties"]["remove_files"]["description"]
    assert tool.parameters["properties"]["remove_files"]["default"] is False


@pytest.mark.asyncio
async def test_remove_project_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """remove_project destroys the resource with DELETE /projects/{id}."""
    exists(httpx_mock)
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}",
        method="DELETE",
        json={"message": "removed"},
    )
    proposal = await call_tool(ops_mcp, "remove_project", project=P1)
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result == {"message": "removed"}

    request = sent(httpx_mock)[0]
    assert request.method == "DELETE"
    assert request.url.path == f"/api/agents/0/projects/{P1}"
    assert "destroy" not in request.url.path


# ── update_project ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_project_sends_compose_content_key(ops_mcp: Any, httpx_mock: Any) -> None:
    """update_project PATCHes composeContent (never compose) as JSON."""
    exists(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", method="GET", json={"success": True, "data": {"composeContent": COMPOSE}})
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}",
        method="PATCH",
        json={"success": True, "data": {"id": "p1"}},
    )
    proposal = await call_tool(ops_mcp, "update_project", project=P1, compose_content=COMPOSE)
    assert "confirmation_token" in proposal

    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == f"/api/agents/0/projects/{P1}"
    assert entry.method == "PATCH"

    await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )

    request = sent(httpx_mock)[0]
    assert request.method == "PATCH"
    assert request.headers["content-type"].startswith("application/json")
    body = json.loads(request.content)
    assert body == {"composeContent": COMPOSE}
    assert "compose" not in body


@pytest.mark.asyncio
async def test_update_project_name_only(ops_mcp: Any, httpx_mock: Any) -> None:
    """A name-only update sends only the name key."""
    exists(httpx_mock)
    httpx_mock.add_response(
        url=f"{BASE}/projects/{P1}",
        method="PATCH",
        json={"success": True, "data": {"id": "p1", "name": "renamed"}},
    )
    proposal = await call_tool(ops_mcp, "update_project", project=P1, project_name="renamed")
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result["data"]["name"] == "renamed"

    body = json.loads(sent(httpx_mock)[0].content)
    assert body == {"name": "renamed"}


@pytest.mark.asyncio
async def test_update_project_empty_payload(mcp: Any, httpx_mock: Any) -> None:
    """update_project returns warning with no update fields."""
    result = await call_tool_error(mcp, "update_project", project=P1)
    assert result == "update_project failed: Nothing to update: pass compose_content, env_content and/or project_name."
    assert httpx_mock.get_requests() == []


# ── path safety (review finding 4) ────────────────────────────────────

ALL_ID_TOOLS = [
    "get_project",
    "redeploy_project",
    "remove_project",
    "project_down",
    "project_up",
    "restart_project",
    "build_project",
    "archive_project",
    "unarchive_project",
    "pull_project_images",
    "get_project_compose",
    "get_project_file",
    "update_project_services",
    "get_project_runtime",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ALL_ID_TOOLS)
@pytest.mark.parametrize("project_id", ["..", ".", "", "%2e%2e", "%252E%252E"])
async def test_project_tools_reject_dot_and_empty_ids(mcp: Any, httpx_mock: Any, tool_name: str, project_id: str) -> None:
    """A dot/empty ID is refused with an error result: no request, no confirmation token."""
    tokens_before = len(get_token_store())
    extra = {"path": "config/app.yml"} if tool_name == "get_project_file" else {}
    result = await call_tool_error(mcp, tool_name, project=project_id, **extra)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
async def test_update_project_rejects_dot_id_before_issuing_token(mcp: Any, httpx_mock: Any) -> None:
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, "update_project", project="..", project_name="x")
    assert "failed: " in result
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize("env_id", ["..", "", "%2e%2e"])
async def test_project_tools_reject_dot_env_id(mcp: Any, httpx_mock: Any, env_id: str) -> None:
    """``env_id`` is a path segment too."""
    for tool_name in ("list_projects", "get_project_counts"):
        result = await call_tool_error(mcp, tool_name, env_id=env_id)
        assert "failed: " in result, tool_name
    result = await call_tool_error(mcp, "deploy_project", compose_content=COMPOSE, project_name="x", env_id=env_id)
    assert "failed: " in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["up/containers/abc", "p1?action=down&x=", "a/b", "données", "ar-sync-in"])
async def test_a_name_is_looked_up_as_a_query_value_never_as_a_path(mcp: Any, httpx_mock: Any, name: str) -> None:
    """A project *name* never becomes a path segment: it is only sent as ``?name=`` / ``?search=`` / ``?label=``.

    Before the path fix ``get_project("../containers/abc")`` sent ``GET
    /api/agents/0/containers/abc``; with name resolution a non-UUID reference
    reaches Arcane only inside query values of ``GET /projects``.
    """
    httpx_mock.add_response(json={"success": True, "data": [], "pagination": {"hasNextPage": False}}, is_reusable=True)
    result = await call_tool_error(mcp, "get_project", project=name)
    assert "No project matches" in result
    requests = httpx_mock.get_requests()
    assert {request.url.path for request in requests} == {"/api/agents/0/projects"}
    assert {request.method for request in requests} == {"GET"}
    assert requests[0].url.params["name"] == name


@pytest.mark.asyncio
async def test_gated_tool_replays_the_resolved_id(ops_mcp: Any, httpx_mock: Any) -> None:
    """What was proposed is what runs: the token stores the path of the resolved UUID."""
    httpx_mock.add_response(url=f"{BASE}/projects?name=radarr&archived=all&start=0&limit=100", json=project_lookup("radarr"))
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}", method="DELETE", json={"message": "removed"})
    proposal = await call_tool(ops_mcp, "remove_project", project="radarr")
    assert proposal["target"] == P1
    assert proposal["project_name"] == "radarr"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == f"/api/agents/0/projects/{P1}"

    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {"message": "removed"}
    assert [(r.method, r.url.path) for r in httpx_mock.get_requests()] == [
        ("GET", "/api/agents/0/projects"),
        ("DELETE", f"/api/agents/0/projects/{P1}"),
    ]


@pytest.mark.asyncio
async def test_gated_tool_keeps_action_param_separate(ops_mcp: Any, httpx_mock: Any) -> None:
    """The replayed request carries exactly the tool's own ``action``."""
    exists(httpx_mock)
    httpx_mock.add_response(method="POST", json={"success": True})
    proposal = await call_tool(ops_mcp, "restart_project", project=P1)
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    request = sent(httpx_mock)[0]
    assert request.url.raw_path == f"/api/agents/0/projects/{P1}?action=restart".encode()
    assert dict(request.url.params) == {"action": "restart"}


# ── no agent token (Phase 5) ──────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name",
    ["list_projects", "get_project_counts", "get_project", "redeploy_project", "archive_project", "get_project_compose"],
)
async def test_agent_token_is_not_an_argument(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    kwargs: dict[str, Any] = {} if tool_name in ("list_projects", "get_project_counts") else {"project": P1}
    with pytest.raises(ValidationError, match="agent_token"):  # refused by the schema, before the tool runs
        await call_tool(mcp, tool_name, agent_token="tok_abc", **kwargs)
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_a_remote_environment_is_reached_with_the_api_key_alone(ops_mcp: Any, httpx_mock: Any) -> None:
    """Arcane attaches the agent's own token when it proxies (docs/api-notes.md §1.6); the replay sends none either."""
    project_listed(httpx_mock, P1, env_id="env-remote")
    httpx_mock.add_response(method="POST", json={"success": True, "data": {"id": P1, "name": "myapp"}})
    proposal = await call_tool(ops_mcp, "project_down", project=P1, env_id="env-remote")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    requests = httpx_mock.get_requests()
    assert [r.url.path for r in requests] == [
        "/api/agents/env-remote/projects",
        f"/api/agents/env-remote/projects/{P1}",
    ]  # verification and replay
    assert all(r.headers["X-Api-Key"] == "test-key-abc123" and "X-Arcane-Agent-Token" not in r.headers for r in requests)


# ── error shape ───────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["get_project", "redeploy_project", "get_project_compose", "archive_project"])
async def test_http_error_is_an_mcp_error(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    httpx_mock.add_response(status_code=500, text="boom")
    result = await call_tool_error(mcp, tool_name, project=P1)
    assert result.startswith(f"{tool_name} failed: ") and "HTTP 500: boom." in result


@pytest.mark.asyncio
async def test_list_projects_http_error_shape(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=401, text="unauthorized")
    result = await call_tool_error(mcp, "list_projects")
    assert "failed: " in result and "HTTP" in result
    assert "HTTP 401" in result


@pytest.mark.asyncio
async def test_proposal_shapes(mcp: Any, httpx_mock: Any) -> None:
    """The shared propose_operation() keeps each tool's response keys."""
    project_listed(httpx_mock, P1, None, reusable=True)  # a record without a name: the proposal has no project_name
    current = COMPOSE.replace("hello-world", "busybox")
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", json={"data": {"composeContent": current}})
    plain = await call_tool(mcp, "project_down", project=P1)
    assert set(plain) == PROPOSAL_KEYS
    assert plain["warning"].startswith(f"Takes project {P1} down: its containers and networks are removed")
    assert plain["status"] == "confirmation_required"
    assert plain["classification"] == "destructive"

    created = await call_tool(mcp, "deploy_project", compose_content=COMPOSE, project_name="demo")
    assert set(created) == set(plain) | {"risk_level", "risks", "plan"}
    updated = await call_tool(mcp, "update_project", project=P1, compose_content=COMPOSE)
    assert set(updated) == set(plain) | {"risk_level", "risks", "changes", "plan", "diff"}
    for result in (created, updated):
        # hello-world with nothing published or mounted: the level comes from the file, it is no longer a constant "high".
        assert result["risk_level"] == "low" and result["risks"].startswith("none found")
        assert result["plan"]["services"] == {"a": {"image": "hello-world"}}


# ── a name must mean what it means when the operation is proposed ─────


class RenamingArcane:
    """Projects that can be renamed (PATCH) and looked up the way Arcane v3.1.1 answers."""

    def __init__(self, projects: list[dict[str, Any]]) -> None:
        from tests.test_resolve import arcane

        self.projects = projects
        self._lookups = arcane(projects)

    def __call__(self, request: Any) -> Any:
        import httpx

        if request.method == "GET":
            return self._lookups(request)
        project = next(p for p in self.projects if request.url.path.endswith(p["id"]))
        if request.method == "PATCH":
            project.update(json.loads(request.content))
        return httpx.Response(200, json={"success": True, "data": project})


@pytest.mark.asyncio
async def test_rename_confirmed_after_a_lookup_does_not_leave_the_old_name_cached(ops_mcp: Any, httpx_mock: Any) -> None:
    """Regression (review): the cache was cleared when a rename was *proposed*, not when it ran.

    A re-check between proposal and confirmation cached foo -> A again; after
    both renames ran, project_down('foo') proposed taking down A (now 'bar')
    while showing project_name 'foo'.
    """
    a, b = "00000001-0000-4000-8000-000000000000", "00000002-0000-4000-8000-000000000000"
    arcane = RenamingArcane([{"id": a, "name": "foo"}, {"id": b, "name": "baz"}])
    httpx_mock.add_callback(arcane, is_reusable=True)

    first = await call_tool(ops_mcp, "update_project", project="foo", project_name="bar")
    second = await call_tool(ops_mcp, "update_project", project="baz", project_name="foo")
    assert (await call_tool(ops_mcp, "get_project", project="foo"))["data"]["id"] == a  # the agent re-checks: caches foo -> A
    await call_tool(ops_mcp, "confirm_operation", token=first["confirmation_token"])
    await call_tool(ops_mcp, "confirm_operation", token=second["confirmation_token"])
    assert [p["name"] for p in arcane.projects] == ["bar", "foo"]

    # a read after the confirmation is not served from the stale cache either
    assert (await call_tool(ops_mcp, "get_project", project="foo"))["data"]["id"] == b
    proposal = await call_tool(ops_mcp, "project_down", project="foo")
    assert proposal["target"] == b
    assert proposal["project_name"] == "foo"


@pytest.mark.asyncio
async def test_mutating_tool_never_trusts_a_cached_name(mcp: Any, httpx_mock: Any) -> None:
    """A rename made outside this server (Arcane UI, GitOps) within the cache's 60 s must not misdirect a write."""
    a, b = "00000001-0000-4000-8000-000000000000", "00000002-0000-4000-8000-000000000000"
    arcane = RenamingArcane([{"id": a, "name": "foo"}, {"id": b, "name": "baz"}])
    httpx_mock.add_callback(arcane, is_reusable=True)
    assert (await call_tool(mcp, "get_project", project="foo"))["data"]["id"] == a
    arcane.projects[0]["name"], arcane.projects[1]["name"] = "bar", "foo"

    for tool in ("project_down", "restart_project", "remove_project"):
        assert (await call_tool(mcp, tool, project="foo"))["target"] == b, tool
    await call_tool(mcp, "archive_project", project="foo")
    assert httpx_mock.get_requests()[-1].url.path.endswith(b)


@pytest.mark.asyncio
async def test_failed_confirmed_operation_clears_the_cache_too(ops_mcp: Any, httpx_mock: Any) -> None:
    from arcane_mcp import resolve

    httpx_mock.add_response(
        url=f"{BASE}/projects?name=myapp&archived=all&start=0&limit=100", json=project_lookup("myapp"), is_reusable=True
    )
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}?action=down", method="POST", status_code=500, text="boom")
    proposal = await call_tool(ops_mcp, "project_down", project="myapp")
    await resolve.resolve_project("myapp")
    assert resolve._cache
    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 500" in result
    assert resolve._cache == {}


@pytest.mark.asyncio
async def test_gated_tool_with_an_unknown_uuid_gets_no_token(mcp: Any, httpx_mock: Any) -> None:
    """Regression: remove_project / project_down handed out a confirmation token for a mistyped UUID."""
    httpx_mock.add_callback(RenamingArcane([{"id": P1, "name": "myapp"}]), is_reusable=True)
    ghost = "99999999-9999-4999-8999-999999999999"
    tokens = len(get_token_store())
    for tool in ("remove_project", "project_down", "restart_project"):
        result = await call_tool_error(mcp, tool, project=ghost)
        assert "failed: " in result and "Hint: " in result, tool
    assert len(get_token_store()) == tokens
    assert (await call_tool(mcp, "project_down", project=P1.upper()))["target"] == P1  # upper-case input, canonical id
