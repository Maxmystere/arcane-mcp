"""Guard for list tools: one contract, and no tool left that returns an unbounded list.

A *list tool* is a tool whose answer is a collection read from Arcane.  Each of
them must

* take ``limit`` (default 50), ``start`` (default 0) and ``detail`` (default
  false), each with a parameter description in its input schema;
* answer with ``fetch_list``'s envelope — ``total``, ``returned``, ``start``,
  ``limit``, ``has_more``, ``items`` (and ``next_start`` when there is more);
* return compact items unless ``detail=True``;
* keep its description short: the whole schema is sent to the model with every
  request, so guidance belongs in the parameter descriptions.

:data:`LIST_TOOLS` names them.  The classification is not taken on trust:
every registered tool is driven once and each ``GET`` it sends is looked up in
the v3.1.1 spec; a tool that reads a list endpoint must be in
:data:`LIST_TOOLS` or in :data:`OTHER_LIST_READERS` with the reason why its
answer is bounded anyway.  Both tables are strict.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP

from arcane_mcp import budget
from arcane_mcp.listing import DEFAULT_LIMIT
from tests import payloads
from tests.conftest import build_full_server, call_tool, call_tool_any
from tests.spec_utils import ArcaneSpec, load_spec
from tests.test_spec_routes import RESOLVED_PROJECT_ID, TOOL_SCHEMAS, _catch_all, dummy_arguments

#: Every tool that returns a collection, with the spec list route it reads.
LIST_TOOLS: dict[str, str] = {
    "list_projects": "/agents/{id}/projects",
    "list_containers": "/agents/{id}/containers",
    "list_images": "/agents/{id}/images",
    "list_volumes": "/agents/{id}/volumes",
    "list_networks": "/agents/{id}/networks",
    "list_ports": "/agents/{id}/ports",
    "list_events": "/events",
    "get_environment_events": "/events/agent/{environmentId}",
    "list_activities": "/agents/{id}/activities",
    "list_volume_backups": "/agents/{id}/volumes/{volumeName}/backups",
    "get_volume_sizes": "/agents/{id}/volumes/sizes",
    "list_registries": "/registries",
    "list_webhooks": "/agents/{id}/webhooks",
    "list_environments": "/agents",
    "list_all_vulnerabilities": "/agents/{id}/vulnerabilities/all",
    "list_ignored_vulnerabilities": "/agents/{id}/vulnerabilities/ignored",
    "get_image_vulnerabilities": "/agents/{id}/images/{imageId}/vulnerabilities/list",
    "get_updater_history": "/agents/{id}/updater/history",
}

#: Tools that read a list endpoint without being a list tool, and why their answer is bounded.
OTHER_LIST_READERS: dict[str, str] = {
    "find_project": "a lookup: at most resolve.MAX_CANDIDATES compact matches (plus suggestions), with a hint when there are more",
    "projects_with_updates": "a task tool: the first page (at most 100) of compact projects, has_more and a hint to list_projects",
    "get_image_history": "one record per image layer: bounded by the image, and by the response budget",
    "search_images": "Docker Hub search: compact results, at most the 25 the Docker daemon returns for a search",
    "run_updater": "resolve_project's lookup for the project names in `targets` (scope='project'); only the resolved ids are used",
    "prune_images": "a preview: the count, at most 10 compact images and a size; reads at most 500 records",
    "prune_system": "a preview: per category a count, at most 10 compact items and a size; reads at most 500 records",
    "start_all_containers": "a preview for the confirmation: the count and at most 10 container names",
    "start_stopped_containers": "a preview for the confirmation: the count and at most 10 container names",
    "stop_all_containers": "a preview for the confirmation: the count and at most 10 container names",
    "prune_volumes": "a preview: the count, at most 10 volume names with sizes and a total; reads at most 500 records",
    "prune_networks": "a preview: the count and at most 20 compact networks; reads at most 500 records",
    "remove_volume": "a preview for the confirmation: one optional page of 100 containers, only to name the volume's users (at most 10)",
    "restore_volume_backup": "a preview for the confirmation: looks the backup up by id (at most 20 records) and shows that one item",
    "clear_activity_history": "a count: one record with includeTotal, only the total is used",
    "delete_webhook": "a preview for the confirmation: the unpaginated webhook list, of which the one compact item with the id is shown",
}

#: Longest allowed description of a list tool (characters).
MAX_LIST_DESCRIPTION = 300
#: Longest allowed description of one parameter of a list tool.
MAX_PARAMETER_DESCRIPTION = 140

#: Largest average compact item (characters) when every field of the record is filled in (error and versions at once).
MAX_COMPACT_ITEM = 800

ENVELOPE = {"total", "returned", "start", "limit", "has_more", "items"}


def _is_project_lookup(request: httpx.Request, args: dict[str, Any]) -> bool:
    """``resolve_project``'s own requests (``GET .../projects?name=|search=|label=``) are lookups, not the tool's answer."""
    return "project" in args and request.url.path.endswith("/projects") and bool({"name", "search", "label"} & set(request.url.params))


# ── the contract ───────────────────────────────────────────────────────


def test_every_tool_named_list_is_a_list_tool() -> None:
    """A new ``list_*`` tool has to be added to the table (and so to every check below)."""
    named = {name for name in TOOL_SCHEMAS if name.startswith("list_")}
    assert named <= set(LIST_TOOLS), sorted(named - set(LIST_TOOLS))
    assert set(LIST_TOOLS) <= set(TOOL_SCHEMAS), sorted(set(LIST_TOOLS) - set(TOOL_SCHEMAS))
    assert set(OTHER_LIST_READERS) <= set(TOOL_SCHEMAS)
    assert not set(LIST_TOOLS) & set(OTHER_LIST_READERS)


@pytest.mark.parametrize("tool_name", sorted(LIST_TOOLS))
def test_list_tool_has_limit_start_detail(tool_name: str) -> None:
    properties = TOOL_SCHEMAS[tool_name]["properties"]
    required = set(TOOL_SCHEMAS[tool_name].get("required", []))
    expected: dict[str, tuple[str, Any]] = {"limit": ("integer", DEFAULT_LIMIT), "start": ("integer", 0), "detail": ("boolean", False)}
    for name, (kind, default) in expected.items():
        assert name in properties, f"{tool_name} has no `{name}` parameter"
        assert properties[name].get("type") == kind
        assert properties[name].get("default") == default
        assert properties[name].get("description"), f"{tool_name}.{name} has no description"
        assert name not in required
    # `start` stays the name of the paging parameter (it is the API's own name).
    assert "offset" not in properties and "page" not in properties


@pytest.mark.parametrize("tool_name", sorted(LIST_TOOLS))
def test_list_tool_description_is_short_and_parameters_are_described(tool_name: str) -> None:
    """One or two sentences per tool; the filters explain themselves in the schema."""
    full = build_tool_descriptions()[tool_name]
    assert 20 <= len(full) <= MAX_LIST_DESCRIPTION, f"{tool_name}: {len(full)} chars"
    assert "\n\n\n" not in full
    for name, schema in TOOL_SCHEMAS[tool_name]["properties"].items():
        if name == "env_id":
            continue  # the same on every tool
        description = schema.get("description")
        assert description, f"{tool_name}.{name} has no description"
        assert len(description) <= MAX_PARAMETER_DESCRIPTION, f"{tool_name}.{name}: {len(description)} chars"


def build_tool_descriptions() -> dict[str, str]:
    import asyncio

    async def collect() -> dict[str, str]:
        return {tool.name: tool.description or "" for tool in await build_full_server().list_tools()}

    return asyncio.run(collect())


def _rows(spec: ArcaneSpec, tool_name: str, count: int) -> list[Any]:
    return payloads.records(spec, "GET", LIST_TOOLS[tool_name], count)


def _serve(spec: ArcaneSpec, tool_name: str, rows: list[Any]) -> Any:
    """A callback that answers the tool's list route with ``rows`` and anything else like the route guard does."""
    template = LIST_TOOLS[tool_name]

    def answer(request: httpx.Request) -> httpx.Response:
        match = spec.match(request.method, request.url.path)
        if match is not None and match.template == template:
            if tool_name == "get_updater_history":  # not paginated: `limit` only
                return httpx.Response(200, json={"success": True, "data": rows[: int(request.url.params.get("limit", len(rows)))]})
            return payloads.list_answer(rows, request)
        if match is not None and not payloads.is_list_endpoint(spec, request.method, request.url.path):
            return httpx.Response(200, json=payloads.object_answer(spec, request.method, request.url.path))
        return _catch_all(request)

    return answer


def _minimal_arguments(tool_name: str) -> dict[str, Any]:
    """Only the required arguments: the call an agent makes when it knows nothing yet."""
    required = TOOL_SCHEMAS[tool_name].get("required", [])
    dummy = dummy_arguments(tool_name)
    return {name: dummy[name] for name in required}


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("tool_name", sorted(LIST_TOOLS))
async def test_list_tool_returns_the_envelope_and_compact_items(tool_name: str, full_mcp: FastMCP, httpx_mock: Any) -> None:
    spec = load_spec()
    rows = _rows(spec, tool_name, 120)
    httpx_mock.add_callback(_serve(spec, tool_name, rows), is_reusable=True)
    args = _minimal_arguments(tool_name)

    result = await call_tool(full_mcp, tool_name, **args)
    assert ENVELOPE <= set(result), f"{tool_name} result lacks {sorted(ENVELOPE - set(result))}"
    assert "data" not in result and "pagination" not in result
    assert result["start"] == 0 and result["limit"] == DEFAULT_LIMIT
    # 120 exist and at most 50 are asked for: there is more, and the result says where to go on.
    assert result["has_more"] is True
    assert result["returned"] == len(result["items"]) <= DEFAULT_LIMIT
    assert result["next_start"] == result["returned"]
    assert result["total"] in (120, None)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS

    # Compact by default: an item is small, and a fraction of a full-size record.
    compact_size = payloads.size(result["items"]) / max(len(result["items"]), 1)
    full_size = payloads.size(rows[:DEFAULT_LIMIT]) / DEFAULT_LIMIT
    assert compact_size <= MAX_COMPACT_ITEM, f"{tool_name}: compact item {compact_size:.0f} chars"
    if full_size > 1500:
        assert compact_size <= 0.5 * full_size, f"{tool_name}: compact item {compact_size:.0f} chars vs record {full_size:.0f}"


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("tool_name", sorted(LIST_TOOLS))
async def test_list_tool_detail_returns_the_records_of_the_window(
    tool_name: str, full_mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """detail=True hands back Arcane's records (credential fields aside); start/limit select the window."""
    monkeypatch.setenv(budget.ENV_VAR, "0")  # the records themselves are under test, not their size
    spec = load_spec()
    rows = _rows(spec, tool_name, 120)
    httpx_mock.add_callback(_serve(spec, tool_name, rows), is_reusable=True)
    detail = await call_tool(full_mcp, tool_name, **_minimal_arguments(tool_name), detail=True, limit=2, start=3)
    assert (detail["start"], detail["limit"], detail["returned"]) == (3, 2, 2)
    assert detail["has_more"] is True and detail["next_start"] == 5
    for got, sent in zip(detail["items"], rows[3:5], strict=True):
        assert isinstance(got, dict) and got.items() <= sent.items()
        assert len(got) >= len(sent) - 4


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("tool_name", sorted(LIST_TOOLS))
async def test_truncated_list_says_how_many_items_are_missing_and_how_to_page(
    tool_name: str, full_mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hermes requirement: a list cut by the budget carries an explicit note (count omitted, where to continue)."""
    monkeypatch.setenv(budget.ENV_VAR, "1500")
    spec = load_spec()
    httpx_mock.add_callback(_serve(spec, tool_name, _rows(spec, tool_name, 120)), is_reusable=True)
    result = await call_tool(full_mcp, tool_name, **_minimal_arguments(tool_name))
    assert len(json.dumps(result, separators=(",", ":"), ensure_ascii=False)) <= 1500
    assert result["truncated"] is True
    shown = result["returned"]
    assert 1 <= shown == len(result["items"]) < DEFAULT_LIMIT
    assert f"{shown} of {DEFAULT_LIMIT} items shown, {DEFAULT_LIMIT - shown} omitted" in result["hint"]
    assert f"start={shown}" in result["hint"]
    assert result["has_more"] is True and result["next_start"] == shown


# ── classification: nothing else reads a list ──────────────────────────


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("tool_name", sorted(TOOL_SCHEMAS))
async def test_only_list_tools_read_list_endpoints(tool_name: str, full_mcp: FastMCP, httpx_mock: Any) -> None:
    """Drive the tool and look every GET up in the spec: is its answer a list?"""
    spec = load_spec()
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    args = dummy_arguments(tool_name)
    result, _ = await call_tool_any(full_mcp, tool_name, **args)
    if isinstance(result, dict) and result.get("confirmation_token"):
        await call_tool_any(full_mcp, "confirm_operation", token=result["confirmation_token"])

    read: set[str] = set()
    for request in httpx_mock.get_requests():
        if request.method != "GET" or _is_project_lookup(request, args):
            continue
        match = spec.match("GET", request.url.path)
        if match is not None and payloads.is_list_endpoint(spec, "GET", request.url.path):
            read.add(match.template)

    if tool_name in LIST_TOOLS:
        assert LIST_TOOLS[tool_name] in read, f"{tool_name} did not read {LIST_TOOLS[tool_name]} (read: {sorted(read)})"
    elif tool_name in OTHER_LIST_READERS:
        assert read, f"{tool_name} reads no list endpoint any more; remove it from OTHER_LIST_READERS"
    else:
        assert not read, (
            f"{tool_name} reads the list endpoint(s) {sorted(read)} but is not a list tool: give it limit/start/detail "
            "via fetch_list and add it to LIST_TOOLS, or justify it in OTHER_LIST_READERS"
        )
    assert RESOLVED_PROJECT_ID  # (imported so the lookup convention stays next to its user)
