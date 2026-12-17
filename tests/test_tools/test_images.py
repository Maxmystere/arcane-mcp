"""Tests for image tools."""

from __future__ import annotations

import json
from typing import Any

import pytest

from arcane_mcp.safety import get_token_store
from tests.conftest import call_tool, call_tool_error, register_operations
from tests.spec_utils import load_spec


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


def _page(data: list[dict[str, Any]], has_next: bool = False) -> dict[str, Any]:
    """Build a v3 paginated envelope."""
    return {
        "data": data,
        "pagination": {"hasNextPage": has_next, "currentPage": 1, "itemsPerPage": len(data)},
        "success": True,
    }


# ── list ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_images_follows_pages_up_to_the_limit(mcp: Any, httpx_mock: Any) -> None:
    """list_images keeps paging while hasNextPage is true (filters and compact output: test_image_lists.py)."""
    first = _page([{"id": "img1", "repoTags": ["nginx:1"]}], has_next=True)
    second = _page([{"id": "img2", "repoTags": ["redis:7"]}])

    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images",
        method="GET",
        match_params={"start": "0", "limit": "50"},
        json=first,
    )
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images",
        method="GET",
        match_params={"start": "1", "limit": "49"},
        json=second,
    )

    result = await call_tool(mcp, "list_images")

    assert [image["id"] for image in result["items"]] == ["img1", "img2"]
    assert result["returned"] == 2
    assert result["has_more"] is False
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_list_images_single_page(mcp: Any, httpx_mock: Any) -> None:
    """One request when the server reports no next page; the result uses the shared list shape."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images",
        method="GET",
        match_params={"start": "0", "limit": "50"},
        json=_page([{"id": "img1", "repoTags": ["nginx:1"], "repo": "nginx"}]),
    )
    result = await call_tool(mcp, "list_images")
    assert result["items"] == [{"id": "img1", "repoTags": ["nginx:1"]}]
    assert "data" not in result and "pagination" not in result
    assert len(httpx_mock.get_requests()) == 1


# ── pull / build stream ────────────────────────────────────────────────


STREAM = {"content-type": "application/x-json-stream"}


def _sent(httpx_mock: Any) -> Any:
    """The JSON body of the one request that was sent."""
    (request,) = httpx_mock.get_requests()
    return json.loads(request.content)


@pytest.mark.asyncio
async def test_pull_image(mcp: Any, httpx_mock: Any) -> None:
    """pull_image sends ``imageName`` (1.x sent ``repository``: 422) and returns a summary, not the pull log."""
    lines = [{"activityId": "a2", "type": "activity"}, *({"log": f"layer {n}"} for n in range(40)), {"done": True}]
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images/pull",
        method="POST",
        content="\n".join(json.dumps(line) for line in lines).encode(),
        headers=STREAM,
    )
    result = await call_tool(mcp, "pull_image", image="nginx:1.27")
    assert _sent(httpx_mock) == {"imageName": "nginx:1.27"}
    assert result == {
        "success": True,
        "action": "pull_image",
        "image": "nginx:1.27",
        "activityId": "a2",
        "log_lines": 40,
        "log_tail": [f"layer {n}" for n in range(35, 40)],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image", "body"),
    [
        ("nginx", {"imageName": "nginx", "tag": "latest"}),
        ("localhost:5000/team/app", {"imageName": "localhost:5000/team/app", "tag": "latest"}),  # the colon is a port
        ("ghcr.io/org/app:1.2", {"imageName": "ghcr.io/org/app:1.2"}),
        ("nginx@sha256:" + "a" * 64, {"imageName": "nginx@sha256:" + "a" * 64}),
        ("  redis:7  ", {"imageName": "redis:7"}),
    ],
)
async def test_pull_image_pins_latest_only_when_the_reference_has_no_tag(mcp: Any, httpx_mock: Any, image: str, body: Any) -> None:
    httpx_mock.add_response(method="POST", content=b'{"done":true}\n', headers=STREAM)
    await call_tool(mcp, "pull_image", image=image)
    assert _sent(httpx_mock) == body
    schema = load_spec().request_body_schema("POST", "/agents/{id}/images/pull")
    assert schema is not None and set(body) <= set(schema["properties"]) and schema["required"] == ["imageName"]


@pytest.mark.asyncio
@pytest.mark.parametrize("image", ["", "   ", "nginx latest", "nginx\n--privileged"])
async def test_pull_image_refuses_what_is_not_a_reference(mcp: Any, httpx_mock: Any, image: str) -> None:
    error = await call_tool_error(mcp, "pull_image", image=image)
    assert "image must be an image reference" in error and "Nothing was sent" in error
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_a_failed_pull_is_an_error_with_the_last_lines(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(
        method="POST",
        content=b'{"activityId":"a3"}\n{"log":"Pulling"}\n{"error":"manifest unknown"}\n',
        headers=STREAM,
    )
    error = await call_tool_error(mcp, "pull_image", image="nginx:nope")
    assert "pull_image failed" in error and "manifest unknown" in error and "a3" in error


@pytest.mark.asyncio
async def test_build_image(mcp: Any, httpx_mock: Any) -> None:
    """build_image sends ``contextDir``, ``tags`` (a list) and the inline Dockerfile (1.x: ``dockerfile`` + ``tag``, 422)."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images/build",
        method="POST",
        content=b'{"activityId":"b1","type":"activity"}\n{"log":"#1 FROM alpine"}\n{"log":"#2 DONE"}\n{"done":true}\n',
        headers=STREAM,
    )
    result = await call_tool(
        mcp, "build_image", context_dir="/srv/app", tags=["myapp:1.0", "myapp:latest"], dockerfile_content="FROM alpine\n"
    )
    body = _sent(httpx_mock)
    assert body == {"contextDir": "/srv/app", "tags": ["myapp:1.0", "myapp:latest"], "load": True, "dockerfileInline": "FROM alpine\n"}
    schema = load_spec().request_body_schema("POST", "/agents/{id}/images/build")
    assert schema is not None and set(body) <= set(schema["properties"]) and schema["required"] == ["contextDir"]
    assert result == {
        "success": True,
        "action": "build_image",
        "tags": ["myapp:1.0", "myapp:latest"],
        "activityId": "b1",
        "log_lines": 2,
        "log_tail": ["#1 FROM alpine", "#2 DONE"],
    }


@pytest.mark.asyncio
async def test_build_image_uses_the_dockerfile_of_the_context_by_default(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", content=b'{"done":true}\n', headers=STREAM)
    await call_tool(mcp, "build_image", context_dir="https://github.com/org/app.git", tags=["app:dev"])
    assert _sent(httpx_mock) == {"contextDir": "https://github.com/org/app.git", "tags": ["app:dev"], "load": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments", [{"context_dir": " ", "tags": ["a:1"]}, {"context_dir": "/srv", "tags": []}, {"context_dir": "/srv", "tags": ["a b"]}]
)
async def test_build_image_refuses_incomplete_arguments(mcp: Any, httpx_mock: Any, arguments: dict[str, Any]) -> None:
    error = await call_tool_error(mcp, "build_image", **arguments)
    assert "Nothing was sent" in error
    assert httpx_mock.get_requests() == []


# ── registry search ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_search_images_sends_term(mcp: Any, httpx_mock: Any) -> None:
    """The parameter is ``term`` (1.x sent ``query``: 400 "term is required"); results are compact."""
    httpx_mock.add_response(
        method="GET",
        json={
            "success": True,
            "data": [
                {
                    "name": "nginx",
                    "description": "Official build of Nginx. " + "x" * 300,
                    "starCount": 20000,
                    "official": True,
                    "automated": False,
                },
                {"name": "bitnami/nginx", "description": "", "starCount": 190, "official": False, "automated": False},
            ],
        },
    )
    result = await call_tool(mcp, "search_images", term=" nginx ")
    (request,) = httpx_mock.get_requests()
    assert request.url.path == "/api/agents/0/images/search" and dict(request.url.params) == {"term": "nginx"}
    assert load_spec().query_params("GET", "/agents/{id}/images/search") == {"term"}
    assert result["term"] == "nginx" and result["count"] == 2
    first, second = result["items"]
    assert first["name"] == "nginx" and first["official"] is True and first["starCount"] == 20000 and len(first["description"]) < 130
    assert second == {"name": "bitnami/nginx", "starCount": 190}


@pytest.mark.asyncio
async def test_search_images_refuses_an_empty_term(mcp: Any, httpx_mock: Any) -> None:
    assert "term must not be empty" in await call_tool_error(mcp, "search_images", term="  ")
    assert httpx_mock.get_requests() == []


# ── remove ─────────────────────────────────────────────────────────────


# Previews, the force parameter and the modes: tests/test_tools/test_image_safety.py.


@pytest.mark.asyncio
async def test_remove_image_needs_confirm(mcp: Any, httpx_mock: Any) -> None:
    """remove_image returns a proposal; it only reads (inspect + usage lookup)."""
    httpx_mock.add_response(method="GET", json={"success": True, "data": []}, is_reusable=True)
    result = await call_tool(mcp, "remove_image", image_id="img1")
    assert result["action"] == "remove_image"
    assert result["target"] == "img1"
    assert result["classification"] == "destructive"
    assert result["confirmation_token"]
    assert "warning" in result
    assert {request.method for request in httpx_mock.get_requests()} == {"GET"}


@pytest.mark.asyncio
async def test_remove_image_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """remove_image executes the DELETE after confirm_operation."""
    httpx_mock.add_response(method="GET", json={"success": True, "data": []}, is_reusable=True)
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images/img1?force=false",
        method="DELETE",
        json={"message": "removed"},
    )
    proposal = await call_tool(ops_mcp, "remove_image", image_id="img1")
    assert "DELETE" not in [request.method for request in httpx_mock.get_requests()]

    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result == {"message": "removed"}

    request = httpx_mock.get_requests()[-1]
    assert request.method == "DELETE"
    assert request.url.path == "/api/agents/0/images/img1"
    assert request.content == b""


# ── inspect / tag ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_inspect_image(mcp: Any, httpx_mock: Any) -> None:
    """inspect_image returns image details."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images/img1",
        method="GET",
        json={"id": "img1", "repo": "nginx"},
    )
    result = await call_tool(mcp, "inspect_image", image_id="img1")
    assert result == {"secrets_redacted": 0, "data": {"id": "img1", "repo": "nginx"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "body"),
    [
        ("myrepo/app:1.0", {"repository": "myrepo/app", "tag": "1.0"}),
        ("myrepo/app", {"repository": "myrepo/app"}),
        ("localhost:5000/app", {"repository": "localhost:5000/app"}),  # the colon is a port
        ("localhost:5000/app:dev", {"repository": "localhost:5000/app", "tag": "dev"}),
    ],
)
async def test_tag_image(mcp: Any, httpx_mock: Any, target: str, body: dict[str, str]) -> None:
    """tag_image sends ``{repository, tag}`` (1.x sent ``repo``: 422)."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images/img1/tag",
        method="POST",
        json={"success": True, "data": {"message": "Image tagged successfully"}},
    )
    result = await call_tool(mcp, "tag_image", source="img1", target=target)
    assert result["data"]["message"] == "Image tagged successfully"
    assert _sent(httpx_mock) == body
    schema = load_spec().request_body_schema("POST", "/agents/{id}/images/{name}/tag")
    assert schema is not None and set(schema["properties"]) == {"$schema", "repository", "tag"} and schema["required"] == ["repository"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["", "my app", "repo@sha256:" + "a" * 64])
async def test_tag_image_refuses_a_target_that_is_not_a_name(mcp: Any, httpx_mock: Any, target: str) -> None:
    error = await call_tool_error(mcp, "tag_image", source="img1", target=target)
    assert "target must be" in error and "Nothing was sent" in error
    assert httpx_mock.get_requests() == []


# ── image updates (v3 /images/updates/*) ───────────────────────────────


@pytest.mark.asyncio
async def test_check_image_update_by_reference(mcp: Any, httpx_mock: Any) -> None:
    """check_image_update hits GET /images/updates/check with imageRef."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images/updates/check",
        method="GET",
        match_params={"imageRef": "nginx:latest"},
        json={"data": {"imageRef": "nginx:latest", "hasUpdate": True}, "success": True},
    )
    result = await call_tool(mcp, "check_image_update", reference="nginx:latest")
    assert result["data"]["hasUpdate"] is True

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/images/updates/check"
    assert request.url.params["imageRef"] == "nginx:latest"
    assert "reference" not in request.url.params


@pytest.mark.asyncio
async def test_check_all_image_updates(mcp: Any, httpx_mock: Any) -> None:
    """check_all_image_updates is POST /images/updates/check?action=all."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images/updates/check",
        method="POST",
        match_params={"action": "all"},
        json={"data": {}, "success": True},
    )
    result = await call_tool(mcp, "check_all_image_updates")
    assert result["success"] is True

    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/images/updates/check"
    assert request.url.params["action"] == "all"


@pytest.mark.asyncio
async def test_get_image_update_summary(mcp: Any, httpx_mock: Any) -> None:
    """get_image_update_summary reads /images/updates/summary."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/images/updates/summary",
        method="GET",
        json={"data": {"totalImages": 100, "imagesWithUpdates": 32}, "success": True},
    )
    result = await call_tool(mcp, "get_image_update_summary")
    assert result["data"]["imagesWithUpdates"] == 32


# ── path safety (review finding 4) ────────────────────────────────────

IMAGE_ID_TOOLS = [
    ("remove_image", "image_id"),
    ("inspect_image", "image_id"),
    ("get_image_history", "image_id"),
    ("get_image_attestations", "name"),
    ("scan_image_vulnerabilities", "image_id"),
    ("get_image_vulnerabilities", "image_id"),
    ("get_vulnerability_summary", "image_id"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "arg"), IMAGE_ID_TOOLS)
@pytest.mark.parametrize("image_id", ["..", ".", "", "%2e%2e"])
async def test_image_tools_reject_dot_and_empty_ids(mcp: Any, httpx_mock: Any, tool_name: str, arg: str, image_id: str) -> None:
    """A dot/empty image ID is refused with an error result: no request, no confirmation token."""
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, tool_name, **{arg: image_id})
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
async def test_tag_image_rejects_dot_source(mcp: Any, httpx_mock: Any) -> None:
    result = await call_tool_error(mcp, "tag_image", source="..", target="repo/x")
    assert "failed: " in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("env_id", ["..", "", "%2e%2e"])
async def test_image_tools_reject_dot_env_id(mcp: Any, httpx_mock: Any, env_id: str) -> None:
    """``env_id`` is a path segment too, including for the gated prune."""
    tokens_before = len(get_token_store())
    for tool_name in ("list_images", "get_image_counts", "check_all_image_updates", "get_image_update_summary"):
        result = await call_tool_error(mcp, tool_name, env_id=env_id)
        assert "failed: " in result, tool_name
    result = await call_tool_error(mcp, "prune_images", env_id=env_id, dry_run=False)
    assert "failed: " in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_id", "raw_path"),
    [
        ("up/containers/abc", b"/api/agents/0/images/up%2Fcontainers%2Fabc"),
        ("a/b", b"/api/agents/0/images/a%2Fb"),
        ("img1?force=true", b"/api/agents/0/images/img1%3Fforce%3Dtrue"),
        ("données", b"/api/agents/0/images/donn%C3%A9es"),
    ],
)
async def test_inspect_image_cannot_leave_the_images_route(mcp: Any, httpx_mock: Any, image_id: str, raw_path: bytes) -> None:
    """Before the fix: ``inspect_image("../containers/abc")`` used to send ``GET /api/agents/0/containers/abc``."""
    httpx_mock.add_response(status_code=404, json={"detail": "image not found"})
    result = await call_tool_error(mcp, "inspect_image", image_id=image_id)
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path
    assert request.url.query == b""


@pytest.mark.asyncio
async def test_remove_image_hostile_id_stays_on_images_route_when_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """Before the fix: a confirmed ``remove_image("../containers/abc")`` used to ``DELETE /api/agents/0/containers/abc``."""
    httpx_mock.add_response(method="GET", json={"success": True, "data": []}, is_reusable=True)
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "image not found"})
    proposal = await call_tool(ops_mcp, "remove_image", image_id="up/containers/abc")
    assert proposal["target"] == "up/containers/abc"

    await call_tool_error(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    requests = httpx_mock.get_requests()
    assert [request.method for request in requests] == ["GET", "DELETE"]
    assert requests[0].url.raw_path == b"/api/agents/0/images/up%2Fcontainers%2Fabc"
    assert requests[1].url.raw_path == b"/api/agents/0/images/up%2Fcontainers%2Fabc?force=false"


@pytest.mark.asyncio
async def test_scan_image_vulnerabilities_encodes_id_and_keeps_literal_suffix(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"status": "queued"})
    await call_tool(mcp, "scan_image_vulnerabilities", image_id="sha256:ab/up/up")
    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.raw_path == b"/api/agents/0/images/sha256%3Aab%2Fup%2Fup/vulnerabilities/scan"
