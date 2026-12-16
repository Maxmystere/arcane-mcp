"""Every gated tool in every confirmation mode — driven from the classification table.

``tests/test_confirmation.py`` checks the three modes of ``ARCANE_MCP_CONFIRM``
in detail on one tool.  This is the cross-cut: for **each** row of
``safety.TOOLS`` marked ``gated`` (a new gated tool is covered without being
named), with dummy arguments against an Arcane that answers anything:

``none``
    the call itself sends the changing request; ``operation_proposed`` and
    ``operation_result`` are audited with ``mode: "none"`` and nobody is asked.
``token``
    nothing changing is sent and a ``confirmation_token`` comes back;
    ``confirm_operation`` then sends it.  Audit: proposed, approved (by the
    agent), result.
``elicit``
    the user is asked once, with the tool's title and target.  *yes* runs the
    operation in the same call; *decline* and *cancel* send nothing changing
    and are audited as ``operation_declined``.

In every mode the audit entries name the tool, and whatever was sent before
the approval is a GET (a preview).
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import Client

from arcane_mcp import safety
from arcane_mcp.safety import TOOLS, get_token_store
from tests.conftest import audit_entries, build_full_server, call_tool_any
from tests.test_confirmation import User
from tests.test_spec_routes import NO_REQUEST_TOOLS, TOOL_SCHEMAS, _catch_all, dummy_arguments

SAFE_METHODS = {"GET", "HEAD"}

#: Gated rows that can be driven: everything except stubs that refuse before they would propose.
GATED = sorted(name for name, spec in TOOLS.items() if spec.gated and name in TOOL_SCHEMAS and name not in NO_REQUEST_TOOLS)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True),
]


def arguments(tool_name: str) -> dict[str, Any]:
    """Dummy arguments that ask for the real thing (``dry_run`` off) and reveal nothing."""
    args = dummy_arguments(tool_name)
    properties = TOOL_SCHEMAS[tool_name].get("properties", {})
    if "dry_run" in properties:
        args["dry_run"] = False
    return args


def unsafe(httpx_mock: Any) -> list[str]:
    return [f"{r.method} {r.url.path}" for r in httpx_mock.get_requests() if r.method not in SAFE_METHODS]


def trail(tool_name: str) -> list[tuple[str, str]]:
    """``(event, mode)`` of the audit entries, after checking that each one names the tool."""
    entries = audit_entries()
    assert {entry["action"] for entry in entries} <= {tool_name}, entries
    assert len({entry["op"] for entry in entries}) <= 1, "one operation, one id"
    return [(entry["event"], entry["mode"]) for entry in entries]


async def test_the_table_has_gated_tools_to_drive() -> None:
    assert len(GATED) >= 30
    assert {"remove_volume", "redeploy_project", "prune_system", "update_project_images", "restart_project"} <= set(GATED)


@pytest.mark.parametrize("tool_name", GATED)
async def test_none_mode_runs_at_once_and_is_audited(tool_name: str, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "none")
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    server = build_full_server()

    result, error = await call_tool_any(server, tool_name, **arguments(tool_name))

    assert unsafe(httpx_mock), f"{tool_name} sent no changing request in none mode"
    assert len(get_token_store()) == 0 and not (isinstance(result, dict) and "confirmation_token" in result)
    events = trail(tool_name)
    assert events == [("operation_proposed", "none"), ("operation_result", "none")]
    # The catch-all answer is not what every executor expects: a failure is fine, an unaudited one is not.
    assert audit_entries()[-1]["success"] is (error is None and not (isinstance(result, dict) and result.get("success") is False))


@pytest.mark.parametrize("tool_name", GATED)
async def test_token_mode_sends_nothing_until_confirm_operation(tool_name: str, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "token")
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    server = build_full_server()

    proposal, error = await call_tool_any(server, tool_name, **arguments(tool_name))

    assert error is None, error
    assert proposal["status"] == "confirmation_required" and proposal["action"] == tool_name
    assert proposal["classification"] == TOOLS[tool_name].cls.value
    assert "operation_hash" not in proposal
    assert unsafe(httpx_mock) == [], f"{tool_name} changed something before it was confirmed"
    assert trail(tool_name) == [("operation_proposed", "token")]

    await call_tool_any(server, "confirm_operation", token=proposal["confirmation_token"])

    assert unsafe(httpx_mock), f"confirming {tool_name} sent no changing request"
    assert trail(tool_name) == [("operation_proposed", "token"), ("operation_approved", "token"), ("operation_result", "token")]
    assert audit_entries()[1]["approved_by"] == "agent (confirm_operation)"
    assert len(get_token_store()) == 0  # the token is used up


@pytest.mark.parametrize("tool_name", GATED)
async def test_elicit_mode_runs_on_yes_in_the_same_call(tool_name: str, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    user = User("yes")

    async with Client(build_full_server(), elicitation_handler=user) as session:
        await session.call_tool(tool_name, arguments(tool_name), raise_on_error=False)

    (question,) = user.messages
    assert question.startswith(f"Arcane: {TOOLS[tool_name].title} ({tool_name})\nTarget: ") and question.endswith("Run it?")
    assert len(question) <= 2100
    assert unsafe(httpx_mock), f"{tool_name} sent no changing request after the user said yes"
    assert trail(tool_name) == [("operation_proposed", "elicit"), ("operation_approved", "elicit"), ("operation_result", "elicit")]
    assert audit_entries()[1]["approved_by"] == "user (elicitation)"
    assert len(get_token_store()) == 0


@pytest.mark.parametrize("tool_name", GATED)
@pytest.mark.parametrize(("answer", "status"), [("decline", "declined"), ("cancel", "cancelled")])
async def test_elicit_mode_does_nothing_when_the_user_says_no(
    tool_name: str, answer: str, status: str, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    user = User(answer)

    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = await session.call_tool(tool_name, arguments(tool_name), raise_on_error=False)

    assert len(user.messages) == 1
    assert result.is_error is False
    assert result.data["status"] == status and result.data["executed"] is False and result.data["action"] == tool_name
    assert unsafe(httpx_mock) == [], f"{tool_name} changed something although the user said no"
    assert len(get_token_store()) == 0  # and there is no token to run it with anyway
    assert trail(tool_name) == [("operation_proposed", "elicit"), ("operation_declined", "elicit")]
    assert audit_entries()[1]["reason"] == f"user {status} the elicitation"
