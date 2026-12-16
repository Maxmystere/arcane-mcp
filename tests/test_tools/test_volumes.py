"""Tests for volume tools against the Arcane v3 routes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from arcane_mcp.safety import get_token_store
from tests.conftest import call_tool, call_tool_error, register_operations

BASE = "http://localhost:3552/api/agents/0/volumes"


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


def _envelope(items: list[dict[str, Any]], has_next: bool = False) -> dict[str, Any]:
    return {
        "data": items,
        "pagination": {"hasNextPage": has_next, "totalItems": len(items)},
        "success": True,
    }


@pytest.mark.asyncio
async def test_list_volumes(mcp: Any, httpx_mock: Any) -> None:
    """list_volumes asks for one bounded page and returns the shared list shape (details: test_volume_lists.py)."""
    httpx_mock.add_response(
        url=BASE,
        method="GET",
        match_params={"start": "0", "limit": "50"},
        json=_envelope([{"name": "data-vol", "driver": "local"}]),
    )
    result = await call_tool(mcp, "list_volumes")
    assert result["items"] == [{"name": "data-vol", "driver": "local"}]
    assert (result["total"], result["has_more"]) == (1, False)

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/volumes"


@pytest.mark.asyncio
async def test_list_volumes_follows_pages_up_to_limit(mcp: Any, httpx_mock: Any) -> None:
    """list_volumes keeps requesting while hasNextPage is true and the limit is not reached."""
    httpx_mock.add_response(
        url=BASE,
        method="GET",
        match_params={"start": "0", "limit": "50"},
        json=_envelope([{"name": "vol-1"}], has_next=True),
    )
    httpx_mock.add_response(
        url=BASE,
        method="GET",
        match_params={"start": "1", "limit": "49"},
        json=_envelope([{"name": "vol-2"}], has_next=False),
    )
    result = await call_tool(mcp, "list_volumes")
    assert [v["name"] for v in result["items"]] == ["vol-1", "vol-2"]
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_create_volume(mcp: Any, httpx_mock: Any) -> None:
    """create_volume posts name, driver and labels as a map."""
    httpx_mock.add_response(
        url=BASE,
        method="POST",
        json={"name": "my-vol", "driver": "local"},
    )
    result = await call_tool(mcp, "create_volume", name="my-vol", labels="tier=db,owner=mike")
    assert result["name"] == "my-vol"

    body = json.loads(httpx_mock.get_requests()[0].content)
    assert body == {"name": "my-vol", "driver": "local", "labels": {"tier": "db", "owner": "mike"}}


@pytest.mark.asyncio
async def test_inspect_volume(mcp: Any, httpx_mock: Any) -> None:
    """inspect_volume returns volume details."""
    httpx_mock.add_response(
        url=f"{BASE}/my-vol",
        method="GET",
        json={"name": "my-vol", "mountpoint": "/data"},
    )
    result = await call_tool(mcp, "inspect_volume", name="my-vol")
    assert result["mountpoint"] == "/data"


@pytest.mark.asyncio
async def test_remove_volume_needs_confirm(mcp: Any, httpx_mock: Any) -> None:
    """remove_volume returns a proposal and touches no endpoint."""
    result = await call_tool(mcp, "remove_volume", name="my-vol")
    assert result["action"] == "remove_volume"
    assert result["target"] == "volume:my-vol"
    assert result["classification"] == "destructive"
    assert result["confirmation_token"]
    assert result["operation_hash"]
    assert "warning" in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_remove_volume_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """remove_volume sends force as a query parameter after confirm_operation."""
    httpx_mock.add_response(
        url=f"{BASE}/my-vol",
        method="DELETE",
        match_params={"force": "false"},
        json={"message": "removed"},
    )
    proposal = await call_tool(ops_mcp, "remove_volume", name="my-vol")
    assert httpx_mock.get_requests() == []

    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result == {"message": "removed"}

    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.path == "/api/agents/0/volumes/my-vol"
    assert request.url.params["force"] == "false"
    assert request.content == b""


@pytest.mark.asyncio
async def test_remove_volume_force_param(ops_mcp: Any, httpx_mock: Any) -> None:
    """force=True travels as ?force=true."""
    httpx_mock.add_response(
        url=f"{BASE}/my-vol",
        method="DELETE",
        match_params={"force": "true"},
        json={"message": "removed"},
    )
    proposal = await call_tool(ops_mcp, "remove_volume", name="my-vol", force=True)
    await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert httpx_mock.get_requests()[0].url.params["force"] == "true"


@pytest.mark.asyncio
async def test_prune_volumes_dry_run(mcp: Any, httpx_mock: Any) -> None:
    """prune_volumes defaults to a dry run and sends nothing."""
    result = await call_tool(mcp, "prune_volumes")
    assert result["dry_run"] is True
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_prune_volumes_proposal(mcp: Any, httpx_mock: Any) -> None:
    """prune_volumes with dry_run=False proposes POST /volumes/prune."""
    result = await call_tool(mcp, "prune_volumes", dry_run=False)
    assert result["confirmation_token"]
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_volume_counts_and_sizes(mcp: Any, httpx_mock: Any) -> None:
    """Counts and sizes read their own v3 sub-paths; sizes come back as a compact list."""
    httpx_mock.add_response(url=f"{BASE}/counts", method="GET", json={"inUse": 2, "total": 5})
    rows = [
        {"name": "data", "size": 4096, "refCount": 1, "environmentId": "0", "environmentName": "Local"},
        {"name": "old", "size": 0, "refCount": 0},
    ]
    httpx_mock.add_response(url=f"{BASE}/sizes", method="GET", json={"success": True, "data": rows}, is_reusable=True)

    assert await call_tool(mcp, "get_volume_counts") == {"inUse": 2, "total": 5}
    assert await call_tool(mcp, "get_volume_sizes") == {
        "total": 2,
        "returned": 2,
        "start": 0,
        "limit": 50,
        "has_more": False,
        "items": [{"name": "data", "size": 4096, "refCount": 1}, {"name": "old", "size": 0, "refCount": 0}],
    }
    # The endpoint has no paging: the window is cut here and no query parameter is sent.
    window = await call_tool(mcp, "get_volume_sizes", limit=1, start=1, detail=True)
    assert (window["items"], window["total"], window["has_more"]) == ([rows[1]], 2, False)
    assert all(not request.url.query for request in httpx_mock.get_requests())


@pytest.mark.asyncio
async def test_get_volume_usage(mcp: Any, httpx_mock: Any) -> None:
    """get_volume_usage reads /volumes/{name}/usage."""
    httpx_mock.add_response(url=f"{BASE}/data-vol/usage", method="GET", json={"size": 4096})
    assert await call_tool(mcp, "get_volume_usage", name="data-vol") == {"size": 4096}


@pytest.mark.asyncio
async def test_list_volume_backups(mcp: Any, httpx_mock: Any) -> None:
    """list_volume_backups reads /volumes/{name}/backups with includeTotal (details: test_volume_lists.py)."""
    httpx_mock.add_response(
        url=f"{BASE}/data-vol/backups",
        method="GET",
        match_params={"start": "0", "limit": "50", "includeTotal": "true"},
        json=_envelope([{"id": "b1"}]),
    )
    result = await call_tool(mcp, "list_volume_backups", name="data-vol")
    assert result["items"] == [{"id": "b1"}]

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/volumes/data-vol/backups"


@pytest.mark.asyncio
async def test_create_volume_backup_parses_stream(mcp: Any, httpx_mock: Any) -> None:
    """create_volume_backup reads the streamed action log instead of json()."""
    body = "\n".join(
        [
            '{"activityId":"act-1","type":"activity"}',
            '{"log":"backing up"}',
            '{"done":true}',
        ]
    )
    httpx_mock.add_response(
        url=f"{BASE}/data-vol/backups",
        method="POST",
        status_code=202,
        content=body.encode(),
        headers={"content-type": "application/x-json-stream"},
    )
    result = await call_tool(mcp, "create_volume_backup", name="data-vol")
    assert result["activityId"] == "act-1"
    assert result["logs"] == ["backing up"]
    assert result["done"] is True


@pytest.mark.asyncio
async def test_restore_volume_backup_needs_confirm(mcp: Any, httpx_mock: Any) -> None:
    """restore_volume_backup proposes and sends nothing."""
    result = await call_tool(mcp, "restore_volume_backup", volume_name="data-vol", backup_id="b1")
    assert result["action"] == "restore_volume_backup"
    assert result["target"] == "volume:data-vol/backup:b1"
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_restore_volume_backup_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """restore_volume_backup posts to /backups/{id}?action=restore on v3."""
    httpx_mock.add_response(
        url=f"{BASE}/data-vol/backups/b1",
        method="POST",
        match_params={"action": "restore"},
        json={"message": "restored"},
    )
    proposal = await call_tool(ops_mcp, "restore_volume_backup", volume_name="data-vol", backup_id="b1")
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result == {"message": "restored"}

    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/volumes/data-vol/backups/b1"
    assert request.url.params["action"] == "restore"


@pytest.mark.asyncio
async def test_delete_volume_backup_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """delete_volume_backup deletes /volumes/backups/{id}."""
    httpx_mock.add_response(
        url=f"{BASE}/backups/b9",
        method="DELETE",
        json={"message": "deleted"},
    )
    proposal = await call_tool(ops_mcp, "delete_volume_backup", backup_id="b9")
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
        operation_hash=proposal["operation_hash"],
    )
    assert result == {"message": "deleted"}
    assert httpx_mock.get_requests()[0].url.path == "/api/agents/0/volumes/backups/b9"


@pytest.mark.asyncio
async def test_download_volume_backup(mcp: Any, httpx_mock: Any) -> None:
    """download_volume_backup reads /volumes/backups/{id}/download."""
    httpx_mock.add_response(
        url=f"{BASE}/backups/b9/download",
        method="GET",
        json={"url": "http://example/backup.tar.gz"},
    )
    assert await call_tool(mcp, "download_volume_backup", backup_id="b9") == {"url": "http://example/backup.tar.gz"}


@pytest.mark.asyncio
async def test_browse_volume_uses_workspace(mcp: Any, httpx_mock: Any) -> None:
    """browse_volume reads the v3 workspace tree with a path query."""
    httpx_mock.add_response(
        url=f"{BASE}/data-vol/workspace",
        method="GET",
        match_params={"path": "/etc"},
        json={"success": True, "data": {"files": [{"name": "app.yml"}]}},
    )
    result = await call_tool(mcp, "browse_volume", name="data-vol", path="/etc")
    assert result["data"]["files"] == [{"name": "app.yml"}]

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/volumes/data-vol/workspace"
    assert request.url.params["path"] == "/etc"


@pytest.mark.asyncio
async def test_read_volume_file_uses_workspace_file(mcp: Any, httpx_mock: Any) -> None:
    """read_volume_file reads /workspace/file with a relativePath query."""
    httpx_mock.add_response(
        url=f"{BASE}/data-vol/workspace/file",
        method="GET",
        match_params={"relativePath": "notes.txt"},
        json={"success": True, "data": {"content": "hello", "relativePath": "notes.txt"}},
    )
    result = await call_tool(mcp, "read_volume_file", name="data-vol", path="notes.txt")
    assert result["classification"] == "credential_sensitive"
    assert result["data"]["data"]["content"] == "hello"

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/volumes/data-vol/workspace/file"
    assert request.url.params["relativePath"] == "notes.txt"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "kwargs"),
    [
        ("create_volume_directory", {"name": "data-vol", "path": "newdir"}),
        ("upload_to_volume", {"name": "data-vol", "path": "notes.txt", "content": "hi"}),
        ("delete_volume_file", {"name": "data-vol", "path": "notes.txt"}),
    ],
)
async def test_workspace_writes_unsupported_send_no_request(mcp: Any, httpx_mock: Any, tool: str, kwargs: dict[str, Any]) -> None:
    """The v3 workspace-manifest writes fail with 'not supported' without HTTP."""
    result = await call_tool_error(mcp, tool, **kwargs)
    assert result.startswith(f"{tool} failed: {tool} is not supported (volume:data-vol:")
    assert "manifest" in result and "No request was sent; do not retry" in result
    assert httpx_mock.get_requests() == []


# ── path safety (review finding 4) ──


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    "name",
    [
        "../containers/abc",
        "x/../../containers/abc",
        "..%2Fcontainers%2Fabc",
        "%2e%2e%2fcontainers%2fabc",
        "..\\containers\\abc",
        # dot segments only after the Docker client trims the ID (strings.TrimSpace)
        " ../containers/abc",
        "..\n",
        "\t../containers/abc",
        "%20..%2Fcontainers%2Fabc",
    ],
)
async def test_remove_volume_traversal_cannot_reach_containers_route(ops_mcp: Any, httpx_mock: Any, name: str, force: bool) -> None:
    """Regression (review finding 4): ``remove_volume("../containers/abc")``.

    Built by string interpolation, the endpoint was ``/api/agents/0/volumes/../containers/abc``;
    httpx removes dot segments, so confirming sent ``DELETE /api/agents/0/containers/abc``
    while the token and audit log said ``volume:../containers/abc``.

    The name is refused outright — no token, no request.  Encoding it
    (``..%2Fcontainers%2Fabc``) would only move the traversal one hop: Arcane
    decodes path parameters and the Docker client joins them into its own URL.
    The same client trims whitespace off the ID first, so `` ../containers/abc``
    (sent as ``%20..%2Fcontainers%2Fabc``) took the same route and is refused too.
    """
    tokens_before = len(get_token_store())
    result = await call_tool_error(ops_mcp, "remove_volume", name=name, force=force)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert len(get_token_store()) == tokens_before
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_remove_volume_replays_the_encoded_path(ops_mcp: Any, httpx_mock: Any) -> None:
    """A name with a slash stays one encoded segment from proposal to the confirmed request."""
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "volume not found"})
    proposal = await call_tool(ops_mcp, "remove_volume", name="up/containers/abc")
    assert proposal["target"] == "volume:up/containers/abc"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/0/volumes/up%2Fcontainers%2Fabc"

    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/api/agents/0/volumes/up%2Fcontainers%2Fabc?force=false"
    assert b"/containers/abc" not in request.url.raw_path


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["..", ".", "", "%2e%2e", "%252e%252e"])
async def test_remove_volume_rejects_dot_and_empty_names(mcp: Any, httpx_mock: Any, name: str) -> None:
    """Dot/empty names are refused: error result, no token, no request."""
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, "remove_volume", name=name)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert len(get_token_store()) == tokens_before
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "raw_path"),
    [
        ("foo?x=1", b"/api/agents/0/volumes/foo%3Fx%3D1"),
        ("a/b", b"/api/agents/0/volumes/a%2Fb"),
        ("données", b"/api/agents/0/volumes/donn%C3%A9es"),
    ],
)
async def test_inspect_volume_encodes_name(mcp: Any, httpx_mock: Any, name: str, raw_path: bytes) -> None:
    httpx_mock.add_response(status_code=404, json={"detail": "volume not found"})
    error = await call_tool_error(mcp, "inspect_volume", name=name)
    assert httpx_mock.get_requests()[0].url.raw_path == raw_path
    assert f"GET {raw_path.decode()} failed: HTTP 404" in error  # the text shows the path as it was sent


@pytest.mark.asyncio
async def test_restore_volume_backup_encodes_both_segments(ops_mcp: Any, httpx_mock: Any) -> None:
    """Neither the volume name nor the backup id can add segments or smuggle a different ``action``."""
    httpx_mock.add_response(method="POST", json={"success": True})
    proposal = await call_tool(ops_mcp, "restore_volume_backup", volume_name="a/b", backup_id="up/x?action=delete")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == b"/api/agents/0/volumes/a%2Fb/backups/up%2Fx%3Faction%3Ddelete?action=restore"
    assert dict(request.url.params) == {"action": "restore"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "kwargs"),
    [
        ("inspect_volume", {"name": ".."}),
        ("get_volume_usage", {"name": ".."}),
        ("list_volume_backups", {"name": ".."}),
        ("create_volume_backup", {"name": ".."}),
        ("restore_volume_backup", {"volume_name": "v", "backup_id": ".."}),
        ("delete_volume_backup", {"backup_id": ".."}),
        ("download_volume_backup", {"backup_id": ".."}),
        ("browse_volume", {"name": ".."}),
        ("read_volume_file", {"name": "..", "path": "a.txt"}),
        ("list_volumes", {"env_id": ".."}),
    ],
)
async def test_volume_tools_reject_dot_segments(mcp: Any, httpx_mock: Any, tool: str, kwargs: dict[str, Any]) -> None:
    """Every volume tool that builds a path refuses ``..``: error result, no token, no request."""
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, tool, **kwargs)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert len(get_token_store()) == tokens_before
    assert httpx_mock.get_requests() == []
