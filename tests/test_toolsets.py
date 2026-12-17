"""Tool sets: which tools a server registers (brief Phase 7, HERMES item 6).

The golden lists below are written out on purpose: a tool that moves into or
out of a set must be a visible change here, not a side effect of an edit to
``safety.TOOLS``.  (The size of each set's definitions has its ceiling in
``tests/test_descriptions.py``.)  Selection is tested twice — as the pure function
(:func:`arcane_mcp.toolsets.resolve`) and on the real server through the
in-memory client: an unselected tool is neither listed nor callable.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from arcane_mcp import safety, toolsets
from arcane_mcp.safety import ConfigurationError, ConfirmMode, ToolClass
from arcane_mcp.toolsets import EXCLUDE_ENV_VAR, INCLUDE_ENV_VAR, READ_ONLY_ENV_VAR, TOOLSET_ENV_VAR
from tests.conftest import audit_entries, build_full_server
from tests.hermes_report import ACTION_TOOLS, HERMES_TOOLS, READ_TOOLS

CORE = set(
    """
    find_project list_projects get_project projects_with_updates get_project_compose
    update_project update_project_images redeploy_project restart_project project_up project_down
    list_containers inspect_container get_container_logs start_container stop_container restart_container
    list_images list_environments get_updater_status get_updater_history
    list_events list_activities get_activity read_audit_log confirm_operation
    """.split()
)

READONLY = set(
    """
    list_activities get_activity list_events get_environment_events
    list_containers inspect_container get_container_counts get_container_logs
    list_environments get_environment
    list_images inspect_image get_image_counts search_images get_image_history get_image_attestations
    get_image_vulnerabilities get_vulnerability_summary check_image_update get_image_update_summary
    list_networks inspect_network get_network_counts get_network_topology
    list_ports
    list_projects find_project projects_with_updates get_project get_project_counts get_project_compose
    get_project_file get_project_runtime
    list_registries get_registry
    get_docker_info get_docker_version get_system_health check_system_upgrade
    get_updater_status get_updater_history
    list_volumes inspect_volume get_volume_counts get_volume_sizes get_volume_usage list_volume_backups
    browse_volume read_volume_file
    get_vulnerability_summary_all list_all_vulnerabilities list_ignored_vulnerabilities get_scanner_status
    list_webhooks
    read_audit_log get_operation_status
    """.split()
)

TOKEN_TOOLS = {"confirm_operation", "get_operation_status"}
FULL_COUNT = 121


def select(mode: ConfirmMode = ConfirmMode.ELICIT, **env: str) -> set[str]:
    """The names :func:`toolsets.resolve` selects for the given variables (short names: toolset, include, exclude, read_only)."""
    variables = {"toolset": TOOLSET_ENV_VAR, "include": INCLUDE_ENV_VAR, "exclude": EXCLUDE_ENV_VAR, "read_only": READ_ONLY_ENV_VAR}
    return set(toolsets.resolve({variables[key]: value for key, value in env.items()}, mode).names)


def refused(mode: ConfirmMode = ConfirmMode.ELICIT, **env: str) -> str:
    with pytest.raises(ConfigurationError) as caught:
        select(mode, **env)
    return str(caught.value)


def start_server(monkeypatch: pytest.MonkeyPatch, confirm: str = "elicit", **env: str) -> FastMCP:
    """The real server (``server.build_server``) as it starts with these variables and no others."""
    from arcane_mcp.server import build_server

    for variable in (TOOLSET_ENV_VAR, INCLUDE_ENV_VAR, EXCLUDE_ENV_VAR, READ_ONLY_ENV_VAR):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, confirm)
    for variable, value in env.items():
        monkeypatch.setenv(variable, value)
    return build_server()


async def listed(server: FastMCP) -> dict[str, Any]:
    async with Client(server) as session:
        return {tool.name: tool for tool in await session.list_tools()}


# ── the three tool sets, from the table ────────────────────────────────


def test_golden_lists_are_what_the_table_says() -> None:
    assert len(CORE) == 26 and len(READONLY) == 56 and len(safety.TOOLS) == FULL_COUNT
    assert toolsets.toolset_members(toolsets.Toolset.CORE) == CORE
    assert toolsets.toolset_members(toolsets.Toolset.READONLY) == READONLY
    assert toolsets.toolset_members(toolsets.Toolset.FULL) == set(safety.TOOLS)
    assert toolsets.toolset_members(toolsets.Toolset.NONE) == set()


def test_readonly_is_the_class_not_a_name_pattern() -> None:
    assert {name for name, spec in safety.TOOLS.items() if spec.cls is ToolClass.READ} == READONLY
    # names that look like reads and are not, and the reverse
    assert {"check_all_image_updates", "test_registry", "scan_image_vulnerabilities"}.isdisjoint(READONLY)
    assert {"find_project", "browse_volume", "projects_with_updates", "search_images"} <= READONLY


def test_core_is_small_and_complete_for_the_daily_workflow() -> None:
    assert CORE <= set(safety.TOOLS)
    # every gated core tool can be confirmed, and the two halves of up / down are both there
    assert "confirm_operation" in CORE and {"project_up", "project_down"} <= CORE
    assert sum(1 for name in CORE if safety.TOOLS[name].cls is ToolClass.READ) == 16


def test_the_default_is_core() -> None:
    assert select() == CORE
    assert select(toolset="") == CORE and select(toolset=" Core ") == CORE


@pytest.mark.parametrize(
    ("toolset", "expected"),
    [("core", CORE), ("readonly", READONLY), ("full", set(safety.TOOLS))],
)
@pytest.mark.asyncio
async def test_each_toolset_registers_exactly_its_tools(
    toolset: str, expected: set[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="arcane_mcp.server"):
        server = start_server(monkeypatch, **{TOOLSET_ENV_VAR: toolset})
    tools = await listed(server)
    assert set(tools) == expected
    assert {tool.name for tool in await server.list_tools()} == expected
    assert safety.registered_tools(server) == expected
    assert f"arcane-mcp: toolset={toolset}: {len(expected)} of {FULL_COUNT} tools; confirmation mode: elicit" in caplog.text
    if toolset == "readonly":
        assert all(tool.annotations.readOnlyHint is True for tool in tools.values())
        assert not any(tool.annotations.destructiveHint for tool in tools.values())


def test_full_is_every_tool_module_registers() -> None:
    import asyncio

    assert {tool.name for tool in asyncio.run(build_full_server().list_tools())} == set(safety.TOOLS)


def test_a_tools_group_is_the_module_that_registers_it() -> None:
    import asyncio

    for tool in asyncio.run(build_full_server().list_tools()):
        assert tool.fn.__module__ == f"arcane_mcp.tools.{safety.TOOLS[tool.name].group}", tool.name


def test_without_tokens_the_token_tools_are_in_no_toolset() -> None:
    assert select(ConfirmMode.NONE) == CORE - {"confirm_operation"}
    assert select(ConfirmMode.NONE, toolset="readonly") == READONLY - {"get_operation_status"}
    assert select(ConfirmMode.NONE, toolset="full") == set(safety.TOOLS) - TOKEN_TOOLS
    assert select(ConfirmMode.NONE, toolset="none", include="operations") == {"read_audit_log"}
    assert select(ConfirmMode.TOKEN) == CORE
    # asked for by name it cannot be served: say so instead of starting without it
    error = refused(ConfirmMode.NONE, include="confirm_operation")
    assert "confirm_operation" in error and "ARCANE_MCP_CONFIRM=none" in error


# ── unselected: not listed, not callable ───────────────────────────────


@pytest.mark.asyncio
async def test_an_unselected_tool_is_neither_listed_nor_callable(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    server = start_server(monkeypatch)  # core
    async with Client(server) as session:
        names = {tool.name for tool in await session.list_tools()}
        assert "remove_volume" not in names and "list_volumes" not in names
        for name, arguments in (("remove_volume", {"name": "data"}), ("list_volumes", {}), ("prune_system", {"dry_run": False})):
            with pytest.raises(ToolError, match="Unknown tool"):
                await session.call_tool(name, arguments)
        # a selected one works
        httpx_mock.add_response(json={"success": True, "data": [], "pagination": {"totalItems": 0, "hasNextPage": False}})
        assert (await session.call_tool("list_images", {})).data["total"] == 0
    assert [request.url.path for request in httpx_mock.get_requests()] == ["/api/agents/0/images"]
    assert audit_entries() == []


def test_serve_only_refuses_unknown_names_and_late_calls() -> None:
    server = FastMCP("limits")
    with pytest.raises(ConfigurationError, match="no_such_tool"):
        safety.serve_only(server, {"list_ports", "no_such_tool"})
    assert safety.served_tools(server) is None

    safety.serve_only(server, {"list_ports"})
    from arcane_mcp.tools import ports, volumes

    ports.register(server)
    volumes.register(server)
    assert safety.registered_tools(server) == {"list_ports"}
    with pytest.raises(RuntimeError, match="before any tool is registered"):
        safety.serve_only(server, {"list_ports", "list_volumes"})


def test_a_server_without_a_limit_registers_everything() -> None:
    from arcane_mcp.tools import ports

    server = FastMCP("no-limit")
    ports.register(server)
    assert safety.served_tools(server) is None and safety.registered_tools(server) == {"list_ports"}


# ── include / exclude / read-only ──────────────────────────────────────


def test_include_adds_names_and_tags() -> None:
    assert select(include="list_volumes, remove_volume") == CORE | {"list_volumes", "remove_volume"}
    volumes = {name for name, spec in safety.TOOLS.items() if spec.group == "volumes"}
    assert len(volumes) == 14 and select(include="volumes") == CORE | volumes
    assert select(toolset="readonly", include="core") == READONLY | CORE
    assert select(toolset="none", include="destructive") == {n for n, spec in safety.TOOLS.items() if spec.cls is ToolClass.DESTRUCTIVE}
    # spaces, empty entries and repeats do not matter
    assert select(include=" list_volumes ,, list_volumes,") == CORE | {"list_volumes"}


def test_exclude_subtracts_last_and_always_wins() -> None:
    assert select(exclude="update_project,project_down") == CORE - {"update_project", "project_down"}
    assert select(include="volumes", exclude="destructive") == {
        name for name in CORE | toolsets.tags()["volumes"] if safety.TOOLS[name].cls is not ToolClass.DESTRUCTIVE
    }
    assert select(include="remove_volume", exclude="remove_volume") == CORE
    assert select(toolset="full", exclude="write,destructive") == READONLY
    assert select(toolset="full", exclude="volumes,images") == {
        name for name, spec in safety.TOOLS.items() if spec.group not in ("volumes", "images")
    }


def test_toolset_none_plus_include_serves_exactly_the_named_tools() -> None:
    assert select(toolset="none", include="list_containers,restart_container") == {"list_containers", "restart_container"}
    assert select(toolset="none", include="list_containers,containers", exclude="write,destructive") == {
        "list_containers",
        "inspect_container",
        "get_container_counts",
        "get_container_logs",
    }


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_read_only_removes_everything_that_is_not_a_read(value: str) -> None:
    assert select(read_only=value) == CORE & READONLY
    assert select(toolset="full", read_only=value) == READONLY
    # ... whatever the other variables say, an explicit name included
    assert select(toolset="full", include="remove_volume,destructive,write", read_only=value) == READONLY
    assert select(toolset="none", include="restart_container,list_ports", read_only=value) == {"list_ports"}
    assert select(ConfirmMode.TOKEN, toolset="full", read_only=value) == READONLY


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_read_only_off(value: str) -> None:
    assert select(read_only=value) == CORE


@pytest.mark.asyncio
async def test_read_only_on_the_real_server(monkeypatch: pytest.MonkeyPatch) -> None:
    server = start_server(monkeypatch, **{TOOLSET_ENV_VAR: "full", INCLUDE_ENV_VAR: "destructive", READ_ONLY_ENV_VAR: "1"})
    tools = await listed(server)
    assert set(tools) == READONLY
    assert all(tool.annotations.readOnlyHint is True for tool in tools.values())
    async with Client(server) as session:
        with pytest.raises(ToolError, match="Unknown tool"):
            await session.call_tool("restart_container", {"container": "web"})


# ── fail closed ────────────────────────────────────────────────────────


def test_unknown_toolset_stops_with_its_name() -> None:
    error = refused(toolset="everything")
    assert error == "ARCANE_MCP_TOOLSET='everything' is not a tool set; use one of: core, readonly, full, none."
    assert "read-only" in refused(toolset="read-only")


def test_unknown_names_stop_with_their_names() -> None:
    error = refused(include="list_volumes,stop_contaner,volume")
    assert error.startswith("ARCANE_MCP_TOOLS_INCLUDE names unknown tools or tags: 'stop_contaner' (did you mean 'stop_container'?), ")
    assert "'volume' (did you mean 'volumes'?)" in error and "list_volumes" not in error.split("Use tool names")[0]
    error = refused(exclude="remove_everything_xyz")
    assert error.startswith("ARCANE_MCP_TOOLS_EXCLUDE names an unknown tool or tag: 'remove_everything_xyz'.")
    # an exclude list with a typo must not start a server that serves the tool it meant
    assert "'remove_volumes'" in refused(toolset="full", exclude="remove_volumes")
    # names are exact: no case folding, no patterns, and "none" is a tool set but not a tag
    for entry in ("List_Volumes", "remove_*", "none", "all"):
        assert repr(entry) in refused(include=entry)


def test_unreadable_read_only_switch_stops() -> None:
    assert refused(read_only="maybe") == "ARCANE_MCP_READ_ONLY='maybe' is not a switch; use 1 or 0."
    assert "ARCANE_MCP_READ_ONLY" in refused(read_only="2")


def test_an_empty_selection_stops() -> None:
    assert "No tool is left to serve (toolset=none: 0 of 121 tools)" in refused(toolset="none")
    assert "No tool is left" in refused(toolset="none", include="restart_container", read_only="1")
    assert "No tool is left" in refused(exclude="core")


def test_token_mode_needs_confirm_operation_for_gated_tools() -> None:
    error = refused(ConfirmMode.TOKEN, exclude="confirm_operation")
    assert "confirm_operation is not among the selected tools" in error and "project_down" in error and "more" in error
    assert "redeploy_project could never run" in refused(ConfirmMode.TOKEN, toolset="none", include="redeploy_project,list_projects")
    # nothing gated selected: nothing to confirm
    assert select(ConfirmMode.TOKEN, toolset="none", include="restart_container,list_projects") == {"restart_container", "list_projects"}
    assert "confirm_operation" in select(ConfirmMode.TOKEN, toolset="none", include="redeploy_project,confirm_operation")
    # elicit: the user is asked; leaving confirm_operation out is how an operator rules out the token fallback
    assert "confirm_operation" not in select(ConfirmMode.ELICIT, exclude="confirm_operation")
    assert select(ConfirmMode.NONE, toolset="none", include="redeploy_project") == {"redeploy_project"}


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({TOOLSET_ENV_VAR: "cor"}, "'cor'"),
        ({INCLUDE_ENV_VAR: "list_volume"}, "'list_volume'"),
        ({EXCLUDE_ENV_VAR: "remove_volumes"}, "'remove_volumes'"),
        ({READ_ONLY_ENV_VAR: "si"}, "'si'"),
        ({TOOLSET_ENV_VAR: "none"}, "No tool is left"),
    ],
)
def test_the_server_does_not_start(env: dict[str, str], named: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ConfigurationError) as caught:
        start_server(monkeypatch, **env)
    assert named in str(caught.value)


def test_importing_the_entrypoint_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """``arcane_mcp.server`` builds its server at import: the process ends there, before any transport is opened."""
    import importlib
    import sys

    monkeypatch.setenv(EXCLUDE_ENV_VAR, "remove_volumes")
    saved = sys.modules.pop("arcane_mcp.server", None)
    try:
        with pytest.raises(ConfigurationError, match="remove_volumes"):
            importlib.import_module("arcane_mcp.server")
    finally:
        sys.modules.pop("arcane_mcp.server", None)
        if saved is not None:
            sys.modules["arcane_mcp.server"] = saved


# ── elicit mode without confirm_operation: no token nobody can redeem ──


@pytest.mark.asyncio
async def test_elicit_without_confirm_operation_fails_closed_for_a_client_that_cannot_be_asked(
    monkeypatch: pytest.MonkeyPatch, httpx_mock: Any
) -> None:
    server = start_server(monkeypatch, **{INCLUDE_ENV_VAR: "delete_event", EXCLUDE_ENV_VAR: "confirm_operation"})
    async with Client(server) as session:  # no elicitation handler
        assert "confirm_operation" not in {tool.name for tool in await session.list_tools()}
        with pytest.raises(ToolError) as caught:
            await session.call_tool("delete_event", {"event_id": "ev1"})
    text = str(caught.value)
    assert "does not support elicitation" in text and "does not serve confirm_operation" in text and "Nothing was changed" in text
    assert "confirmation_token" not in text
    assert httpx_mock.get_requests() == [] and len(safety.get_token_store()) == 0
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_declined"]


@pytest.mark.asyncio
async def test_elicit_with_confirm_operation_still_falls_back_to_the_token(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    server = start_server(monkeypatch, **{INCLUDE_ENV_VAR: "delete_event"})
    async with Client(server) as session:
        proposal = (await session.call_tool("delete_event", {"event_id": "ev1"})).data
    assert proposal["status"] == "confirmation_required" and proposal["note"] == safety.FALLBACK_NOTE
    assert httpx_mock.get_requests() == []


# ── the Hermes deployment: exactly its 30 tools ────────────────────────


@pytest.mark.asyncio
async def test_the_hermes_list_as_the_only_tools(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="arcane_mcp.server"):
        server = start_server(monkeypatch, confirm="none", **{TOOLSET_ENV_VAR: "none", INCLUDE_ENV_VAR: ",".join(HERMES_TOOLS)})
    tools = await listed(server)
    assert set(tools) == set(HERMES_TOOLS) and len(tools) == 30
    read_only = {name for name, tool in tools.items() if tool.annotations.readOnlyHint is True}
    assert read_only == set(READ_TOOLS) and len(read_only) == 26
    assert set(tools) - read_only == set(ACTION_TOOLS)
    assert all(tool.annotations.openWorldHint is False for tool in tools.values())
    assert "30 of 121 tools; confirmation mode: none" in caplog.text and "toolset=none include=list_containers," in caplog.text


@pytest.mark.asyncio
async def test_the_hermes_list_with_the_read_only_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {TOOLSET_ENV_VAR: "none", INCLUDE_ENV_VAR: ",".join(HERMES_TOOLS), READ_ONLY_ENV_VAR: "1"}
    tools = await listed(start_server(monkeypatch, confirm="none", **env))
    assert set(tools) == set(READ_TOOLS)


def test_the_hermes_list_needs_a_mode_that_can_run_it() -> None:
    """In ``token`` mode the list has gated tools and no ``confirm_operation``: refused at startup, not at the first redeploy."""
    assert "redeploy_project could never run" in refused(ConfirmMode.TOKEN, toolset="none", include=",".join(HERMES_TOOLS))
