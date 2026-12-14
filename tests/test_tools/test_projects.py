"""Tests for Compose project tools.

Targets Arcane v3+ only: routes live under ``/api/agents/{env_id}``, project
actions travel as an ``action`` query parameter, and up/redeploy/pull share
``POST /projects/{projectId}/deploy``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from arcane_mcp.safety import get_token_store
from tests.conftest import call_tool, parse_multipart, register_operations

BASE = "http://localhost:3552/api/agents/0"
COMPOSE = "services:\n  a:\n    image: hello-world\n"


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


# ── read-only tools ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_projects(mcp: Any, httpx_mock: Any) -> None:
    """list_projects walks the paginated collection and returns the envelope."""
    httpx_mock.add_response(
        url=f"{BASE}/projects?start=0&limit=100",
        method="GET",
        json={"data": [{"id": "p1", "name": "myapp"}], "pagination": {"hasNextPage": False}},
    )
    result = await call_tool(mcp, "list_projects")
    assert result["data"] == [{"id": "p1", "name": "myapp"}]

    request = httpx_mock.get_requests()[0]
    assert request.url.params["start"] == "0"
    assert request.url.params["limit"] == "100"


@pytest.mark.asyncio
async def test_list_projects_follows_pages(mcp: Any, httpx_mock: Any) -> None:
    """list_projects does not silently stop at the first 20-item page."""
    httpx_mock.add_response(
        url=f"{BASE}/projects?start=0&limit=100",
        method="GET",
        json={
            "data": [{"id": f"p{i}"} for i in range(20)],
            "pagination": {"hasNextPage": True},
        },
    )
    httpx_mock.add_response(
        url=f"{BASE}/projects?start=20&limit=100",
        method="GET",
        json={"data": [{"id": f"p{i}"} for i in range(20, 25)], "pagination": {"hasNextPage": False}},
    )
    result = await call_tool(mcp, "list_projects")
    assert len(result["data"]) == 25
    assert result["pagination"]["totalItems"] == 25

    requests = httpx_mock.get_requests()
    assert len(requests) == 2
    assert requests[0].url.params["start"] == "0"
    assert requests[1].url.params["start"] == "20"


@pytest.mark.asyncio
async def test_get_project(mcp: Any, httpx_mock: Any) -> None:
    """get_project returns project details."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1",
        method="GET",
        json={"id": "p1", "name": "myapp"},
    )
    result = await call_tool(mcp, "get_project", project_id="p1")
    assert result["id"] == "p1"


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
    """get_project_compose returns the compose payload under a sensitivity warning."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1/compose",
        method="GET",
        json={"composeContent": COMPOSE},
    )
    result = await call_tool(mcp, "get_project_compose", project_id="p1")
    assert result["data"] == {"composeContent": COMPOSE}
    assert "warning" in result


@pytest.mark.asyncio
async def test_get_project_file_uses_workspace_route(mcp: Any, httpx_mock: Any) -> None:
    """get_project_file reads /workspace/file (v3 moved it off /file)."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1/workspace/file",
        method="GET",
        json={"relativePath": "docker-compose.yml", "content": COMPOSE},
    )
    result = await call_tool(mcp, "get_project_file", project_id="p1")
    assert result["data"]["content"] == COMPOSE
    assert httpx_mock.get_requests()[0].url.path == "/api/agents/0/projects/p1/workspace/file"


@pytest.mark.asyncio
async def test_get_project_runtime(mcp: Any, httpx_mock: Any) -> None:
    """get_project_runtime is unchanged on v3."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1/runtime",
        method="GET",
        json={"status": "running"},
    )
    assert await call_tool(mcp, "get_project_runtime", project_id="p1") == {"status": "running"}


# ── deploy / redeploy / pull ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_deploy_project_proposes(mcp: Any, httpx_mock: Any) -> None:
    """deploy_project returns a proposal with a token and makes no HTTP call."""
    result = await call_tool(mcp, "deploy_project", compose_content=COMPOSE, project_name="myapp")
    assert result["action"] == "deploy_project"
    assert result["target"] == "myapp"
    assert result["confirmation_token"]
    assert result["operation_hash"]
    assert "plan" in result
    assert httpx_mock.get_requests() == []

    entry = get_token_store().peek(result["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/0/projects"
    assert entry["method"] == "POST"
    assert entry["encoding"] == "multipart"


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
        operation_hash=proposal["operation_hash"],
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
async def test_redeploy_project(mcp: Any, httpx_mock: Any) -> None:
    """redeploy posts to /deploy?action=redeploy with build enabled and parses the stream."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1/deploy?action=redeploy",
        method="POST",
        content=b'{"activityId":"a1","type":"activity"}\n{"log":"recreated"}\n{"done":true}\n',
        headers={"content-type": "application/x-json-stream"},
    )
    result = await call_tool(mcp, "redeploy_project", project_id="p1")
    assert result["success"] is True
    assert result["activityId"] == "a1"
    assert result["logs"] == ["recreated"]
    assert result["done"] is True

    request = httpx_mock.get_requests()[0]
    assert request.url.params["action"] == "redeploy"
    assert json.loads(request.content) == {"build": True}


@pytest.mark.asyncio
async def test_pull_project_images(mcp: Any, httpx_mock: Any) -> None:
    """pull posts to /deploy?action=pull with an empty options body."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1/deploy?action=pull",
        method="POST",
        content=b'{"log":"pulled"}\n{"done":true}\n',
        headers={"content-type": "application/x-json-stream"},
    )
    result = await call_tool(mcp, "pull_project_images", project_id="p1")
    assert result["logs"] == ["pulled"]
    assert result["done"] is True

    request = httpx_mock.get_requests()[0]
    assert request.url.params["action"] == "pull"
    assert json.loads(request.content) == {}


@pytest.mark.asyncio
async def test_build_project(mcp: Any, httpx_mock: Any) -> None:
    """build keeps its own route and stream parsing."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1/build",
        method="POST",
        content=b'{"log":"built"}\n{"done":true}\n',
        headers={"content-type": "application/x-json-stream"},
    )
    result = await call_tool(mcp, "build_project", project_id="p1")
    assert result["logs"] == ["built"]
    assert httpx_mock.get_requests()[0].url.path == "/api/agents/0/projects/p1/build"


# ── project actions as query params ───────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["project_down", "restart_project"])
async def test_action_tools_propose_with_token(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    """Token-gated actions propose the v3 path plus their action param, no HTTP call."""
    expected_action = {"project_down": "down", "restart_project": "restart"}[tool_name]
    result = await call_tool(mcp, tool_name, project_id="p1")
    assert result["action"] == tool_name
    assert result["target"] == "p1"
    assert result["confirmation_token"]
    assert httpx_mock.get_requests() == []

    entry = get_token_store().peek(result["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/0/projects/p1"
    assert entry["method"] == "POST"
    assert entry["params"] == {"action": expected_action}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["project_down", "restart_project"])
async def test_action_tools_confirmed(ops_mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    """Confirmed actions replay the action query parameter."""
    expected_action = {"project_down": "down", "restart_project": "restart"}[tool_name]
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1?action={expected_action}",
        method="POST",
        json={"success": True},
    )
    proposal = await call_tool(ops_mcp, tool_name, project_id="p1")
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result == {"success": True}

    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/projects/p1"
    assert request.url.params["action"] == expected_action


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "action"),
    [("archive_project", "archive"), ("unarchive_project", "unarchive")],
)
async def test_archive_tools_use_action_param(mcp: Any, httpx_mock: Any, tool_name: str, action: str) -> None:
    """archive/unarchive moved from sub-paths to ?action=..."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1?action={action}",
        method="POST",
        json={"archived": action == "archive"},
    )
    result = await call_tool(mcp, tool_name, project_id="p1")
    assert "archived" in result

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/projects/p1"
    assert request.url.params["action"] == action


@pytest.mark.asyncio
async def test_update_project_services_uses_action_param(mcp: Any, httpx_mock: Any) -> None:
    """update_project_services is ?action=updateservices with no services filter."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1?action=updateservices",
        method="POST",
        json={"success": True},
    )
    result = await call_tool(mcp, "update_project_services", project_id="p1")
    assert result == {"success": True}

    request = httpx_mock.get_requests()[0]
    assert request.url.params["action"] == "updateservices"
    assert "services" not in request.url.params


# ── remove_project ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_remove_project_needs_confirm(mcp: Any, httpx_mock: Any) -> None:
    """remove_project returns a proposal token without touching the API."""
    result = await call_tool(mcp, "remove_project", project_id="p1")
    assert "warning" in result
    assert result["confirmation_token"]
    assert result["operation_hash"]
    assert httpx_mock.get_requests() == []

    entry = get_token_store().peek(result["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/0/projects/p1"
    assert entry["method"] == "DELETE"
    assert entry["params"] is None


@pytest.mark.asyncio
async def test_remove_project_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """remove_project destroys the resource with a plain DELETE /projects/{id}."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1",
        method="DELETE",
        json={"message": "removed"},
    )
    proposal = await call_tool(ops_mcp, "remove_project", project_id="p1")
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result == {"message": "removed"}

    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.path == "/api/agents/0/projects/p1"
    assert "destroy" not in request.url.path


# ── update_project ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_project_sends_compose_content_key(ops_mcp: Any, httpx_mock: Any) -> None:
    """update_project PATCHes composeContent (never compose) as JSON."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1",
        method="PATCH",
        json={"success": True, "data": {"id": "p1"}},
    )
    proposal = await call_tool(ops_mcp, "update_project", project_id="p1", compose_content=COMPOSE)
    assert "confirmation_token" in proposal

    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/0/projects/p1"
    assert entry["method"] == "PATCH"

    await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )

    request = httpx_mock.get_requests()[0]
    assert request.method == "PATCH"
    assert request.headers["content-type"].startswith("application/json")
    body = json.loads(request.content)
    assert body == {"composeContent": COMPOSE}
    assert "compose" not in body


@pytest.mark.asyncio
async def test_update_project_name_only(ops_mcp: Any, httpx_mock: Any) -> None:
    """A name-only update sends only the name key."""
    httpx_mock.add_response(
        url=f"{BASE}/projects/p1",
        method="PATCH",
        json={"success": True, "data": {"id": "p1", "name": "renamed"}},
    )
    proposal = await call_tool(ops_mcp, "update_project", project_id="p1", project_name="renamed")
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result["data"]["name"] == "renamed"

    body = json.loads(httpx_mock.get_requests()[0].content)
    assert body == {"name": "renamed"}


@pytest.mark.asyncio
async def test_update_project_empty_payload(mcp: Any, httpx_mock: Any) -> None:
    """update_project returns warning with no update fields."""
    result = await call_tool(mcp, "update_project", project_id="p1")
    assert "warning" in result
    assert httpx_mock.get_requests() == []


# ── path safety (review finding 4) ────────────────────────────────────

ALL_ID_TOOLS = [
    "get_project",
    "redeploy_project",
    "remove_project",
    "project_down",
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
    result = await call_tool(mcp, tool_name, project_id=project_id)
    assert set(result) == {"error"}
    assert "Invalid path segment" in result["error"]
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
async def test_update_project_rejects_dot_id_before_issuing_token(mcp: Any, httpx_mock: Any) -> None:
    tokens_before = len(get_token_store())
    result = await call_tool(mcp, "update_project", project_id="..", project_name="x")
    assert set(result) == {"error"}
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize("env_id", ["..", "", "%2e%2e"])
async def test_project_tools_reject_dot_env_id(mcp: Any, httpx_mock: Any, env_id: str) -> None:
    """``env_id`` is a path segment too."""
    for tool_name in ("list_projects", "get_project_counts"):
        result = await call_tool(mcp, tool_name, env_id=env_id)
        assert set(result) == {"error"}, tool_name
    result = await call_tool(mcp, "deploy_project", compose_content=COMPOSE, project_name="x", env_id=env_id)
    assert set(result) == {"error"}
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_id", "raw_path"),
    [
        ("up/containers/abc", b"/api/agents/0/projects/up%2Fcontainers%2Fabc"),
        ("p1/up/up/volumes/v", b"/api/agents/0/projects/p1%2Fup%2Fup%2Fvolumes%2Fv"),
        ("p1?action=down", b"/api/agents/0/projects/p1%3Faction%3Ddown"),
        ("a/b", b"/api/agents/0/projects/a%2Fb"),
        ("données", b"/api/agents/0/projects/donn%C3%A9es"),
    ],
)
async def test_get_project_cannot_leave_the_projects_route(mcp: Any, httpx_mock: Any, project_id: str, raw_path: bytes) -> None:
    """Before the fix: ``get_project("../containers/abc")`` used to send ``GET /api/agents/0/containers/abc``."""
    httpx_mock.add_response(status_code=404, json={"detail": "project not found"})
    result = await call_tool(mcp, "get_project", project_id=project_id)
    assert result["status_code"] == 404
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path
    assert request.url.query == b""


@pytest.mark.asyncio
async def test_gated_tool_replays_the_encoded_path(ops_mcp: Any, httpx_mock: Any) -> None:
    """The confirmed request goes to the path the token describes — what was proposed is what runs.

    Before the fix: ``remove_project("../containers/abc")`` issued a token for
    target ``../containers/abc`` and then sent ``DELETE /api/agents/0/containers/abc``.
    """
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "project not found"})
    proposal = await call_tool(ops_mcp, "remove_project", project_id="up/containers/abc")
    assert proposal["target"] == "up/containers/abc"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/0/projects/up%2Fcontainers%2Fabc"

    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result["status_code"] == 404
    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/api/agents/0/projects/up%2Fcontainers%2Fabc"


@pytest.mark.asyncio
async def test_gated_tool_keeps_action_param_separate_from_hostile_id(ops_mcp: Any, httpx_mock: Any) -> None:
    """A ``?`` in the ID cannot smuggle a different ``action`` into the replayed request."""
    httpx_mock.add_response(method="POST", json={"success": True})
    proposal = await call_tool(ops_mcp, "restart_project", project_id="p1?action=down&x=")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == b"/api/agents/0/projects/p1%3Faction%3Ddown%26x%3D?action=restart"
    assert dict(request.url.params) == {"action": "restart"}


# ── agent_token plumbing ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name",
    ["list_projects", "get_project_counts", "get_project", "redeploy_project", "archive_project", "get_project_compose"],
)
async def test_agent_token_is_forwarded(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    httpx_mock.add_response(json={"success": True, "data": []})
    kwargs: dict[str, Any] = {} if tool_name in ("list_projects", "get_project_counts") else {"project_id": "p1"}
    await call_tool(mcp, tool_name, agent_token="tok_abc", **kwargs)
    assert httpx_mock.get_requests()[0].headers["X-Arcane-Agent-Token"] == "tok_abc"


@pytest.mark.asyncio
async def test_agent_token_is_replayed_on_confirm(ops_mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True})
    proposal = await call_tool(ops_mcp, "project_down", project_id="p1", agent_token="tok_abc")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert httpx_mock.get_requests()[0].headers["X-Arcane-Agent-Token"] == "tok_abc"


# ── error shape ───────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["get_project", "redeploy_project", "get_project_compose", "archive_project"])
async def test_http_error_shape_is_unchanged(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    httpx_mock.add_response(status_code=500, text="boom")
    result = await call_tool(mcp, tool_name, project_id="p1")
    assert set(result) == {"error", "status_code", "detail"}
    assert result["status_code"] == 500
    assert result["detail"] == "boom"


@pytest.mark.asyncio
async def test_list_projects_http_error_shape(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=401, text="unauthorized")
    result = await call_tool(mcp, "list_projects")
    assert set(result) == {"error", "status_code", "detail"}
    assert result["status_code"] == 401


@pytest.mark.asyncio
async def test_proposal_shapes_are_unchanged(mcp: Any) -> None:
    """The shared propose_operation() keeps each tool's response keys."""
    plain = await call_tool(mcp, "project_down", project_id="p1")
    assert set(plain) == {"warning", "confirmation_token", "classification", "operation_hash", "target", "action"}
    assert plain["warning"] == "Destructive operation. Call confirm_operation(token=...) to proceed."
    assert plain["classification"] == "destructive_write"

    for result in (
        await call_tool(mcp, "deploy_project", compose_content=COMPOSE, project_name="demo"),
        await call_tool(mcp, "update_project", project_id="p1", compose_content=COMPOSE),
    ):
        assert set(result) == set(plain) | {"risk_level", "plan"}
        assert result["risk_level"] == "high"
        assert "high-risk operation" in result["warning"]
