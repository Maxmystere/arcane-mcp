"""The Hermes deployment, end to end: ``ARCANE_MCP_CONFIRM=none``, read-only container, 26 read + 4 action tools.

Hermes asks its user (in Telegram) before every tool that is not annotated
``readOnlyHint == True``, so the server must not ask a second time: with
``ARCANE_MCP_CONFIRM=none`` an action tool runs in the one call Hermes makes,
returns a result short enough to survive the client's compaction, and is
written to the audit log — which, in a container whose only writable place is
``/tmp``, is the temp-dir fallback.  A failure is an MCP error (``isError``)
with a short text, so neither the model nor the client can take it for a result.

``tests/test_hermes_tools.py`` holds the names, sizes and schemas of the 30
tools; this file is the scenario and the annotation table of ``NOTES.md``.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP

from arcane_mcp import audit, safety
from tests.conftest import build_full_server
from tests.hermes_report import ACTION_TOOLS, ARGUMENTS, HERMES_TOOLS, PROJECT_ID, READ_TOOLS, MockArcane, annotation_values

#: ``(class, readOnlyHint, destructiveHint, idempotentHint, openWorldHint)`` of the four tools Hermes asks its user about.
#: The 26 read tools are all ``("read", True, False, True, False)``.
ACTION_ANNOTATIONS = {
    "restart_container": ("write", False, False, False, False),
    "start_container": ("write", False, False, True, False),
    "pull_project_images": ("write", False, False, False, False),
    "redeploy_project": ("destructive", False, True, False, False),
}
#: Measured: restart / start 489 (Arcane's whole answer, every optional field set), pull 1,030, redeploy 1,027.
MAX_ACTION_RESULT = 1_500
MAX_ERROR_TEXT = 400

pytestmark = pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)


@pytest.fixture
def hermes(monkeypatch: pytest.MonkeyPatch) -> FastMCP:
    """The server as that deployment starts it."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "none")
    return build_full_server()


def test_annotations_of_the_30_tools() -> None:
    """The table in NOTES.md.  Hermes reads ``readOnlyHint``: exactly ``True`` means no prompt and safe replay."""
    values = annotation_values(build_full_server())
    assert {name: values[name] for name in READ_TOOLS} == dict.fromkeys(READ_TOOLS, ("read", True, False, True, False))
    assert {name: values[name] for name in ACTION_TOOLS} == ACTION_ANNOTATIONS


@pytest.mark.asyncio
async def test_none_mode_has_no_token_tools_and_the_30_names(hermes: FastMCP) -> None:
    async with Client(hermes) as session:
        tools = {tool.name: tool for tool in await session.list_tools()}
    assert set(HERMES_TOOLS) <= set(tools)
    assert "confirm_operation" not in tools and "get_operation_status" not in tools
    for name in HERMES_TOOLS:  # on the wire, as Hermes reads it
        hints = tools[name].annotations
        assert hints is not None and tools[name].title
        assert (hints.readOnlyHint is True) is (name in READ_TOOLS)
        assert hints.openWorldHint is False


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ACTION_TOOLS)
async def test_action_tool_runs_in_one_call_with_a_short_audited_result(tool_name: str, hermes: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_callback(MockArcane(), is_reusable=True)
    async with Client(hermes) as session:
        result = await session.call_tool(tool_name, ARGUMENTS[tool_name], raise_on_error=False)

    assert result.is_error is False
    text = result.content[0].text
    assert len(text) <= MAX_ACTION_RESULT, f"{tool_name}: {len(text)} chars"
    assert "confirmation_token" not in text and "confirmation_required" not in text
    changes = [request for request in httpx_mock.get_requests() if request.method != "GET"]
    assert [request.method for request in changes] == ["POST"], "exactly one changing request, sent once"
    if tool_name in ("pull_project_images", "redeploy_project"):
        summary = json.loads(text)
        assert summary["success"] is True and summary["project"] == {"id": PROJECT_ID, "name": "radarr"}
        assert summary["activityId"] and len(summary["log_tail"]) == 5

    entries = audit.get_audit_log().tail(10)
    assert {entry["action"] for entry in entries} == {tool_name}
    assert entries[-1]["event"] == "operation_result" and entries[-1]["success"] is True
    # redeploy_project is gated (it would ask in the other modes); the three writes are recorded as direct calls.
    expected = (
        [("operation_proposed", "none"), ("operation_result", "none")]
        if tool_name == "redeploy_project"
        else [("operation_result", "direct")]
    )
    assert [(entry["event"], entry["mode"]) for entry in entries] == expected


@pytest.mark.asyncio
async def test_audit_log_falls_back_to_the_temp_dir_in_a_read_only_container(
    httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No ``ARCANE_MCP_AUDIT_LOG``, a home directory that cannot be written: the entry lands in ``<tmp>/arcane-mcp-audit.log``."""
    blocker = tmp_path / "read-only-root"
    blocker.write_text("")  # a file where the home directory should be: nothing can be created below it, even as root
    writable = tmp_path / "tmp"
    writable.mkdir()
    monkeypatch.delenv(audit.ENV_VAR, raising=False)
    monkeypatch.setenv("HOME", str(blocker / "home"))
    monkeypatch.setattr(tempfile, "tempdir", str(writable))
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "none")
    audit.reset_audit_log()
    httpx_mock.add_callback(MockArcane(), is_reusable=True)

    async with Client(build_full_server()) as session:
        for tool_name in ACTION_TOOLS:
            assert (await session.call_tool(tool_name, ARGUMENTS[tool_name], raise_on_error=False)).is_error is False
        listed = await session.call_tool("read_audit_log", {})

    fallback = writable / audit.FALLBACK_NAME
    lines = [json.loads(line) for line in fallback.read_text().splitlines()]
    assert [entry["action"] for entry in lines if entry["event"] == "operation_result"] == list(ACTION_TOOLS)
    assert listed.data["log"] == str(fallback) and listed.data["returned"] == len(lines) == 5
    assert not (blocker / "home").exists()


FAILURES = [
    (httpx.Response(404, json={"detail": "container not found"}), "HTTP 404: container not found", "list"),
    (httpx.Response(401, json={"detail": "invalid API key"}), "HTTP 401", "ARCANE_API_KEY"),
    (httpx.Response(500, json={"title": "Internal Server Error", "detail": "docker daemon unreachable"}), "HTTP 500", "Arcane"),
    (
        httpx.ConnectError("All connection attempts failed"),
        "could not connect to Arcane (ConnectError); nothing was sent",
        "ARCANE_BASE_URL",
    ),
    (httpx.ReadTimeout("timed out"), "timed out (ReadTimeout)", "may have been applied anyway: check"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "says", "hint"), FAILURES, ids=["404", "401", "500", "refused", "timeout"])
async def test_a_failed_action_is_an_mcp_error_with_a_short_text(
    failure: Any, says: str, hint: str, hermes: FastMCP, httpx_mock: Any
) -> None:
    if isinstance(failure, httpx.Response):
        httpx_mock.add_callback(lambda request: failure, is_reusable=True)
    else:
        httpx_mock.add_exception(failure, is_reusable=True)
    async with Client(hermes) as session:
        result = await session.call_tool("restart_container", {"container": "radarr"}, raise_on_error=False)

    assert result.is_error is True
    text = result.content[0].text
    assert len(text) <= MAX_ERROR_TEXT, text
    assert text.startswith("restart_container failed: POST /api/agents/0/containers/radarr ")
    assert says in text and "Hint: " in text and hint in text
    assert "test-key-abc123" not in text  # the API key is never part of an error
    assert len(httpx_mock.get_requests()) == 1, "a failed change is not retried"
    (entry,) = audit.get_audit_log().tail(5)
    assert (entry["action"], entry["mode"], entry["success"]) == ("restart_container", "direct", False)


@pytest.mark.asyncio
async def test_every_one_of_the_30_tools_fails_as_an_mcp_error_when_arcane_is_down(hermes: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_exception(httpx.ConnectError("All connection attempts failed"), is_reusable=True)
    async with Client(hermes) as session:
        for tool_name in HERMES_TOOLS:
            result = await session.call_tool(tool_name, ARGUMENTS.get(tool_name, {}), raise_on_error=False)
            assert result.is_error is True, f"{tool_name} returned a result although Arcane is down"
            text = result.content[0].text
            assert text.startswith(f"{tool_name} failed: ") and len(text) <= MAX_ERROR_TEXT, text
