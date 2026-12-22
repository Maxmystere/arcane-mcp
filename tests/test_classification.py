"""Guard for the one classification table (``arcane_mcp.safety.TOOLS``).

The table decides each tool's MCP annotations, its title and whether it has to
go through the confirmation path.  A wrong row is a safety bug: a client such
as Hermes skips its approval prompt for a tool annotated ``readOnlyHint=True``
and replays it after a dropped connection.  So the table is not trusted — every
tool is *driven* (the all-tools harness of :mod:`tests.test_spec_routes`) and
the HTTP methods it really sends are compared with its row:

* table and registered tools are the same set;
* every tool carries a title and all four hints, equal to its row;
* a ``read`` tool sends only GET / HEAD and never asks for confirmation; a tool
  that sends POST / PUT / PATCH / DELETE is not ``read``;
* ``remove_*`` / ``prune_*`` / ``delete_*`` / ``clear_*``, every tool that
  sends a DELETE and the tools named in :data:`MUST_BE_DESTRUCTIVE` are
  ``destructive``;
* every ``destructive`` tool is gated, and a tool asks for confirmation exactly
  when its row says ``gated``.  The only tools that cannot be driven that far
  are the stubs that refuse before they would send anything
  (``NO_REQUEST_TOOLS`` of the route guard).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp import safety
from arcane_mcp.safety import TOOLS, ToolClass, annotations_for
from tests.classification_doc import classification_document
from tests.conftest import build_full_server, call_tool_any
from tests.hermes_report import ACTION_TOOLS, READ_TOOLS
from tests.test_spec_routes import NO_REQUEST_TOOLS, TOOL_SCHEMAS, _catch_all, dummy_arguments

SAFE_METHODS = {"GET", "HEAD"}
DESTRUCTIVE_PREFIXES = ("remove_", "prune_", "delete_", "clear_")

#: Tools that must be ``destructive`` although their name does not say so, with
#: the reason (Arcane v3.1.1 Go source / ``docs/api-notes.md``).
MUST_BE_DESTRUCTIVE: dict[str, str] = {
    "kill_container": "SIGKILL: the process gets no chance to flush or shut down",
    "redeploy_container": "pulls the image and recreates the container (the old container is removed)",
    "update_container": "recreates the container on the newer image",
    "update_project": "overwrites the compose / env file",
    "update_project_images": "pull + redeploy: every container of the project is recreated",
    "update_project_services": "rewrites image tags in the compose file, then pulls and recreates (project/handler.go:466-481)",
    "redeploy_project": "recreates every container of the project (project/service.go RedeployProject)",
    "project_down": "compose down: removes the project's containers and networks",
    "project_up": "compose up applies the compose file: a container that diverged from it is replaced (pkg/projects/cmds.go)",
    "restore_volume_backup": "replaces the volume's contents (volume/children/backup/children/restore/service.go)",
    "stop_all_containers": "stops every container of the environment except Arcane's own (system/service.go:262)",
    "trigger_upgrade": "replaces the running Arcane container with a new version",
    "run_updater": "recreates containers on newer images",
    "unignore_vulnerability": "deletes the ignore record",
    "confirm_operation": "executes whatever was proposed",
}

#: ``destructive`` rows that are deliberately not gated.
UNGATED_DESTRUCTIVE = {"confirm_operation"}  # it *is* the confirmation step


def _registered() -> dict[str, Any]:
    async def collect() -> dict[str, Any]:
        return {tool.name: tool for tool in await build_full_server().list_tools()}

    return asyncio.run(collect())


REGISTERED = _registered()


# ── table <-> registry ─────────────────────────────────────────────────


def test_every_registered_tool_is_in_the_table_and_vice_versa() -> None:
    assert sorted(set(REGISTERED) - set(TOOLS)) == [], "registered but not classified"
    assert sorted(set(TOOLS) - set(REGISTERED)) == [], "classified but not registered (stale row)"


@pytest.mark.parametrize("name", sorted(REGISTERED))
def test_every_tool_has_a_title_and_all_four_hints_from_its_row(name: str) -> None:
    tool, spec = REGISTERED[name], TOOLS[name]
    assert tool.title == spec.title and 3 <= len(spec.title) <= 40
    hints = tool.annotations
    assert hints is not None, f"{name} has no annotations"
    assert hints == annotations_for(spec)
    for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
        assert isinstance(getattr(hints, hint), bool), f"{name}: {hint} is not set"
    assert hints.readOnlyHint is (spec.cls is ToolClass.READ)
    assert hints.destructiveHint is (spec.cls is ToolClass.DESTRUCTIVE)
    assert hints.openWorldHint is False
    # On the wire: what a client reads.
    wire = tool.to_mcp_tool().model_dump(exclude_none=True, by_alias=True)
    assert wire["title"] == spec.title
    assert set(wire["annotations"]) == {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}


def test_the_documented_table_is_the_table() -> None:
    """``docs/tool-classification.md`` is generated from the table; a changed row must be regenerated, not hand-edited."""
    document = Path(__file__).resolve().parents[1] / "docs" / "tool-classification.md"
    assert document.read_text(encoding="utf-8") == classification_document(), classification_document.__doc__
    text = document.read_text(encoding="utf-8")
    assert f"| `remove_volume` | {TOOLS['remove_volume'].title} | volumes | destructive | no | yes | no | yes | yes |" in text
    assert "| `list_projects` | List projects | projects | read | yes | no | yes | no | yes |" in text


def test_titles_are_unique() -> None:
    titles = [spec.title for spec in TOOLS.values()]
    assert len(titles) == len(set(titles)), sorted(t for t in titles if titles.count(t) > 1)


def test_read_tools_are_idempotent_and_never_gated() -> None:
    for name, spec in TOOLS.items():
        if spec.cls is ToolClass.READ:
            assert spec.idempotent and not spec.gated, name


def test_a_tool_without_a_row_cannot_be_registered() -> None:
    server = FastMCP("unclassified")

    async def brand_new_tool() -> Any:
        return {}

    with pytest.raises(KeyError, match="brand_new_tool.*safety.TOOLS"):
        safety.tool(server)(brand_new_tool)
    assert asyncio.run(server.list_tools()) == []


def test_descriptions_do_not_promise_a_confirmation_token() -> None:
    """How a gated tool is confirmed depends on ``ARCANE_MCP_CONFIRM``; a description must not name one mode's mechanics."""
    token_tools = {"confirm_operation", "get_operation_status"}
    wrong = sorted(
        name
        for name, tool in REGISTERED.items()
        if name not in token_tools
        and any(phrase in (tool.description or "").lower() for phrase in ("confirmation token", "confirm_operation"))
    )
    assert wrong == []


# ── destructive class ──────────────────────────────────────────────────


def test_destructive_names_are_destructive() -> None:
    wrong = sorted(name for name, spec in TOOLS.items() if name.startswith(DESTRUCTIVE_PREFIXES) and spec.cls is not ToolClass.DESTRUCTIVE)
    assert wrong == []


def test_tools_that_delete_or_replace_are_destructive() -> None:
    assert sorted(set(MUST_BE_DESTRUCTIVE) - set(TOOLS)) == [], "stale MUST_BE_DESTRUCTIVE entries"
    wrong = sorted(name for name in MUST_BE_DESTRUCTIVE if TOOLS[name].cls is not ToolClass.DESTRUCTIVE)
    assert wrong == []


def test_every_destructive_tool_is_gated() -> None:
    assert UNGATED_DESTRUCTIVE <= set(TOOLS)
    ungated = sorted(name for name, spec in TOOLS.items() if spec.cls is ToolClass.DESTRUCTIVE and not spec.gated)
    assert ungated == sorted(UNGATED_DESTRUCTIVE)


def test_writes_that_are_gated_are_the_documented_ones() -> None:
    """A ``write`` row is gated only for a reason; the reasons are in NOTES.md ("Phase 4 core", "Phase 4 — integration")."""
    gated_writes = sorted(name for name, spec in TOOLS.items() if spec.cls is ToolClass.WRITE and spec.gated)
    assert gated_writes == [
        "deploy_project",
        "restart_project",
        "start_all_containers",
        "start_stopped_containers",
        "update_registry",  # overwrites the stored login for good (Phase 4 review)
    ]


# ── the 30 tools of the Hermes deployment ──────────────────────────────


@pytest.mark.parametrize("name", READ_TOOLS)
def test_hermes_read_tools_are_exactly_read_only(name: str) -> None:
    """Hermes skips its approval prompt only for ``readOnlyHint == True`` and replays such calls."""
    assert REGISTERED[name].annotations.readOnlyHint is True
    assert REGISTERED[name].annotations.destructiveHint is False


@pytest.mark.parametrize("name", ACTION_TOOLS)
def test_hermes_action_tools_are_not_read_only(name: str) -> None:
    assert REGISTERED[name].annotations.readOnlyHint is False


def test_hermes_action_tool_classes() -> None:
    classes = {name: TOOLS[name].cls for name in ACTION_TOOLS}
    assert classes == {
        "restart_container": ToolClass.WRITE,
        "start_container": ToolClass.WRITE,
        "pull_project_images": ToolClass.WRITE,
        "redeploy_project": ToolClass.DESTRUCTIVE,
    }


# ── the table against what each tool really sends ──────────────────────


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("tool_name", sorted(TOOL_SCHEMAS))
async def test_row_matches_the_requests_the_tool_sends(
    tool_name: str, full_mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "token")
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    spec = TOOLS[tool_name]

    result, _ = await call_tool_any(full_mcp, tool_name, **dummy_arguments(tool_name))
    before_confirmation = {request.method for request in httpx_mock.get_requests()}
    proposed = isinstance(result, dict) and bool(result.get("confirmation_token"))
    if proposed:
        assert before_confirmation <= SAFE_METHODS, f"{tool_name} changed something before it was confirmed: {before_confirmation}"
        await call_tool_any(full_mcp, "confirm_operation", token=result["confirmation_token"])
    methods = {request.method for request in httpx_mock.get_requests()}
    unsafe = methods - SAFE_METHODS

    if spec.cls is ToolClass.READ:
        assert not unsafe, f"{tool_name} is classified read but sends {sorted(unsafe)}"
        assert not proposed, f"{tool_name} is classified read but asks for confirmation"
    elif tool_name not in NO_REQUEST_TOOLS:
        assert unsafe, f"{tool_name} is classified {spec.cls.value} but only sent {sorted(methods)}; is it a read?"
    if "DELETE" in methods:
        assert spec.cls is ToolClass.DESTRUCTIVE, f"{tool_name} sends DELETE but is classified {spec.cls.value}"

    if tool_name in NO_REQUEST_TOOLS:
        assert not proposed and not httpx_mock.get_requests(), f"{tool_name} is listed as sending nothing"
    else:
        did = "proposed" if proposed else "did not propose"
        assert proposed == spec.gated, f"{tool_name}: table says gated={spec.gated}, the tool {did}"
