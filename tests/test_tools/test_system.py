"""Tests for system tools."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
from fastmcp import Client
from pydantic import ValidationError

from arcane_mcp.safety import get_token_store
from tests.conftest import audit_entries, build_full_server, call_tool, call_tool_error, register_operations
from tests.spec_utils import load_spec
from tests.test_confirmation import User

BASE = "http://localhost:3552/api/agents/0"


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


@pytest.mark.asyncio
async def test_get_docker_info(mcp: Any, httpx_mock: Any) -> None:
    """get_docker_info reads the /system/docker/info endpoint."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/system/docker/info",
        method="GET",
        json={"containers": 5, "images": 10},
    )
    result = await call_tool(mcp, "get_docker_info")
    assert result["containers"] == 5


@pytest.mark.asyncio
async def test_get_docker_version(mcp: Any, httpx_mock: Any) -> None:
    """get_docker_version returns version info."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/version",
        method="GET",
        json={"version": "24.0.7"},
    )
    result = await call_tool(mcp, "get_docker_version")
    assert result["version"] == "24.0.7"


# ── health (HEAD only in v3) ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_system_health_uses_head(mcp: Any, httpx_mock: Any) -> None:
    """v3 serves HEAD /system/health only; the status code is the whole answer."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/system/health",
        method="HEAD",
        status_code=200,
        headers={"X-Request-Id": "req-1"},
    )
    result = await call_tool(mcp, "get_system_health")

    assert result["status"] == 200
    assert result["healthy"] is True
    assert result["headers"]["x-request-id"] == "req-1"

    request = httpx_mock.get_requests()[0]
    assert request.method == "HEAD"
    assert request.url.path == "/api/agents/0/system/health"


@pytest.mark.asyncio
async def test_get_system_health_reports_unhealthy_status(mcp: Any, httpx_mock: Any) -> None:
    """A 5xx from HEAD is an unhealthy result, not an error envelope."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/system/health",
        method="HEAD",
        status_code=503,
    )
    result = await call_tool(mcp, "get_system_health")

    assert result["status"] == 503
    assert result["healthy"] is False
    assert "error" not in result


# ── prune ──────────────────────────────────────────────────────────────

GB = 1024**3
PAGE = {"hasNextPage": False}


def page(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"success": True, "data": rows, "pagination": {"totalItems": len(rows), **PAGE}}


def arcane_state(httpx_mock: Any, *, df_status: int = 200) -> None:
    """A host with things to prune: 2 stopped containers, 3 unused images (1 tagged), 2 unused volumes, 2 unused networks.

    Answers the preview's GETs by path and filter; anything else (a list
    without the expected filter) gets no answer and fails the test.
    """
    usage = {"stoppedContainersBytes": 4096, "unusedImagesBytes": 3 * GB, "unusedVolumesBytes": 5 * GB, "buildCacheBytes": GB}
    containers = [
        {"id": "a" * 64, "names": ["/old-job"], "image": "busybox", "state": "exited", "status": "Exited (0) 3 days ago"},
        {"id": "b" * 64, "names": ["/never-started"], "image": "nginx", "state": "created", "status": "Created"},
    ]
    images = [
        {"id": "sha256:" + "1" * 64, "repoTags": [], "size": 100_000_000, "inUse": False},
        {"id": "sha256:" + "2" * 64, "repoTags": ["nginx:1.25"], "size": 200_000_000, "inUse": False},
        {"id": "sha256:" + "3" * 64, "repoTags": ["<none>:<none>"], "size": 50_000_000, "inUse": False},
    ]
    anonymous = {"name": "f" * 64, "driver": "local", "size": GB}
    volumes = [{"name": "pgdata", "driver": "local", "size": 4 * GB}, anonymous]
    networks = [
        {"id": "c" * 64, "name": "old_default", "driver": "bridge", "isDefault": False},
        {"id": "d" * 64, "name": "host", "driver": "host", "isDefault": True},
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        resource = request.url.path.removeprefix("/api/agents/0/")
        filters = {key: value for key, value in request.url.params.items() if key not in ("start", "limit")}
        if resource == "system/df":
            return httpx.Response(df_status, json={"success": True, "data": usage} if df_status == 200 else {"detail": "docker df failed"})
        if resource == "containers" and filters == {"status": "exited,created,dead", "includeInternal": "true", "includeHidden": "true"}:
            return httpx.Response(200, json=page(containers))
        if resource == "images" and filters == {"inUse": "false"}:
            return httpx.Response(200, json=page(images))
        if resource == "volumes" and filters == {"inUse": "false"}:
            return httpx.Response(200, json=page(volumes))
        if resource == "volumes" and filters == {"inUse": "false", "label": "com.docker.volume.anonymous"}:
            return httpx.Response(200, json=page([anonymous]))
        if resource == "networks" and filters == {"inUse": "false"}:
            return httpx.Response(200, json=page(networks))
        return httpx.Response(418, json={"detail": f"unexpected preview request {request.method} {request.url}"})

    httpx_mock.add_callback(answer, method="GET", is_reusable=True)


def sent(httpx_mock: Any) -> list[tuple[str, str]]:
    return [(request.method, request.url.path.removeprefix("/api/agents/0")) for request in httpx_mock.get_requests()]


@pytest.mark.asyncio
async def test_prune_system_dry_run_lists_what_would_be_removed(mcp: Any, httpx_mock: Any) -> None:
    """Review finding 11: the dry run used to return a canned warning and preview nothing."""
    arcane_state(httpx_mock)
    result = await call_tool(mcp, "prune_system")

    assert result["dry_run"] is True
    assert result["action"] == "prune_system" and result["target"] == "system:0"
    assert "confirmation_token" not in result
    would = result["would_remove"]
    assert set(would) == {"containers", "images", "networks"}  # the defaults: no volumes, no build cache

    assert would["containers"]["mode"] == "stopped"
    assert would["containers"]["count"] == 2
    assert would["containers"]["reclaimable_bytes"] == 4096
    assert would["containers"]["items"][0] == {
        "id": "a" * 12,
        "name": "old-job",
        "image": "busybox",
        "state": "exited",
        "status": "Exited (0) 3 days ago",
    }
    # Default image mode is dangling: the tagged unused image stays.
    assert would["images"]["mode"] == "dangling"
    assert would["images"]["count"] == 2
    assert [item["id"] for item in would["images"]["items"]] == ["1" * 12, "3" * 12]
    assert would["images"]["reclaimable_bytes"] == 150_000_000
    # Docker's predefined networks are never pruned.
    # A minimum: the networks (images, volumes) of the two stopped containers go in the same run.
    assert would["networks"] == {
        "mode": "unused",
        "count": 1,
        "count_is_minimum": True,
        "items": [{"id": "c" * 12, "name": "old_default", "driver": "bridge"}],
        "summary": "1+ (old_default)",
    }
    assert would["images"]["count_is_minimum"] is True and "count_is_minimum" not in would["containers"]
    assert any("removes the stopped containers first" in note for note in result["notes"])
    assert result["reclaimable_bytes"] == 4096 + 150_000_000
    assert any("Estimate" in note for note in result["notes"])
    assert "dry_run=false" in result["next_step"]

    assert {method for method, _ in sent(httpx_mock)} == {"GET"}
    assert audit_entries() == []  # a dry run changes nothing and is not audited


@pytest.mark.asyncio
async def test_prune_system_dry_run_with_everything_selected(mcp: Any, httpx_mock: Any) -> None:
    arcane_state(httpx_mock)
    result = await call_tool(mcp, "prune_system", images="all", volumes="all", build_cache="unused")
    would = result["would_remove"]

    assert would["images"]["count"] == 3 and would["images"]["reclaimable_bytes"] == 3 * GB
    assert would["images"]["items"][1] == {"id": "2" * 12, "tags": ["nginx:1.25"], "size": 200_000_000}
    assert would["volumes"]["mode"] == "all" and would["volumes"]["count"] == 2
    assert would["volumes"]["reclaimable_bytes"] == 5 * GB
    assert would["volumes"]["items"][0] == {"name": "pgdata", "driver": "local", "size": 4 * GB}
    # No list endpoint for the build cache: the preview says so instead of pretending.
    assert would["build_cache"]["reclaimable_bytes"] == GB
    assert "no list" in would["build_cache"]["note"]
    assert "items" not in would["build_cache"]
    assert result["reclaimable_bytes"] == 4096 + 3 * GB + 5 * GB + GB
    assert result["reclaimable"] == "9.0 GB"


@pytest.mark.asyncio
async def test_prune_system_anonymous_volumes_are_filtered_by_dockers_label(mcp: Any, httpx_mock: Any) -> None:
    arcane_state(httpx_mock)
    result = await call_tool(mcp, "prune_system", containers=False, images="none", networks=False, volumes="anonymous")

    assert set(result["would_remove"]) == {"volumes"}
    assert result["would_remove"]["volumes"]["count"] == 1
    assert result["would_remove"]["volumes"]["reclaimable_bytes"] == GB
    volumes_request = next(request for request in httpx_mock.get_requests() if request.url.path.endswith("/volumes"))
    assert volumes_request.url.params["label"] == "com.docker.volume.anonymous"
    assert volumes_request.url.params["inUse"] == "false"


@pytest.mark.asyncio
async def test_prune_system_preview_survives_a_failing_disk_usage_call(mcp: Any, httpx_mock: Any) -> None:
    """Sizes are optional; the lists are the preview."""
    arcane_state(httpx_mock, df_status=500)
    result = await call_tool(mcp, "prune_system", images="all")

    assert result["would_remove"]["containers"]["count"] == 2
    assert "reclaimable_bytes" not in result["would_remove"]["containers"]
    assert "reclaimable_bytes" not in result["would_remove"]["images"]
    assert any(note.startswith("Sizes are incomplete") for note in result["notes"])


@pytest.mark.asyncio
async def test_prune_system_preview_fails_loudly_when_a_list_cannot_be_read(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/system/df", method="GET", json={"success": True, "data": {}})
    httpx_mock.add_response(method="GET", status_code=500, json={"detail": "docker daemon unreachable"})
    text = await call_tool_error(mcp, "prune_system")
    assert "prune_system failed: GET /api/agents/0/containers failed: HTTP 500" in text


@pytest.mark.asyncio
async def test_prune_system_preview_stays_small_on_a_big_host(mcp: Any, httpx_mock: Any) -> None:
    """600 stopped containers: 10 are shown, 500 are counted and the count says it is a minimum."""

    def containers(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"])
        size = min(int(request.url.params["limit"]), 600 - start)
        rows = [
            {"id": f"{n:064x}", "names": [f"/job-{n}"], "image": "busybox", "state": "exited", "status": "x" * 80}
            for n in range(start, start + size)
        ]
        return httpx.Response(
            200, json={"success": True, "data": rows, "pagination": {"totalItems": 600, "hasNextPage": start + size < 600}}
        )

    httpx_mock.add_response(url=f"{BASE}/system/df", method="GET", json={"success": True, "data": {"stoppedContainersBytes": 1}})
    httpx_mock.add_callback(containers, method="GET", is_reusable=True)
    result = await call_tool(mcp, "prune_system", images="none", networks=False)

    entry = result["would_remove"]["containers"]
    assert entry["count"] == 500 and entry["count_is_minimum"] is True
    assert len(entry["items"]) == 10 and entry["items_omitted"] == 490
    assert entry["summary"].startswith("500+ (job-0, job-1, job-2, ...)")
    assert len(json.dumps(result)) < 3000
    assert "truncated" not in result


@pytest.mark.asyncio
async def test_prune_system_with_nothing_selected_is_refused(mcp: Any, httpx_mock: Any) -> None:
    text = await call_tool_error(mcp, "prune_system", containers=False, images="none", networks=False, dry_run=False)
    assert "Nothing is selected to prune" in text
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == 0


@pytest.mark.asyncio
async def test_prune_system_rejects_the_old_boolean_for_images(mcp: Any, httpx_mock: Any) -> None:
    """Breaking: ``images`` / ``volumes`` / ``build_cache`` are modes now, so "true" can no longer mean "all unused"."""
    with pytest.raises(ValidationError, match="images"):
        await call_tool(mcp, "prune_system", images=True, dry_run=False)
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == 0


@pytest.mark.asyncio
async def test_prune_system_proposal_carries_the_preview_and_sends_no_change(mcp: Any, httpx_mock: Any) -> None:
    arcane_state(httpx_mock)
    result = await call_tool(mcp, "prune_system", dry_run=False)

    assert result["action"] == "prune_system"
    assert result["target"] == "system:0"
    assert result["classification"] == "destructive"
    assert result["confirmation_token"]
    assert "containers (stopped), images (dangling), networks (unused)" in result["warning"]
    assert result["would_remove"] == {
        "containers": "2 (old-job, never-started), about 4.0 KB",
        "images": "2+ (111111111111, 333333333333), about 143.1 MB",
        "networks": "1+ (old_default)",
    }
    assert "removes the stopped containers first" in result["warning"]
    assert {method for method, _ in sent(httpx_mock)} == {"GET"}


def cascade_state(httpx_mock: Any) -> None:
    """One exited database container that still holds its named data volume; nothing is unused yet."""
    stopped = {
        "id": "a" * 64,
        "names": ["/db-stopped"],
        "image": "postgres:16",
        "state": "exited",
        "status": "Exited (0) 2 hours ago",
        "mounts": [
            {"type": "volume", "name": "pgdata", "destination": "/var/lib/postgresql/data"},
            {"type": "volume", "name": "e" * 64, "destination": "/tmp/cache"},
            {"type": "bind", "source": "/srv/conf", "destination": "/conf"},
        ],
    }

    def answer(request: httpx.Request) -> httpx.Response:
        resource = request.url.path.removeprefix("/api/agents/0/")
        if resource == "system/df":
            return httpx.Response(200, json={"success": True, "data": {"stoppedContainersBytes": 10, "unusedVolumesBytes": 0}})
        return httpx.Response(200, json=page([stopped] if resource == "containers" else []))

    httpx_mock.add_callback(answer, method="GET", is_reusable=True)


@pytest.mark.asyncio
async def test_prune_system_names_the_volumes_that_go_with_the_stopped_containers(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: the approver was told "volumes: 0, about 0 B" while the run deleted a stopped database's data volume.

    Arcane prunes containers first and plans volumes afterwards
    (``prune/service.go`` ``runSystemPrune``), so a volume that only a stopped
    container holds is unused by then.  The preview counted ``inUse=false``
    volumes only and the confirmation did not mention the cascade.
    """
    cascade_state(httpx_mock)

    # token mode: the proposal
    proposal = await call_tool(build_full_server(), "prune_system", volumes="all", images="all", dry_run=False)
    assert proposal["would_remove"]["volumes"] == (
        "0+, about 0 B; plus the volumes of the stopped containers unless another container uses them: pgdata, " + "e" * 64
    )
    assert proposal["would_remove"]["images"] == "0+" and proposal["would_remove"]["networks"] == "0+"
    assert "removes the stopped containers first" in proposal["warning"]
    assert "includes the named data volumes of stopped containers" in proposal["warning"]

    # elicit mode: the text the user reads
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "elicit")
    user = User("no")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        await session.call_tool("prune_system", {"volumes": "all", "images": "all", "dry_run": False})
    (message,) = user.messages
    assert "pgdata" in message and "removes the stopped containers first" in message and '"volumes":"0+' in message

    # the dry run: the names, and only the anonymous one in anonymous mode
    dry = await call_tool(build_full_server(), "prune_system", volumes="anonymous")
    volumes = dry["would_remove"]["volumes"]
    assert volumes["count"] == 0 and volumes["count_is_minimum"] is True
    assert volumes["also_removed_with_their_containers"] == ["e" * 64]
    assert {request.method for request in httpx_mock.get_requests()} == {"GET"}


@pytest.mark.asyncio
async def test_prune_system_without_stopped_containers_gives_exact_counts(mcp: Any, httpx_mock: Any) -> None:
    arcane_state(httpx_mock)
    result = await call_tool(mcp, "prune_system", containers=False)
    assert (
        "count_is_minimum" not in result["would_remove"]["networks"] and result["would_remove"]["networks"]["summary"] == "1 (old_default)"
    )
    assert not any("stopped containers first" in note for note in result["notes"])


@pytest.mark.asyncio
async def test_prune_system_confirmed_sends_mode_objects(ops_mcp: Any, httpx_mock: Any) -> None:
    """The body is the spec's ``PruneAllRequest``: mode objects, and only the selected categories.

    Before: five booleans (``"images": true`` — which the Go decoder reads as
    "all unused images", if Huma lets it through at all).
    """
    arcane_state(httpx_mock)
    httpx_mock.add_response(
        url=f"{BASE}/system/prune", method="POST", json={"success": True, "data": {"success": True, "activityId": "act-1"}}
    )
    proposal = await call_tool(ops_mcp, "prune_system", dry_run=False)
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])

    assert result["started"] is True and result["activityId"] == "act-1" and "background" in result["note"]
    assert "success" not in result  # Arcane says so before anything is removed
    request = httpx_mock.get_requests()[-1]
    assert (request.method, request.url.path) == ("POST", "/api/agents/0/system/prune")
    assert json.loads(request.content) == {
        "containers": {"mode": "stopped"},
        "images": {"mode": "dangling"},
        "networks": {"mode": "unused"},
    }
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_approved", "operation_result"]


@pytest.mark.asyncio
async def test_prune_system_with_every_category(ops_mcp: Any, httpx_mock: Any) -> None:
    arcane_state(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/system/prune", method="POST", json={"success": True, "data": {"success": True}})
    proposal = await call_tool(ops_mcp, "prune_system", dry_run=False, images="all", volumes="all", build_cache="all")
    assert "volumes (all)" in proposal["warning"]
    assert proposal["would_remove"]["volumes"].startswith("2+ (pgdata, ")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])

    assert json.loads(httpx_mock.get_requests()[-1].content) == {
        "containers": {"mode": "stopped"},
        "images": {"mode": "all"},
        "volumes": {"mode": "all"},
        "networks": {"mode": "unused"},
        "buildCache": {"mode": "all"},
    }


def test_prune_modes_are_the_ones_arcane_knows() -> None:
    """``PruneAllRequest`` modes are plain strings in the spec; the allowed values are constants in ``types/system.go:370-386``."""
    spec = load_spec()
    body = spec.request_body_schema("POST", "/api/agents/{id}/system/prune")
    assert body is not None
    assert {"containers", "images", "volumes", "networks", "buildCache"} <= set(body["properties"])
    for name in ("containers", "images", "volumes", "networks", "buildCache"):
        options = spec.resolve_ref(body["properties"][name])
        assert options["type"] == "object" and options["required"] == ["mode"], name
    assert spec.has_route("GET", "/api/agents/0/system/df")
    for path, param in (
        ("containers", "status"),
        ("containers", "includeHidden"),
        ("images", "inUse"),
        ("volumes", "label"),
        ("networks", "inUse"),
    ):
        assert spec.accepts_query_param("GET", f"/api/agents/{{id}}/{path}", param), (path, param)


@pytest.mark.asyncio
async def test_prune_system_in_none_mode_runs_at_once_without_a_preview(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody reads a preview when the client does the approving: one request, audited."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(
        url=f"{BASE}/system/prune", method="POST", json={"success": True, "data": {"success": True, "activityId": "act-1"}}
    )
    result = await call_tool(mcp, "prune_system", dry_run=False)

    assert result["activityId"] == "act-1"
    assert sent(httpx_mock) == [("POST", "/system/prune")]
    assert [(entry["event"], entry["mode"]) for entry in audit_entries()] == [("operation_proposed", "none"), ("operation_result", "none")]


@pytest.mark.asyncio
async def test_prune_system_shows_the_user_what_goes(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "elicit")
    arcane_state(httpx_mock)
    user = User("no")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = (await session.call_tool("prune_system", {"dry_run": False, "volumes": "all"})).data

    assert result["status"] == "declined"
    (message,) = user.messages
    assert "volumes (all)" in message
    assert "old-job" in message and "pgdata" in message
    assert {method for method, _ in sent(httpx_mock)} == {"GET"}


# ── upgrade ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_check_system_upgrade(mcp: Any, httpx_mock: Any) -> None:
    """check_system_upgrade reads /system/upgrade/check."""
    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/system/upgrade/check",
        method="GET",
        json={"message": "System can be upgraded", "canUpgrade": True, "error": False},
    )
    result = await call_tool(mcp, "check_system_upgrade")
    assert result["canUpgrade"] is True


@pytest.mark.asyncio
async def test_trigger_upgrade_proposes_job(ops_mcp: Any, httpx_mock: Any) -> None:
    """trigger_upgrade proposes POST /system/upgrade/jobs with the target env."""
    proposal = await call_tool(ops_mcp, "trigger_upgrade")
    assert proposal["action"] == "trigger_upgrade"
    assert proposal["classification"] == "destructive"
    assert httpx_mock.get_requests() == []

    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/system/upgrade/jobs",
        method="POST",
        status_code=202,
        json={"data": {"id": "job-1", "status": "pending"}, "success": True},
    )
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result["data"]["id"] == "job-1"

    request = httpx_mock.get_requests()[0]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/system/upgrade/jobs"
    # The job system is JSON, not a streamed action log.
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"environmentIds": ["0"]}


# ── bulk container actions ─────────────────────────────────────────────


def containers_in(httpx_mock: Any, names: list[str], total: int | None = None, env: str = "0") -> None:
    rows = [{"id": f"{index:064x}", "names": [f"/{name}"], "state": "x"} for index, name in enumerate(names)]
    httpx_mock.add_response(
        url=re.compile(rf"^http://localhost:3552/api/agents/{re.escape(env)}/containers\?"),
        method="GET",
        json={"success": True, "data": rows, "pagination": {"totalItems": total if total is not None else len(rows), "hasNextPage": False}},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "action", "states"),
    [
        ("start_all_containers", "startall", "exited,created"),
        ("start_stopped_containers", "startstopped", "exited"),
        ("stop_all_containers", "stopall", "running"),
    ],
)
async def test_bulk_container_action_uses_query_param(ops_mcp: Any, httpx_mock: Any, tool_name: str, action: str, states: str) -> None:
    """Bulk container actions are POST /system/containers?action=<lowercase>, proposed with a count of what they hit."""
    containers_in(httpx_mock, ["radarr", "sonarr"], total=14)
    proposal = await call_tool(ops_mcp, tool_name)
    assert proposal["action"] == tool_name
    assert proposal["count"] == 14
    assert proposal["containers"] == ["radarr", "sonarr"] and proposal["containers_omitted"] == 12
    assert "Right now that is 14 " in proposal["warning"]
    (preview,) = httpx_mock.get_requests()
    assert preview.method == "GET"
    # The states are the ones Arcane's own selection uses (system/service.go:229-275); hidden containers count too.
    assert dict(preview.url.params) == {"status": states, "includeHidden": "true", "start": "0", "limit": "10"}

    httpx_mock.add_response(
        url="http://localhost:3552/api/agents/0/system/containers",
        method="POST",
        match_params={"action": action},
        json={"success": True},
    )
    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result == {"success": True}

    request = httpx_mock.get_requests()[-1]
    assert request.method == "POST"
    assert request.url.path == "/api/agents/0/system/containers"
    assert request.url.params["action"] == action
    # No body: the action travels in the query string.
    assert request.content == b""


@pytest.mark.asyncio
async def test_stop_all_containers_in_none_mode_is_one_request(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """No preview nobody would read: an emergency stop does not wait for a list."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(method="POST", json={"success": True, "data": {"stopped": ["a"]}})
    result = await call_tool(mcp, "stop_all_containers")
    assert result["data"] == {"stopped": ["a"]}
    assert [request.method for request in httpx_mock.get_requests()] == ["POST"]
    assert audit_entries("operation_result")[-1]["action"] == "stop_all_containers"


# ── path safety (review finding 4) ────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        ("get_docker_info", {}),
        ("get_docker_version", {}),
        ("get_system_health", {}),
        ("check_system_upgrade", {}),
        ("prune_system", {"dry_run": False}),
        ("trigger_upgrade", {}),
        ("start_all_containers", {}),
        ("start_stopped_containers", {}),
        ("stop_all_containers", {}),
    ],
)
@pytest.mark.parametrize("env_id", ["..", ".", "", "%2e%2e"])
async def test_system_tools_reject_dot_and_empty_env_id(
    mcp: Any, httpx_mock: Any, tool_name: str, kwargs: dict[str, Any], env_id: str
) -> None:
    """``env_id`` is a path segment: a dot/empty one is refused — no request, no confirmation token."""
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, tool_name, env_id=env_id, **kwargs)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_id", "raw_path"),
    [
        ("up/up/users", b"/api/agents/up%2Fup%2Fusers/system/docker/info"),
        ("a/b", b"/api/agents/a%2Fb/system/docker/info"),
        ("0?x=1", b"/api/agents/0%3Fx%3D1/system/docker/info"),
    ],
)
async def test_get_docker_info_encodes_hostile_env_id(mcp: Any, httpx_mock: Any, env_id: str, raw_path: bytes) -> None:
    """Before the fix: ``env_id="../../users"`` used to be interpolated raw and normalised out of ``/api/agents``."""
    httpx_mock.add_response(status_code=404, json={"detail": "environment not found"})
    result = await call_tool_error(mcp, "get_docker_info", env_id=env_id)
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path


@pytest.mark.asyncio
async def test_get_system_health_encodes_hostile_env_id(mcp: Any, httpx_mock: Any) -> None:
    """The HEAD health probe goes through the same path builder."""
    httpx_mock.add_response(method="HEAD", status_code=404)
    result = await call_tool(mcp, "get_system_health", env_id="up/x")
    assert result["healthy"] is False
    assert httpx_mock.get_requests()[0].url.raw_path == b"/api/agents/up%2Fx/system/health"


@pytest.mark.asyncio
async def test_stop_all_containers_replays_the_encoded_path(ops_mcp: Any, httpx_mock: Any) -> None:
    """A gated system tool confirms against the encoded path stored in the token."""
    httpx_mock.add_response(method="POST", status_code=404, json={"detail": "environment not found"})
    containers_in(httpx_mock, [], env="up%2Fx")
    proposal = await call_tool(ops_mcp, "stop_all_containers", env_id="up/x")
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == "/api/agents/up%2Fx/system/containers"

    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    preview, request = httpx_mock.get_requests()
    assert preview.url.raw_path.startswith(b"/api/agents/up%2Fx/containers?")
    assert request.method == "POST"
    assert request.url.raw_path == b"/api/agents/up%2Fx/system/containers?action=stopall"
