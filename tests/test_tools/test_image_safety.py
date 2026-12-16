"""Phase 4 for the image tools: a real prune preview and a remove preview.

* ``prune_images(dry_run=True)`` lists what would be removed, how many and how
  much space that frees — bounded — instead of a canned warning (review
  finding 11, brief 4.9).  The executed prune always sends its mode: an empty
  body made Arcane v3.1.1 prune **every** unused image
  (``image/handler.go:481-496``).  Its result is a short report.
* ``remove_image`` says which image it means, its tags and what uses it before
  anything is asked or sent, and sends ``force`` as the query parameter the
  spec has (it used to be a request body Arcane ignored).
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from arcane_mcp.previews import PREVIEW_ITEMS, PREVIEW_SCAN, REPORT_ITEMS
from arcane_mcp.safety import get_token_store
from tests.conftest import PROPOSAL_KEYS, audit_entries, build_full_server, call_tool, call_tool_error, register_operations
from tests.test_confirmation import User

BASE = "http://localhost:3552/api/agents/0"
IMAGES = re.compile(rf"^{re.escape(BASE)}/images\?")
MB = 1024 * 1024


def image_id(index: int) -> str:
    return "sha256:" + f"{index + 16:02x}" * 32


def image(index: int, *tags: str, size: int = 100 * MB, **extra: Any) -> dict[str, Any]:
    """An unused ``ImageSummary``; without tags it is dangling."""
    return {"id": image_id(index), "repoTags": list(tags), "size": size, "inUse": False, "usedBy": [], **extra}


def page(rows: list[Any], has_next: bool = False) -> dict[str, Any]:
    return {"success": True, "data": rows, "pagination": {"hasNextPage": has_next, "totalItems": len(rows)}}


UNUSED = [
    image(0, "ghcr.io/example/old:1.0", size=900 * MB),
    image(1, size=300 * MB),
    image(2, "<none>:<none>", size=200 * MB),  # Docker's placeholder is not a tag
    image(3, "redis:6", size=50 * MB),
]


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    return register_operations(mcp)


def methods(httpx_mock: Any) -> list[str]:
    return [request.method for request in httpx_mock.get_requests()]


# ── prune_images: the dry run ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_prune_dry_run_lists_the_dangling_images_with_count_and_size(ops_mcp: Any, httpx_mock: Any) -> None:
    """Before: a canned "Dry-run. Set dry_run=False" text and no request at all."""
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(UNUSED))
    result = await call_tool(ops_mcp, "prune_images")  # dry_run and mode="dangling" are the defaults

    assert result["dry_run"] is True and result["action"] == "prune_images" and result["mode"] == "dangling"
    assert result["count"] == 2
    assert result["reclaimable_bytes"] == 500 * MB and result["reclaimable"] == "500.0 MB"
    assert result["items"] == [{"id": image_id(1)[7:19], "size": 300 * MB}, {"id": image_id(2)[7:19], "size": 200 * MB}]
    assert result["unused_tagged_images_kept"] == 2
    assert any("mode='all'" in note for note in result["notes"])
    assert "dry_run=false" in result["next_step"]

    (request,) = httpx_mock.get_requests()  # one GET, nothing else
    assert request.method == "GET"
    assert request.url.params["inUse"] == "false" and request.url.params["sort"] == "size"
    assert len(get_token_store()) == 0 and "confirmation_token" not in result
    assert audit_entries() == []  # a dry run changes nothing and is not logged


@pytest.mark.asyncio
async def test_prune_dry_run_mode_all_takes_every_unused_image_and_arcanes_own_size(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(UNUSED))
    httpx_mock.add_response(url=f"{BASE}/system/df", method="GET", json={"success": True, "data": {"unusedImagesBytes": 1200 * MB}})
    result = await call_tool(mcp, "prune_images", mode="all")

    assert result["count"] == 4 and "unused_tagged_images_kept" not in result
    assert result["reclaimable_bytes"] == 1200 * MB and result["reclaimable"] == "1.2 GB"
    assert result["items"][0] == {"id": image_id(0)[7:19], "tags": ["ghcr.io/example/old:1.0"], "size": 900 * MB}
    assert "tags" not in result["items"][2]
    assert methods(httpx_mock) == ["GET", "GET"]


@pytest.mark.asyncio
async def test_prune_dry_run_mode_all_falls_back_to_the_sum_of_sizes(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(UNUSED))
    httpx_mock.add_response(url=f"{BASE}/system/df", method="GET", status_code=500, json={"detail": "df failed"})
    result = await call_tool(mcp, "prune_images", mode="all")
    assert result["reclaimable_bytes"] == 1450 * MB
    assert any("sum of the listed images' sizes" in note for note in result["notes"])


@pytest.mark.asyncio
async def test_prune_dry_run_with_nothing_to_remove(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=IMAGES, method="GET", json=page([image(0, "nginx:latest")]))
    result = await call_tool(mcp, "prune_images")
    assert result["count"] == 0 and result["items"] == [] and result["reclaimable"] == "0 B"
    assert result["unused_tagged_images_kept"] == 1


@pytest.mark.asyncio
async def test_prune_dry_run_is_bounded(mcp: Any, httpx_mock: Any) -> None:
    """Hundreds of dangling images: the count and the size cover all of them, the list only the first ones."""
    rows = [image(i, size=MB, labels={f"label{n}": "x" * 200 for n in range(20)}) for i in range(100)]
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(rows, has_next=True), is_reusable=True)
    result = await call_tool(mcp, "prune_images")

    assert result["count"] == PREVIEW_SCAN and result["count_is_minimum"] is True
    assert result["reclaimable_bytes"] == PREVIEW_SCAN * MB
    assert len(result["items"]) == PREVIEW_ITEMS and result["items_omitted"] == PREVIEW_SCAN - PREVIEW_ITEMS
    assert len(json.dumps(result)) < 2000
    assert len(httpx_mock.get_requests()) == PREVIEW_SCAN // 100


@pytest.mark.asyncio
async def test_prune_rejects_an_unknown_mode_without_a_request(mcp: Any, httpx_mock: Any) -> None:
    with pytest.raises((ToolError, ValidationError)):
        await call_tool(mcp, "prune_images", mode="everything", dry_run=False)
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0


@pytest.mark.asyncio
async def test_prune_dry_run_reports_a_failed_listing_as_an_error(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=IMAGES, method="GET", status_code=503, json={"detail": "docker is down"})
    error = await call_tool_error(mcp, "prune_images")
    assert error.startswith("prune_images failed: GET /api/agents/0/images failed: HTTP 503: docker is down.")


# ── prune_images: the real thing ──────────────────────────────────────

REPORT = {"success": True, "data": {"imagesDeleted": [image_id(1), image_id(2)], "spaceReclaimed": 480 * MB}}


@pytest.mark.asyncio
async def test_prune_proposal_shows_what_would_go_and_sends_only_gets(ops_mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(UNUSED))
    proposal = await call_tool(ops_mcp, "prune_images", dry_run=False)

    assert set(proposal) >= PROPOSAL_KEYS
    assert proposal["action"] == "prune_images" and proposal["target"] == "dangling images"
    assert proposal["classification"] == "destructive"
    assert "untagged (dangling) unused images" in proposal["warning"]
    assert "Right now that is 2 image(s), about 500.0 MB." in proposal["warning"]
    assert proposal["would_remove"]["count"] == 2 and len(proposal["would_remove"]["items"]) == 2
    assert methods(httpx_mock) == ["GET"]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed"]


@pytest.mark.asyncio
async def test_confirmed_prune_always_sends_its_mode_and_reports_what_was_reclaimed(ops_mcp: Any, httpx_mock: Any) -> None:
    """Regression: the POST had no body, which Arcane v3.1.1 reads as mode "all" (docker image prune -a)."""
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(UNUSED))
    httpx_mock.add_response(url=f"{BASE}/images/prune", method="POST", json=REPORT)
    proposal = await call_tool(ops_mcp, "prune_images", dry_run=False)
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])

    post = httpx_mock.get_requests()[-1]
    assert post.method == "POST" and post.url.query == b""
    assert json.loads(post.content) == {"mode": "dangling"}
    assert result == {
        "success": True,
        "mode": "dangling",
        "deleted_count": 2,
        "space_reclaimed_bytes": 480 * MB,
        "space_reclaimed": "480.0 MB",
        "deleted": [image_id(1)[7:19], image_id(2)[7:19]],
    }
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_approved", "operation_result"]
    done = audit_entries("operation_result")[-1]
    assert done["success"] is True and done["action"] == "prune_images" and done["target"] == "dangling images"
    assert done["result"]["space_reclaimed_bytes"] == 480 * MB


@pytest.mark.asyncio
async def test_prune_mode_all_is_sent_as_all_and_says_so(ops_mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(UNUSED))
    httpx_mock.add_response(url=f"{BASE}/system/df", method="GET", json={"success": True, "data": {"unusedImagesBytes": 1200 * MB}})
    httpx_mock.add_response(url=f"{BASE}/images/prune", method="POST", json=REPORT)
    proposal = await call_tool(ops_mcp, "prune_images", mode="all", dry_run=False)
    assert proposal["target"] == "all images" and "ALL images no container uses" in proposal["warning"]
    assert "4 image(s), about 1.2 GB" in proposal["warning"]
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert json.loads(httpx_mock.get_requests()[-1].content) == {"mode": "all"}


@pytest.mark.asyncio
async def test_prune_in_none_mode_is_one_request_and_still_audited(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{BASE}/images/prune", method="POST", json=REPORT)
    result = await call_tool(mcp, "prune_images", dry_run=False)
    assert result["deleted_count"] == 2 and result["space_reclaimed"] == "480.0 MB"
    assert methods(httpx_mock) == ["POST"]  # nobody would read a preview
    assert [(entry["event"], entry["mode"]) for entry in audit_entries()] == [("operation_proposed", "none"), ("operation_result", "none")]


@pytest.mark.asyncio
async def test_prune_report_is_bounded(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``imagesDeleted`` has an entry per tag and per image: hundreds of lines for a big prune."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    deleted = [image_id(i % 200) for i in range(400)] + ["ghcr.io/example/app:old"]
    httpx_mock.add_response(method="POST", json={"success": True, "data": {"imagesDeleted": deleted, "spaceReclaimed": 3 * 1024 * MB}})
    result = await call_tool(mcp, "prune_images", mode="all", dry_run=False)
    assert result["deleted_count"] == 401 and result["space_reclaimed"] == "3.0 GB"
    assert len(result["deleted"]) == REPORT_ITEMS and result["deleted_omitted"] == 401 - REPORT_ITEMS
    assert len(json.dumps(result)) < 600


@pytest.mark.asyncio
async def test_prune_answer_without_a_report_says_so(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(method="POST", json={"success": True})
    result = await call_tool(mcp, "prune_images", dry_run=False)
    assert result["deleted_count"] == 0 and "space_reclaimed" not in result and "no prune report" in result["note"]


@pytest.mark.asyncio
async def test_failed_prune_is_an_mcp_error_and_audited_as_failed(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(method="POST", status_code=500, json={"detail": "Failed to prune images: docker timeout"})
    error = await call_tool_error(mcp, "prune_images", dry_run=False)
    assert error.startswith(
        "prune_images failed: POST /api/agents/0/images/prune failed: HTTP 500: Failed to prune images: docker timeout."
    )
    assert len(httpx_mock.get_requests()) == 1  # never retried
    assert audit_entries("operation_result")[-1]["success"] is False


@pytest.mark.asyncio
async def test_prune_asks_the_user_with_the_preview_and_declining_sends_nothing(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "elicit")
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(UNUSED))
    user = User("no")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = (await session.call_tool("prune_images", {"dry_run": False})).data
    assert result["status"] == "declined" and result["executed"] is False
    assert "Right now that is 2 image(s), about 500.0 MB." in user.messages[0]
    assert "would_remove" in user.messages[0] and image_id(1)[7:19] in user.messages[0]
    assert methods(httpx_mock) == ["GET"]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_declined"]


@pytest.mark.asyncio
async def test_prune_runs_in_the_same_call_when_the_user_says_yes(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "elicit")
    httpx_mock.add_response(url=IMAGES, method="GET", json=page(UNUSED))
    httpx_mock.add_response(url=f"{BASE}/images/prune", method="POST", json=REPORT)
    async with Client(build_full_server(), elicitation_handler=User("yes")) as session:
        result = (await session.call_tool("prune_images", {"dry_run": False})).data
    assert result["success"] is True and result["deleted_count"] == 2
    assert methods(httpx_mock) == ["GET", "POST"]


# ── remove_image ──────────────────────────────────────────────────────

NGINX_ID = image_id(40)
NGINX = {"id": NGINX_ID, "repoTags": ["nginx:1.27", "nginx:latest"], "size": 190 * MB, "config": {"env": ["NGINX_KEY=hunter2"]}}
IN_USE = {
    "id": NGINX_ID,
    "repoTags": NGINX["repoTags"],
    "inUse": True,
    "usedBy": [{"type": "project", "name": "web", "id": "p1"}, {"type": "container", "name": "proxy", "id": "c" * 64}],
}


def inspect_answer(httpx_mock: Any, reference: str, data: dict[str, Any] | None = None) -> None:
    url = f"{BASE}/images/{quote(reference, safe='')}"
    httpx_mock.add_response(url=url, method="GET", json={"success": True, "data": data or NGINX})


@pytest.mark.asyncio
async def test_remove_image_proposal_names_tags_and_users(ops_mcp: Any, httpx_mock: Any) -> None:
    """Before: the proposal echoed the ID it was given and nothing else."""
    short = NGINX_ID[7:19]
    inspect_answer(httpx_mock, short)
    httpx_mock.add_response(url=IMAGES, method="GET", json=page([{**IN_USE, "id": image_id(41)}, IN_USE]))
    proposal = await call_tool(ops_mcp, "remove_image", image_id=short)

    assert set(proposal) >= PROPOSAL_KEYS and proposal["target"] == short
    assert proposal["image"] == {
        "id": short,
        "tags": ["nginx:1.27", "nginx:latest"],
        "size": 190 * MB,
        "removes": "image",
        "in_use": True,
        "used_by": ["project web", "container proxy"],
    }
    assert proposal["force"] is False
    assert proposal["warning"] == (
        f"Deletes image {short} (nginx:1.27, nginx:latest). It is in use by project web, container proxy: "
        "Docker refuses to remove an image a container uses unless force=true."
    )
    assert "hunter2" not in json.dumps(proposal)
    requests = httpx_mock.get_requests()
    assert [request.method for request in requests] == ["GET", "GET"]
    assert requests[1].url.params["search"] == NGINX_ID  # usage is looked up by the complete ID


@pytest.mark.asyncio
async def test_remove_image_by_tag_says_that_only_the_tag_goes(ops_mcp: Any, httpx_mock: Any) -> None:
    inspect_answer(httpx_mock, "nginx:latest")
    httpx_mock.add_response(url=IMAGES, method="GET", json=page([{**IN_USE, "inUse": False, "usedBy": []}]))
    proposal = await call_tool(ops_mcp, "remove_image", image_id="nginx:latest")
    assert proposal["image"]["removes"] == "tag" and proposal["image"]["in_use"] is False
    assert proposal["warning"] == (
        f"Removes the tag 'nginx:latest' from image {NGINX_ID[7:19]}; the image stays under nginx:1.27. No container uses it."
    )


@pytest.mark.asyncio
async def test_remove_image_by_its_last_tag_deletes_the_image(ops_mcp: Any, httpx_mock: Any) -> None:
    inspect_answer(httpx_mock, "redis", {"id": NGINX_ID, "repoTags": ["redis:latest"], "size": MB})
    httpx_mock.add_response(url=IMAGES, method="GET", json=page([]))
    proposal = await call_tool(ops_mcp, "remove_image", image_id="redis", force=True)
    assert proposal["warning"] == (
        f"Removes 'redis', the last tag of image {NGINX_ID[7:19]}, so the image is deleted. "
        "Whether a container uses it could not be determined."
    )
    assert proposal["image"]["in_use"] == "unknown" and proposal["force"] is True


@pytest.mark.asyncio
async def test_a_name_that_looks_like_an_id_prefix_is_still_a_name(ops_mcp: Any, httpx_mock: Any) -> None:
    """Docker resolves a reference as a name before it tries it as an ID prefix."""
    hexish = NGINX_ID[7:11]  # a repository called like the first characters of the ID
    inspect_answer(httpx_mock, hexish, {"id": NGINX_ID, "repoTags": [f"{hexish}:latest", "other:1"], "size": MB})
    httpx_mock.add_response(url=IMAGES, method="GET", json=page([]))
    proposal = await call_tool(ops_mcp, "remove_image", image_id=hexish)
    assert proposal["image"]["removes"] == "tag" and "the image stays under other:1" in proposal["warning"]


@pytest.mark.asyncio
async def test_forced_removal_of_a_used_image_says_what_that_means(ops_mcp: Any, httpx_mock: Any) -> None:
    inspect_answer(httpx_mock, NGINX_ID)
    httpx_mock.add_response(url=IMAGES, method="GET", json=page([IN_USE]))
    proposal = await call_tool(ops_mcp, "remove_image", image_id=NGINX_ID, force=True)
    assert "force=true removes it anyway" in proposal["warning"]


@pytest.mark.asyncio
async def test_remove_image_that_does_not_exist_proposes_nothing(ops_mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/images/ghost", method="GET", status_code=404, json={"detail": "image not found"})
    error = await call_tool_error(ops_mcp, "remove_image", image_id="ghost")
    assert error.startswith("remove_image failed: GET /api/agents/0/images/ghost failed: HTTP 404: image not found.")
    assert len(get_token_store()) == 0 and audit_entries() == []
    assert methods(httpx_mock) == ["GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("force", "sent"), [(False, "false"), (True, "true")])
async def test_confirmed_remove_sends_force_as_a_query_parameter(ops_mcp: Any, httpx_mock: Any, force: bool, sent: str) -> None:
    """Regression: ``force`` went into a JSON body, which ``DELETE .../images/{imageId}`` does not read."""
    inspect_answer(httpx_mock, "nginx:latest")
    httpx_mock.add_response(url=IMAGES, method="GET", json=page([]))
    httpx_mock.add_response(method="DELETE", json={"success": True, "data": {"message": "Image removed successfully"}})
    proposal = await call_tool(ops_mcp, "remove_image", image_id="nginx:latest", force=force)
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])

    delete = httpx_mock.get_requests()[-1]
    assert delete.method == "DELETE"
    assert delete.url.raw_path == f"/api/agents/0/images/nginx%3Alatest?force={sent}".encode()
    assert delete.content == b""
    assert audit_entries("operation_proposed")[0]["request"].startswith("DELETE /api/agents/0/images/nginx%3Alatest?force=")


@pytest.mark.asyncio
async def test_remove_image_in_none_mode_is_one_request(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(method="DELETE", json={"success": True, "data": {"message": "Image removed successfully"}})
    result = await call_tool(mcp, "remove_image", image_id="nginx:latest")
    assert result["success"] is True
    assert methods(httpx_mock) == ["DELETE"]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_result"]


@pytest.mark.asyncio
async def test_remove_image_asks_the_user_with_tags_and_users(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "elicit")
    inspect_answer(httpx_mock, NGINX_ID)
    httpx_mock.add_response(url=IMAGES, method="GET", json=page([IN_USE]))
    user = User("cancel")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = (await session.call_tool("remove_image", {"image_id": NGINX_ID})).data
    assert result["status"] == "cancelled" and result["executed"] is False
    assert "nginx:1.27, nginx:latest" in user.messages[0] and "project web" in user.messages[0]
    assert "DELETE" not in methods(httpx_mock)
