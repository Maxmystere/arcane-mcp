"""Phase 3 acceptance: the session that failed in 1.0, replayed against a ~40-project Arcane.

What went wrong then: the agent needed the project UUIDs of ``radarr`` and
``sync-in`` to pull and redeploy them.  ``list_projects`` returned 86 KB of
unprojected records that its client spilled to a file, the project tools took
UUIDs only, and nothing resolved a name.

Here Arcane is a small fake with 40 full-size project records generated from
the v3.1.1 ``Project`` schema (:mod:`tests.payloads`) and the list filters the
resolver relies on (``name`` exact, ``search`` substring, ``label``, paging).
The scenario:

* ``find_project("radarr")`` — one tool call, the UUID, under 2 KB;
* ``list_projects()`` with defaults — all 40, compact, inside the budget;
* "update radarr" by **name**: ``update_project_images("radarr")`` → one
  confirmation → pull, redeploy and poll on radarr's UUID;
* the same by name with the plain action tools (``pull_project_images``,
  ``redeploy_project``).

No live Arcane was available, so this is the mocked half of the brief's
acceptance step only.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP

from arcane_mcp import budget
from tests import payloads
from tests.conftest import PROJECT_ID, call_tool, call_tool_error
from tests.spec_utils import load_spec
from tests.test_tools.test_update_project_images import NEW_DIGEST, OLD_DIGEST, FakeArcane

NAMES = [
    "adguard", "authelia", "bazarr", "caddy", "changedetection", "code-server", "dozzle", "duplicati", "gitea", "grafana",
    "home-assistant", "homepage", "immich", "influxdb", "jellyfin", "jellyseerr", "lidarr", "loki", "mealie", "mosquitto",
    "nextcloud", "node-red", "ntfy", "overseerr", "paperless-ngx", "pihole", "plex", "portainer-agent", "postgres", "prometheus",
    "prowlarr", "qbittorrent", "radarr", "radarr-4k", "readarr", "sonarr", "sync-in", "traefik", "uptime-kuma", "vaultwarden",
]  # fmt: skip
SYNC_IN_ID = "9d2c7a10-55aa-4e0b-8c1d-3f6b7e9a0c42"


def _project_id(index: int, name: str) -> str:
    if name == "radarr":
        return PROJECT_ID
    if name == "sync-in":
        return SYNC_IN_ID
    return f"{index:08x}-1b2c-4d3e-8f90-{index * 7919:012x}"


def build_projects() -> list[dict[str, Any]]:
    """40 ``Project`` records with every field of the schema, named like a real homelab."""
    records = payloads.records(load_spec(), "GET", "/agents/{id}/projects", len(NAMES))
    for index, (record, name) in enumerate(zip(records, NAMES, strict=True)):
        record.update(
            id=_project_id(index, name),
            name=name,
            dirName=name,
            path=f"/opt/stacks/{name}",
            status="running" if index % 9 else "stopped",
            serviceCount=1 + index % 3,
            runningCount=1 + index % 3 if index % 9 else 0,
            isArchived=False,
            isDiscovered=False,
        )
        record.pop("composeName", None)
        info = record.setdefault("updateInfo", {})
        info["hasUpdate"] = name in ("radarr", "sync-in", "jellyfin")
        info["status"] = "has_update" if info["hasUpdate"] else "up_to_date"
    return records


class ProjectsArcane:
    """``GET /projects`` with Arcane's filters over the fixture; one project's sub-routes go to ``FakeArcane``."""

    def __init__(self, projects: list[dict[str, Any]], radarr: FakeArcane | None = None) -> None:
        self.projects = projects
        self.radarr = radarr or FakeArcane()
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/agents/0/projects" and request.method == "GET":
            return self._list(request)
        if path.startswith(f"/api/agents/0/projects/{PROJECT_ID}"):
            return self.radarr(request)
        if path.startswith(f"/api/agents/0/projects/{SYNC_IN_ID}/deploy") and request.method == "POST":
            return httpx.Response(200, content=b'{"log": "sync-in done"}\n{"done": true}\n')
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    def _list(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        rows = self.projects
        if "name" in params:  # exact and case-sensitive, comma-separated (docs/api-notes.md §5.1)
            wanted = set(params["name"].split(","))
            rows = [row for row in rows if row["name"] in wanted]
        if "search" in params:
            needle = params["search"].lower()
            rows = [row for row in rows if any(needle in str(row.get(key, "")).lower() for key in ("name", "dirName", "path", "status"))]
        if "updates" in params:
            rows = [row for row in rows if row["updateInfo"]["status"] == params["updates"]]
        if "label" in params:
            rows = []  # no container in the fixture carries the asked-for compose label
        return payloads.list_answer(rows, request)

    def project_paths(self) -> list[str]:
        return [f"{r.method} {r.url.path.removeprefix('/api/agents/0')}" for r in self.requests]


@pytest.fixture
def projects() -> list[dict[str, Any]]:
    return build_projects()


@pytest.fixture
def arcane(projects: list[dict[str, Any]], httpx_mock: Any) -> ProjectsArcane:
    fake = ProjectsArcane(projects)
    httpx_mock.add_callback(fake, is_reusable=True)
    return fake


def chars(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def test_the_fixture_is_as_heavy_as_the_real_thing(projects: list[dict[str, Any]]) -> None:
    """The brief measured 86 KB for the real list; the generated one must not be lighter."""
    assert len(projects) == 40
    spec_fields = set(load_spec().schema("Project")["properties"]) - {"$schema"}
    assert len(spec_fields) >= 40
    assert all(len(set(project) & spec_fields) >= 0.9 * len(spec_fields) for project in projects)
    assert chars(projects) > 86_000
    assert {"radarr", "sync-in", "radarr-4k"} <= {project["name"] for project in projects}


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "project_id"), [("radarr", PROJECT_ID), ("sync-in", SYNC_IN_ID), ("Radarr", PROJECT_ID)])
async def test_name_to_uuid_in_one_small_call(full_mcp: FastMCP, arcane: ProjectsArcane, name: str, project_id: str) -> None:
    result = await call_tool(full_mcp, "find_project", name=name)
    exact = [match for match in result["matches"] if match["match"] == "exact"]
    assert [match["id"] for match in exact] == [project_id]
    assert exact[0]["name"] == name.lower()
    assert chars(result) < 2000, chars(result)
    # One tool call; the lookups behind it are list requests only, never the whole list.
    assert 1 <= len(arcane.requests) <= 3
    assert all(request.url.path == "/api/agents/0/projects" and set(request.url.params) & {"name", "search"} for request in arcane.requests)


@pytest.mark.asyncio
async def test_radarr_does_not_match_radarr_4k_by_accident(full_mcp: FastMCP, arcane: ProjectsArcane) -> None:
    """``radarr`` is a substring of ``radarr-4k``: the exact name wins and the other is only listed as related."""
    result = await call_tool(full_mcp, "find_project", name="radarr")
    assert {match["name"]: match["match"] for match in result["matches"]} == {"radarr": "exact", "radarr-4k": "search"}


@pytest.mark.asyncio
async def test_a_compose_style_name_is_suggested_never_guessed(full_mcp: FastMCP, arcane: ProjectsArcane) -> None:
    """``ar-sync-in`` (what the agent saw on a network name) is no project: suggest ``sync-in``, choose nothing."""
    result = await call_tool(full_mcp, "find_project", name="ar-sync-in")
    assert result["count"] == 0 and result["matches"] == []
    assert "sync-in" in [row["name"] for row in result["suggestions"]]
    assert chars(result) < 2000

    refused = await call_tool_error(full_mcp, "pull_project_images", project="ar-sync-in")
    assert "No project matches 'ar-sync-in'" in refused and "Candidates: sync-in (id " in refused
    assert not [request for request in arcane.requests if request.method != "GET"]


@pytest.mark.asyncio
async def test_default_project_list_is_complete_and_inside_the_budget(
    full_mcp: FastMCP, arcane: ProjectsArcane, projects: list[dict[str, Any]]
) -> None:
    result = await call_tool(full_mcp, "list_projects")
    assert (result["total"], result["returned"], result["has_more"]) == (40, 40, False)
    assert "truncated" not in result
    assert [item["name"] for item in result["items"]] == NAMES
    assert all(item["id"] == project["id"] for item, project in zip(result["items"], projects, strict=True))
    size = chars(result)
    assert size <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert size < 8000, size  # measured: about 6,600 characters for what used to be 86 KB and more
    assert chars(projects) > 10 * size
    assert len(arcane.requests) == 1


@pytest.mark.asyncio
async def test_projects_with_updates_names_the_three_outdated_projects(full_mcp: FastMCP, arcane: ProjectsArcane) -> None:
    result = await call_tool(full_mcp, "projects_with_updates")
    assert sorted(item["name"] for item in result["items"]) == ["jellyfin", "radarr", "sync-in"]
    assert chars(result) < 2000


@pytest.mark.asyncio
async def test_update_radarr_by_name_end_to_end(full_mcp: FastMCP, arcane: ProjectsArcane) -> None:
    """The agent flow: "radarr" -> update_project_images -> one confirmation -> pulled, redeployed, verified."""
    proposal = await call_tool(full_mcp, "update_project_images", project="radarr")
    assert proposal["project_name"] == "radarr" and proposal["target"] == PROJECT_ID
    assert proposal["target"] == PROJECT_ID
    assert not [request for request in arcane.requests if request.method != "GET"], "nothing may change before the confirmation"
    assert chars(proposal) < 3000

    result = await call_tool(full_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result["success"] is True, result
    assert result["final_status"] == "running" and result["timed_out"] is False
    (service,) = result["services"]
    assert service["service"] == "radarr"
    # Short digests, like the short IDs elsewhere: enough to see that the image changed.
    assert (service["before"]["digest"], service["after"]["digest"]) == (OLD_DIGEST[:19], NEW_DIGEST[:19])
    assert (service["before"]["version"], service["after"]["version"]) == ("6.0.4", "6.1.0")
    assert chars(result) < 4000

    # Everything that changed something went to radarr's UUID, pull before redeploy, and nothing else was touched.
    writes = [(request.url.path, request.url.params.get("action")) for request in arcane.requests if request.method != "GET"]
    assert writes == [
        (f"/api/agents/0/projects/{PROJECT_ID}/deploy", "pull"),
        (f"/api/agents/0/projects/{PROJECT_ID}/deploy", "redeploy"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "project_id"), [("radarr", PROJECT_ID), ("sync-in", SYNC_IN_ID)])
@pytest.mark.parametrize(("tool_name", "action"), [("pull_project_images", "pull"), ("redeploy_project", "redeploy")])
async def test_the_plain_action_tools_take_the_name_too(
    full_mcp: FastMCP, arcane: ProjectsArcane, tool_name: str, action: str, name: str, project_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the failed session tried: pull and redeploy `radarr` and `sync-in` — by name, without a UUID in sight."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")  # redeploy_project is gated; the client approves (the Hermes setup)
    result = await call_tool(full_mcp, tool_name, project=name)
    assert result["success"] is True
    writes = [(request.url.path, request.url.params.get("action")) for request in arcane.requests if request.method != "GET"]
    assert writes == [(f"/api/agents/0/projects/{project_id}/deploy", action)]
