"""Tests for volume tools against the Arcane v3 routes."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client

from arcane_mcp.safety import get_token_store
from tests.conftest import audit_entries, build_full_server, call_tool, call_tool_error, register_operations
from tests.test_confirmation import User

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


def inspected(name: str, **fields: Any) -> dict[str, Any]:
    """``GET .../volumes/{name}``: an unused 2 KB volume unless told otherwise."""
    record: dict[str, Any] = {"name": name, "driver": "local", "inUse": False, "containers": [], "size": 2048}
    record.update(fields)
    return {"success": True, "data": record}


def changes(httpx_mock: Any) -> list[Any]:
    """The requests that are not reads."""
    return [request for request in httpx_mock.get_requests() if request.method not in ("GET", "HEAD")]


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
    """remove_volume returns a proposal with a preview; it only reads."""
    httpx_mock.add_response(url=f"{BASE}/my-vol", method="GET", json=inspected("my-vol"))
    result = await call_tool(mcp, "remove_volume", name="my-vol")
    assert result["action"] == "remove_volume"
    assert result["target"] == "volume:my-vol"
    assert result["classification"] == "destructive"
    assert result["confirmation_token"]
    assert result["warning"] == (
        "Deletes volume 'my-vol' and everything stored in it (2.0 KB of data). Only a backup can bring it back. No container references it."
    )
    assert result["volume"] == {"name": "my-vol", "driver": "local", "size_bytes": 2048, "size": "2.0 KB", "in_use": False}
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]


@pytest.mark.asyncio
async def test_remove_volume_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """remove_volume sends force as a query parameter after confirm_operation."""
    httpx_mock.add_response(
        url=f"{BASE}/my-vol",
        method="DELETE",
        match_params={"force": "false"},
        json={"message": "removed"},
    )
    httpx_mock.add_response(url=f"{BASE}/my-vol", method="GET", json=inspected("my-vol"))
    proposal = await call_tool(ops_mcp, "remove_volume", name="my-vol")
    assert changes(httpx_mock) == []

    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result == {"message": "removed"}

    (request,) = changes(httpx_mock)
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
    httpx_mock.add_response(url=f"{BASE}/my-vol", method="GET", json=inspected("my-vol"))
    proposal = await call_tool(ops_mcp, "remove_volume", name="my-vol", force=True)
    assert proposal["force"] is True
    await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert changes(httpx_mock)[0].url.params["force"] == "true"


ANON = {"com.docker.volume.anonymous": ""}
UNUSED = {"inUse": "false", "sort": "size", "order": "desc", "start": "0", "limit": "100"}


def unused_volume(name: str, size: int = 0, anonymous: bool = True) -> dict[str, Any]:
    return {"name": name, "driver": "local", "inUse": False, "size": size, "labels": ANON if anonymous else {"app": "x"}}


@pytest.mark.asyncio
async def test_prune_volumes_dry_run_lists_what_would_go(mcp: Any, httpx_mock: Any) -> None:
    """Regression (review finding 11): the dry run was a canned warning that previewed nothing.

    It reads the unused volumes, keeps the anonymous ones (the only ones
    Arcane's prune takes), sums their sizes and says how many named ones stay.
    """
    rows = [
        unused_volume("a" * 64, 3 * 1024**3),
        unused_volume("pgdata", 5 * 1024**3, anonymous=False),
        unused_volume("b" * 64, 1024**2),
    ]
    httpx_mock.add_response(url=BASE, method="GET", match_params=UNUSED, json=_envelope(rows))
    result = await call_tool(mcp, "prune_volumes")

    assert result["dry_run"] is True and result["action"] == "prune_volumes"
    assert result["count"] == 2
    assert result["reclaimable_bytes"] == 3 * 1024**3 + 1024**2
    assert result["reclaimable"] == "3.0 GB"
    assert result["items"] == [{"name": "a" * 64, "size": 3 * 1024**3}, {"name": "b" * 64, "size": 1024**2}]
    assert result["unused_named_volumes_kept"] == 1
    assert "pgdata" not in json.dumps(result["items"])
    assert any("1 unused named volume(s) stay" in note for note in result["notes"])
    assert "dry_run=false" in result["next_step"]
    assert "confirmation_token" not in result
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]
    assert audit_entries() == []  # a dry run changes nothing and is not an operation


@pytest.mark.asyncio
async def test_prune_volumes_dry_run_with_nothing_to_prune(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=BASE, method="GET", match_params=UNUSED, json=_envelope([]))
    result = await call_tool(mcp, "prune_volumes")
    assert result["count"] == 0 and result["items"] == [] and result["reclaimable"] == "0 B"
    assert "unused_named_volumes_kept" not in result and "size_unknown" not in result


@pytest.mark.asyncio
async def test_prune_volumes_dry_run_fills_missing_sizes_from_the_size_list(mcp: Any, httpx_mock: Any) -> None:
    """``Volume.size`` is 0 until Arcane computed it: one extra read, and what stays unknown is said."""
    rows = [unused_volume("a" * 64), unused_volume("b" * 64), unused_volume("c" * 64, 10)]
    httpx_mock.add_response(url=BASE, method="GET", match_params=UNUSED, json=_envelope(rows))
    httpx_mock.add_response(url=f"{BASE}/sizes", method="GET", json={"success": True, "data": [{"name": "a" * 64, "size": 4096}]})
    result = await call_tool(mcp, "prune_volumes")
    assert result["count"] == 3
    assert result["reclaimable_bytes"] == 4106
    assert result["size_unknown"] == 1
    assert result["items"] == [{"name": "a" * 64, "size": 4096}, {"name": "c" * 64, "size": 10}, {"name": "b" * 64}]
    assert any("reclaimable size is a minimum" in note for note in result["notes"])


@pytest.mark.asyncio
async def test_prune_volumes_dry_run_survives_a_failing_size_lookup(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=BASE, method="GET", match_params=UNUSED, json=_envelope([unused_volume("a" * 64)]))
    httpx_mock.add_response(url=f"{BASE}/sizes", method="GET", status_code=500, json={"detail": "df failed"})
    result = await call_tool(mcp, "prune_volumes")
    assert result["count"] == 1 and result["size_unknown"] == 1 and result["reclaimable_bytes"] == 0


@pytest.mark.asyncio
async def test_prune_volumes_dry_run_is_bounded(mcp: Any, httpx_mock: Any) -> None:
    """700 unused volumes: five pages are read, ten are listed, and the count says it is a minimum."""
    from arcane_mcp import budget
    from arcane_mcp.previews import PREVIEW_ITEMS, PREVIEW_SCAN

    def page(request: Any) -> Any:
        import httpx

        start = int(request.url.params["start"])
        rows = [unused_volume(f"{index:064x}", 1000 + index) for index in range(start, min(start + 100, 700))]
        return httpx.Response(
            200, json={"success": True, "data": rows, "pagination": {"hasNextPage": start + 100 < 700, "totalItems": 700}}
        )

    httpx_mock.add_callback(page, method="GET", is_reusable=True)
    result = await call_tool(mcp, "prune_volumes")
    assert len(httpx_mock.get_requests()) == PREVIEW_SCAN // 100
    assert result["count"] == PREVIEW_SCAN and result["count_is_minimum"] is True
    assert len(result["items"]) == PREVIEW_ITEMS
    assert result["items_omitted"] == PREVIEW_SCAN - PREVIEW_ITEMS
    assert len(json.dumps(result)) < budget.max_response_chars() // 4


@pytest.mark.asyncio
async def test_prune_volumes_dry_run_reports_a_failed_read_as_an_error(mcp: Any, httpx_mock: Any) -> None:
    """No list, no preview: an error, not an empty "nothing to prune"."""
    httpx_mock.add_response(method="GET", status_code=500, json={"detail": "docker is down"})
    error = await call_tool_error(mcp, "prune_volumes")
    assert error.startswith("prune_volumes failed: GET /api/agents/0/volumes failed: HTTP 500")


@pytest.mark.asyncio
async def test_prune_volumes_proposal_carries_the_preview(ops_mcp: Any, httpx_mock: Any) -> None:
    """dry_run=False proposes with the same preview; the confirmed prune is one POST and a short report."""
    rows = [unused_volume("a" * 64, 2 * 1024**2), unused_volume("pgdata", 9, anonymous=False)]
    httpx_mock.add_response(url=BASE, method="GET", match_params=UNUSED, json=_envelope(rows))
    proposal = await call_tool(ops_mcp, "prune_volumes", dry_run=False)
    assert proposal["confirmation_token"] and proposal["target"] == "unused anonymous volumes"
    assert proposal["warning"].endswith("Right now that is 1 volume(s), about 2.0 MB.")
    assert proposal["would_remove"]["count"] == 1 and proposal["would_remove"]["unused_named_volumes_kept"] == 1
    assert changes(httpx_mock) == []

    deleted = [f"{index:064x}" for index in range(14)]
    httpx_mock.add_response(
        url=f"{BASE}/prune",
        method="POST",
        json={"success": True, "data": {"volumesDeleted": deleted, "spaceReclaimed": 2 * 1024**2, "activityId": "act-1"}},
    )
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {
        "success": True,
        "deleted_count": 14,
        "space_reclaimed_bytes": 2 * 1024**2,
        "space_reclaimed": "2.0 MB",
        "deleted": deleted[:10],
        "deleted_omitted": 4,
        "activity_id": "act-1",
    }
    (request,) = changes(httpx_mock)
    assert (request.method, request.url.path, request.content) == ("POST", "/api/agents/0/volumes/prune", b"")
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_approved", "operation_result"]
    assert audit_entries("operation_result")[-1]["success"] is True


@pytest.mark.asyncio
async def test_prune_volumes_without_confirmation_mode_reads_nothing_first(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``none`` mode: nobody would read a preview, so the prune is the only request — and it is audited."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(
        url=f"{BASE}/prune", method="POST", json={"success": True, "data": {"volumesDeleted": None, "spaceReclaimed": 0}}
    )
    result = await call_tool(mcp, "prune_volumes", dry_run=False)
    assert result == {"success": True, "deleted_count": 0, "space_reclaimed_bytes": 0, "space_reclaimed": "0 B", "deleted": []}
    assert [request.method for request in httpx_mock.get_requests()] == ["POST"]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_result"]


@pytest.mark.asyncio
async def test_prune_volumes_rejects_a_bad_env_id_before_reading(mcp: Any, httpx_mock: Any) -> None:
    for dry_run in (True, False):
        assert "Invalid path segment" in await call_tool_error(mcp, "prune_volumes", env_id="..", dry_run=dry_run)
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0


# ── remove_volume: what the confirmation shows ─────────────────────────


@pytest.mark.asyncio
async def test_remove_volume_preview_names_the_containers_that_use_it(mcp: Any, httpx_mock: Any) -> None:
    users = ["c1" * 32, "c2" * 32]
    httpx_mock.add_response(url=f"{BASE}/media", method="GET", json=inspected("media", inUse=True, containers=users, size=0))
    httpx_mock.add_response(url=f"{BASE}/sizes", method="GET", json={"success": True, "data": [{"name": "media", "size": 40 * 1024**3}]})
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/containers",
        method="GET",
        match_params={"start": "0", "limit": "100"},
        json={"success": True, "data": [{"id": "c1" * 32, "names": ["/radarr"]}, {"id": "zz", "names": ["/other"]}]},
    )
    proposal = await call_tool(mcp, "remove_volume", name="media")
    assert proposal["volume"] == {
        "name": "media",
        "driver": "local",
        "size_bytes": 40 * 1024**3,
        "size": "40.0 GB",
        "in_use": True,
        "used_by": ["radarr", "c2c2c2c2c2c2"],  # a container the lookup does not know stays a short ID
    }
    assert proposal["warning"] == (
        "Deletes volume 'media' and everything stored in it (40.0 GB of data). Only a backup can bring it back. "
        "It is referenced by container(s) radarr, c2c2c2c2c2c2: Docker refuses to remove a volume a container still uses."
    )
    assert changes(httpx_mock) == []


@pytest.mark.asyncio
async def test_remove_volume_preview_says_when_the_size_is_unknown(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/data", method="GET", json=inspected("data", size=0, usageData={"Size": -1, "RefCount": -1}))
    httpx_mock.add_response(url=f"{BASE}/sizes", method="GET", status_code=500, json={"detail": "df failed"})
    proposal = await call_tool(mcp, "remove_volume", name="data")
    assert proposal["volume"]["size"] == "unknown" and "size_bytes" not in proposal["volume"]
    assert "(size unknown)" in proposal["warning"]


@pytest.mark.asyncio
async def test_remove_volume_reads_dockers_capitalised_usage_size(mcp: Any, httpx_mock: Any) -> None:
    """``usageData`` is Docker's own struct: ``Size`` / ``RefCount``, not ``size``."""
    httpx_mock.add_response(url=f"{BASE}/data", method="GET", json=inspected("data", size=0, usageData={"Size": 512, "RefCount": 0}))
    proposal = await call_tool(mcp, "remove_volume", name="data")
    assert proposal["volume"]["size_bytes"] == 512


@pytest.mark.asyncio
async def test_remove_volume_of_an_unknown_volume_proposes_nothing(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/nope", method="GET", status_code=404, json={"detail": "volume not found"})
    error = await call_tool_error(mcp, "remove_volume", name="nope")
    assert error.startswith("remove_volume failed: GET /api/agents/0/volumes/nope failed: HTTP 404")
    assert len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_remove_volume_asks_the_user_with_the_preview(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``elicit`` mode: the user sees size and users, and a "no" sends no DELETE."""
    monkeypatch.delenv("ARCANE_MCP_CONFIRM")
    users = ["c1" * 32]
    httpx_mock.add_response(url=f"{BASE}/media", method="GET", json=inspected("media", inUse=True, containers=users, size=7 * 1024**3))
    httpx_mock.add_response(method="GET", json={"success": True, "data": [{"id": "c1" * 32, "names": ["/radarr"]}]})
    user = User("no")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = await session.call_tool("remove_volume", {"name": "media"})
    assert result.data["status"] == "declined" and result.data["executed"] is False
    assert "7.0 GB of data" in user.messages[0] and "radarr" in user.messages[0]
    assert changes(httpx_mock) == []
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_declined"]


@pytest.mark.asyncio
async def test_remove_volume_without_confirmation_mode_is_one_request(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{BASE}/my-vol?force=false", method="DELETE", json={"message": "removed"})
    assert await call_tool(mcp, "remove_volume", name="my-vol") == {"message": "removed"}
    assert [request.method for request in httpx_mock.get_requests()] == ["DELETE"]
    done = audit_entries("operation_result")[-1]
    assert (done["action"], done["target"], done["mode"], done["success"]) == ("remove_volume", "volume:my-vol", "none", True)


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
    """restore_volume_backup proposes, showing the backup it found; it only reads."""
    backup = {"id": "b1", "volumeName": "data-vol", "createdAt": "2026-12-01T03:00:00Z", "status": "completed", "size": 4096}
    backup["type"] = "volume"
    httpx_mock.add_response(
        url=f"{BASE}/data-vol/backups",
        method="GET",
        match_params={"search": "b1", "start": "0", "limit": "20"},
        json=_envelope([{**backup, "id": "b10"}, {**backup, "destination": "/backups/x", "trigger": "manual"}]),
    )
    result = await call_tool(mcp, "restore_volume_backup", volume_name="data-vol", backup_id="b1")
    assert result["action"] == "restore_volume_backup"
    assert result["target"] == "volume:data-vol/backup:b1"
    assert result["backup"] == backup  # the compact item of the exact id, not of "b10"
    assert "what the volume holds now is lost" in result["warning"] and "stopped for the restore" in result["warning"]
    assert changes(httpx_mock) == []


@pytest.mark.asyncio
async def test_restore_volume_backup_says_when_the_backup_is_not_listed(mcp: Any, httpx_mock: Any) -> None:
    """Not a refusal (Arcane decides on confirm), but whoever approves is told."""
    httpx_mock.add_response(method="GET", json=_envelope([]))
    result = await call_tool(mcp, "restore_volume_backup", volume_name="data-vol", backup_id="b1")
    assert result["confirmation_token"]
    assert result["backup"] == "not found in the backup list of volume 'data-vol'; check list_volume_backups"


@pytest.mark.asyncio
async def test_restore_volume_backup_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """restore_volume_backup posts to /backups/{id}?action=restore on v3."""
    httpx_mock.add_response(
        url=f"{BASE}/data-vol/backups/b1",
        method="POST",
        match_params={"action": "restore"},
        json={"message": "restored"},
    )
    httpx_mock.add_response(method="GET", json=_envelope([]))
    proposal = await call_tool(ops_mcp, "restore_volume_backup", volume_name="data-vol", backup_id="b1")
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result == {"message": "restored"}

    (request,) = changes(httpx_mock)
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
    assert proposal["warning"] == "Deletes volume backup b9 for good; this cannot be undone. The volume is not touched."
    assert httpx_mock.get_requests() == []
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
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
    assert result == {"secrets_redacted": 0, "data": {"content": "hello", "relativePath": "notes.txt"}}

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
    httpx_mock.add_response(method="GET", json=inspected("up/containers/abc"))
    proposal = await call_tool(ops_mcp, "remove_volume", name="up/containers/abc")
    assert httpx_mock.get_requests()[0].url.raw_path == b"/api/agents/0/volumes/up%2Fcontainers%2Fabc"  # the preview read too
    assert proposal["target"] == "volume:up/containers/abc"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == "/api/agents/0/volumes/up%2Fcontainers%2Fabc"

    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    (request,) = changes(httpx_mock)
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
    httpx_mock.add_response(method="GET", json=_envelope([]))
    proposal = await call_tool(ops_mcp, "restore_volume_backup", volume_name="a/b", backup_id="up/x?action=delete")
    lookup = httpx_mock.get_requests()[0]
    assert lookup.url.raw_path.startswith(b"/api/agents/0/volumes/a%2Fb/backups?") and lookup.url.params["search"] == "up/x?action=delete"
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    (request,) = changes(httpx_mock)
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
