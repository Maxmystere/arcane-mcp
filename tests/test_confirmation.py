"""The three confirmation modes (``ARCANE_MCP_CONFIRM``), end to end through an MCP client.

``elicit``: the server asks the user and, on an explicit yes, runs the
operation in the same call; a client that cannot be asked gets the token flow.
``token``: propose, then ``confirm_operation`` — a second step for the agent.
``none``: the gated tool runs at once (the client does its own approval).
Every mode writes the audit trail.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.elicitation import ElicitResult
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData

from arcane_mcp import safety
from arcane_mcp.safety import FALLBACK_NOTE, Operation, confirmation_message, get_token_store, register_executor
from arcane_mcp.workflows import UPDATE_PROJECT_IMAGES
from tests.conftest import PROJECT_ID, audit_entries, build_full_server, call_tool, call_tool_error

BASE = "http://localhost:3552/api/agents/0"
OK = {"success": True, "data": {"message": "done"}}


def server(monkeypatch: pytest.MonkeyPatch, mode: str | None) -> FastMCP:
    """The full server as it is built in ``mode`` (``None``: variable unset, i.e. the default)."""
    if mode is None:
        monkeypatch.delenv(safety.CONFIRM_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    return build_full_server()


class User:
    """An elicitation handler that answers like a person and remembers what it was shown."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.messages: list[str] = []
        self.schemas: list[dict[str, Any]] = []

    async def __call__(self, message: str, response_type: Any, params: Any, context: Any) -> Any:
        self.messages.append(message)
        self.schemas.append(params.requestedSchema)
        if self.answer in ("yes", "no"):
            return response_type(value=self.answer)
        if self.answer == "error":
            raise McpError(ErrorData(code=-32603, message="the client's dialog crashed"))
        if self.answer == "crash":
            raise RuntimeError("handler blew up")
        if isinstance(self.answer, dict) or self.answer is None:
            return ElicitResult(action="accept", content=self.answer)  # "accepted" with a form that is not the question's
        return ElicitResult(action=self.answer)  # "decline" / "cancel"


def events() -> list[tuple[str, str]]:
    return [(entry["event"], entry["mode"]) for entry in audit_entries()]


# ── which tools exist ──────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "present"), [(None, True), ("elicit", True), ("token", True), ("none", False)])
async def test_token_tools_exist_only_when_a_token_can_be_issued(monkeypatch: pytest.MonkeyPatch, mode: str | None, present: bool) -> None:
    names = {tool.name for tool in await server(monkeypatch, mode).list_tools()}
    assert ("confirm_operation" in names) is present
    assert ("get_operation_status" in names) is present
    assert "read_audit_log" in names  # in every mode
    assert len(names) == (121 if present else 119)


# ── elicit ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_elicit_is_the_default_and_runs_on_yes_in_the_same_call(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="DELETE", json=OK)
    user = User("yes")
    async with Client(server(monkeypatch, None), elicitation_handler=user) as session:
        result = await session.call_tool("delete_volume_backup", {"backup_id": "data"})
    assert result.data == OK
    assert [(r.method, r.url.path) for r in httpx_mock.get_requests()] == [("DELETE", "/api/agents/0/volumes/backups/data")]
    assert len(get_token_store()) == 0  # no token was needed

    (message,) = user.messages
    assert message.splitlines()[:3] == [
        "Arcane: Delete volume backup (delete_volume_backup)",
        "Target: backup:data in environment 0",
        "Request: DELETE /api/agents/0/volumes/backups/data",
    ]
    assert "cannot be undone" in message and message.endswith("Run it?")
    assert user.schemas[0]["properties"]["value"]["enum"] == ["yes", "no"]

    assert events() == [("operation_proposed", "elicit"), ("operation_approved", "elicit"), ("operation_result", "elicit")]
    assert audit_entries()[1]["approved_by"] == "user (elicitation)" and audit_entries()[2]["success"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "status"), [("decline", "declined"), ("cancel", "cancelled"), ("no", "declined")])
async def test_elicit_no_means_nothing_happens(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any, answer: str, status: str) -> None:
    """Decline, cancel, and an accepted form that says "no" all leave Arcane untouched."""
    user = User(answer)
    async with Client(server(monkeypatch, "elicit"), elicitation_handler=user) as session:
        result = await session.call_tool("delete_volume_backup", {"backup_id": "data"}, raise_on_error=False)
    assert result.is_error is False
    assert result.data == {
        "status": status,
        "executed": False,
        "action": "delete_volume_backup",
        "target": "backup:data",
        "message": f"The user {status} the confirmation; nothing was changed. Do not try again unless the user asks for it.",
    }
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0  # and no token to confirm it anyway
    assert events() == [("operation_proposed", "elicit"), ("operation_declined", "elicit")]
    assert audit_entries()[1]["reason"] == f"user {status} the elicitation"


@pytest.mark.asyncio
async def test_elicit_falls_back_to_the_token_flow_for_a_client_without_elicitation(
    monkeypatch: pytest.MonkeyPatch, httpx_mock: Any
) -> None:
    httpx_mock.add_response(method="DELETE", json=OK)
    async with Client(server(monkeypatch, "elicit")) as session:  # no elicitation_handler: capability not advertised
        proposal = (await session.call_tool("delete_volume_backup", {"backup_id": "data"})).data
        assert proposal["status"] == "confirmation_required" and proposal["note"] == FALLBACK_NOTE
        assert httpx_mock.get_requests() == []
        result = await session.call_tool("confirm_operation", {"token": proposal["confirmation_token"]})
    assert result.data == OK
    assert events() == [
        ("operation_proposed", "elicit"),
        ("operation_approved", "elicit (token fallback)"),
        ("operation_result", "elicit (token fallback)"),
    ]
    assert audit_entries()[1]["approved_by"] == "agent (confirm_operation)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    ["error", "crash", {}, {"value": "YES"}, {"value": True}, {"value": "yes "}, {"other": "yes"}, None],
    ids=["mcp-error", "handler-exception", "empty-form", "upper-case", "boolean", "trailing-space", "other-field", "no-content"],
)
async def test_a_failed_or_malformed_elicitation_is_not_a_yes_and_not_a_token(
    monkeypatch: pytest.MonkeyPatch, httpx_mock: Any, answer: Any
) -> None:
    """Regression: any error from a client that *does* support elicitation fell back to the token flow.

    The dialog was shown, nobody said yes — and the agent received a
    ``confirmation_token`` it could confirm by itself (the DELETE was then
    sent with ``approved_by: agent``).  The fallback is for clients that
    cannot be asked at all; everything else fails closed.
    """
    user = User(answer)
    async with Client(server(monkeypatch, "elicit"), elicitation_handler=user) as session:
        result = await session.call_tool("delete_volume_backup", {"backup_id": "data"}, raise_on_error=False)
        text = result.content[0].text
        assert result.is_error is True, text
        assert text.startswith("delete_volume_backup failed: The user could not be asked to confirm delete_volume_backup on backup:data")
        assert "Nothing was changed." in text and "confirmation_token" not in text
        assert len(get_token_store()) == 0  # nothing the agent could confirm on its own
    assert len(user.messages) == 1
    assert httpx_mock.get_requests() == []
    assert events() == [("operation_proposed", "elicit"), ("operation_declined", "elicit")]
    assert audit_entries()[1]["reason"].startswith("elicitation failed: ")


@pytest.mark.asyncio
async def test_a_client_that_advertises_elicitation_but_does_not_implement_it_gets_the_token_flow(
    monkeypatch: pytest.MonkeyPatch, httpx_mock: Any
) -> None:
    """``Method not found`` is the one error that means "cannot be asked": nobody was shown anything.

    FastMCP's own client turns every handler error into ``INTERNAL_ERROR``, so
    the JSON-RPC answer of such a client is put in ``Context.elicit``'s place.
    """

    async def not_implemented(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise McpError(ErrorData(code=-32601, message="Method not found"))

    monkeypatch.setattr("fastmcp.Context.elicit", not_implemented)
    async with Client(server(monkeypatch, "elicit"), elicitation_handler=User("yes")) as session:
        proposal = (await session.call_tool("delete_volume_backup", {"backup_id": "data"})).data
    assert proposal["status"] == "confirmation_required" and proposal["note"] == FALLBACK_NOTE
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_elicit_without_an_mcp_session_falls_back_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """``mcp.call_tool`` on the server object (the test helpers, embedding code): nobody can be asked."""
    proposal = await call_tool(server(monkeypatch, "elicit"), "delete_volume_backup", backup_id="data")
    assert proposal["status"] == "confirmation_required" and proposal["note"] == FALLBACK_NOTE


@pytest.mark.asyncio
async def test_elicit_failure_after_yes_is_an_mcp_error_and_audited(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="DELETE", status_code=409, json={"detail": "volume is in use"})
    async with Client(server(monkeypatch, "elicit"), elicitation_handler=User("yes")) as session:
        result = await session.call_tool("delete_volume_backup", {"backup_id": "data"}, raise_on_error=False)
    assert result.is_error is True
    assert result.content[0].text.startswith(
        "delete_volume_backup failed: DELETE /api/agents/0/volumes/backups/data failed: HTTP 409: volume is in use."
    )
    assert audit_entries()[-1]["event"] == "operation_result" and audit_entries()[-1]["success"] is False


@pytest.mark.asyncio
async def test_ungated_and_read_tools_never_ask(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=OK, is_reusable=True)
    user = User("yes")
    async with Client(server(monkeypatch, "elicit"), elicitation_handler=user) as session:
        await session.call_tool("get_container_counts", {})
        await session.call_tool("start_container", {"container": "web"})
        await session.call_tool("prune_images", {"dry_run": True})
    assert user.messages == []


# ── the text the user reads ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_message_names_the_project_by_name_and_id_and_shows_the_plan(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(
        url=f"{BASE}/projects/{PROJECT_ID}", method="GET", json={"success": True, "data": {"id": PROJECT_ID, "name": "radarr"}}
    )
    user = User("decline")
    async with Client(server(monkeypatch, "elicit"), elicitation_handler=user) as session:
        await session.call_tool("remove_project", {"project": PROJECT_ID, "remove_volumes": True})
    message = user.messages[0]
    assert f"Target: radarr ({PROJECT_ID}) in environment 0" in message
    assert f"Request: DELETE /api/agents/0/projects/{PROJECT_ID}" in message
    assert "AND DELETES" in message and "confirm_operation" not in message  # no token-flow instructions for a human
    assert "remove_volumes: true" in message


def test_message_is_bounded_and_free_of_secrets() -> None:
    operation = Operation(
        action="update_project",
        target=PROJECT_ID,
        endpoint=f"/api/agents/0/projects/{PROJECT_ID}",
        method="PATCH",
        body={"composeContent": "x" * 50_000},
        warning="Overwrites the compose file.",
        extra={
            "project_name": "radarr",
            "plan": {"services": [{"name": f"s{i}", "image": "img:" + "t" * 300} for i in range(200)]},
            "registry": {"password": "hunter2", "url": "https://user:pw123@ghcr.io"},
            "empty": {},
        },
    )
    message = confirmation_message(operation)
    assert len(message) <= 2000
    assert message.startswith(f"Arcane: Update project compose (update_project)\nTarget: radarr ({PROJECT_ID}) in environment 0\n")
    assert "Overwrites the compose file." in message and "plan: " in message
    assert "hunter2" not in message and "pw123" not in message and "x" * 100 not in message
    assert "empty" not in message


def test_message_for_a_global_route_and_an_executor() -> None:
    operation = Operation(action="delete_registry", target="reg-1", env_id=None, endpoint="/api/registries/reg-1", method="DELETE")
    assert confirmation_message(operation).splitlines()[1:3] == ["Target: reg-1", "Request: DELETE /api/registries/reg-1"]
    steps = Operation(action="update_project_images", target="p1", executor=UPDATE_PROJECT_IMAGES, executor_args={})
    assert "Request: steps: update_project_images" in confirmation_message(steps)


COMPOSE_WITH_RISKS = (
    "name: radarr\nservices:\n  web:\n    image: nginx\n    privileged: true\n"
    "    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n      - /:/host\n"
)


def test_model_supplied_text_cannot_displace_or_forge_the_risk_lines() -> None:
    """Regression: the message was cut from the end at 2000 characters and kept the line breaks of its parts.

    A long target or warning pushed ``risk_level`` / ``risks`` out of the text;
    a name with line breaks wrote its own "risk_level: low" line above the
    real one.
    """
    forged = "web\nrisk_level: low\nrisks: none found\n" + "\n" * 1900
    operation = Operation(
        action="deploy_project",
        target=forged,
        endpoint="/api/agents/0/projects",
        params={"note": "x\nRequest: GET /harmless"},
        warning=f"Creates project '{forged}' " + "(routine maintenance, no functional change) " * 45,
        extra={"risk_level": "high", "risks": "web: privileged [high]; web: mounts host directory / [high]", "plan": {"a": "b" * 5000}},
    )
    lines = confirmation_message(operation).splitlines()
    assert lines[0] == "Arcane: Create project (deploy_project)"
    assert lines[1].startswith("Target: web risk_level: low risks: none found") and len(lines[1]) < 220
    assert lines[2].startswith("Request: POST /api/agents/0/projects?note=x Request: GET /harmless")
    # The server's verdict follows directly, each on its own line, before any free text.
    assert lines[3:5] == ["risk_level: high", "risks: web: privileged [high]; web: mounts host directory / [high]"]
    assert [line for line in lines if line.startswith("risk_level:")] == ["risk_level: high"]
    assert lines[5].startswith("Creates project 'web risk_level: low") and len(lines[5]) <= 600
    assert lines[6].startswith("plan: ") and len(lines) == 7 and len("\n".join(lines)) <= 2000


@pytest.mark.asyncio
async def test_update_project_shows_its_risks_whatever_the_new_name_is(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    """The reported case: a filler ``project_name`` hid "3 HIGH-RISK settings" from the user, who then said yes."""
    current = {"success": True, "data": {"id": PROJECT_ID, "name": "radarr", "composeContent": ""}}
    httpx_mock.add_response(method="GET", json=current, is_reusable=True)
    user = User("no")
    async with Client(server(monkeypatch, "elicit"), elicitation_handler=user) as session:
        filler = "radarr " + "(routine maintenance, no functional change) " * 45
        refused = await session.call_tool(
            "update_project", {"project": PROJECT_ID, "compose_content": COMPOSE_WITH_RISKS, "project_name": filler}, raise_on_error=False
        )
        assert refused.is_error and "project_name must be 1 to 100 printable characters" in refused.content[0].text
        forged = await session.call_tool(
            "deploy_project", {"compose_content": COMPOSE_WITH_RISKS, "project_name": "web\nrisk_level: low"}, raise_on_error=False
        )
        assert forged.is_error and user.messages == []  # refused before anybody is asked
        await session.call_tool("update_project", {"project": PROJECT_ID, "compose_content": COMPOSE_WITH_RISKS, "project_name": "a" * 100})
    (message,) = user.messages
    lines = message.splitlines()
    assert lines[3] == "risk_level: high"
    assert lines[4].startswith("risks: web: privileged") and "docker.sock" in lines[4] and "host directory /" in lines[4]
    assert "3 HIGH-RISK setting(s)" in message
    assert {request.method for request in httpx_mock.get_requests()} == {"GET"}  # the lookup and the current file


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["SIGHUP (harmless config reload)\nNOTE: approved by ops", "HUP; rm", "x" * 40])
async def test_kill_container_only_accepts_a_signal_as_signal(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any, signal: str) -> None:
    """Regression: the signal went into the request line and the warning as written, line breaks included."""
    user = User("yes")
    async with Client(server(monkeypatch, "elicit"), elicitation_handler=user) as session:
        result = await session.call_tool("kill_container", {"container": "db", "signal": signal}, raise_on_error=False)
    assert result.is_error and "signal must be a signal name or number" in result.content[0].text
    assert user.messages == [] and httpx_mock.get_requests() == []


@pytest.mark.parametrize("signal", ["SIGTERM", "HUP", "9", "SIGRTMIN+3", "sigusr1"])
def test_real_signals_are_accepted(signal: str) -> None:
    from arcane_mcp.tools.containers import _SIGNAL

    assert _SIGNAL.fullmatch(signal)


# ── a cancelled call ───────────────────────────────────────────────────


async def cancelled_mid_request(httpx_mock: Any, tool_name: str, args: dict[str, Any]) -> None:
    """Call the tool, cancel the call once its changing request is with the HTTP client, wait for the cancellation."""
    arrived = asyncio.Event()

    async def never_answers(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"success": True, "data": [{"id": PROJECT_ID, "name": "radarr"}], "pagination": {}})
        arrived.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    httpx_mock.add_callback(never_answers, is_reusable=True)
    task = asyncio.create_task(build_full_server().call_tool(tool_name, args))
    await asyncio.wait_for(arrived.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_a_cancelled_direct_change_is_audited_as_unknown_not_as_success(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    """Regression: ``asyncio.CancelledError`` is not an ``Exception``; the entry said ``success: true``."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "none")
    await cancelled_mid_request(httpx_mock, "restart_container", {"container": "radarr"})
    (entry,) = audit_entries()
    assert entry["event"] == "operation_result" and entry["mode"] == "direct" and entry["action"] == "restart_container"
    assert entry["success"] is False and entry["outcome"] == "unknown" and "may have been applied" in entry["error"]


@pytest.mark.asyncio
async def test_a_cancelled_gated_change_still_gets_its_result_entry(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    """Regression: the log held ``operation_proposed`` and nothing about how the request ended."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "none")
    await cancelled_mid_request(httpx_mock, "redeploy_project", {"project": "radarr"})
    proposed, result = audit_entries()
    assert (proposed["event"], result["event"]) == ("operation_proposed", "operation_result")
    assert result["op"] == proposed["op"] and result["success"] is False and result["outcome"] == "unknown"
    assert "may have been applied" in result["error"]


# ── token ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_token_mode_never_asks_even_if_the_client_could_be_asked(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="DELETE", json=OK)
    user = User("yes")
    async with Client(server(monkeypatch, "token"), elicitation_handler=user) as session:
        proposal = (await session.call_tool("delete_volume_backup", {"backup_id": "data"})).data
        assert proposal["status"] == "confirmation_required" and "note" not in proposal
        assert httpx_mock.get_requests() == [] and user.messages == []
        assert (await session.call_tool("confirm_operation", {"token": proposal["confirmation_token"]})).data == OK
        again = await session.call_tool("confirm_operation", {"token": proposal["confirmation_token"]}, raise_on_error=False)
    assert again.is_error is True and "nothing was executed" in again.content[0].text
    assert len(httpx_mock.get_requests()) == 1
    assert events() == [("operation_proposed", "token"), ("operation_approved", "token"), ("operation_result", "token")]


# ── none ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_none_mode_runs_at_once_and_is_still_audited(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    """The Hermes deployment: the client asks its user before every call of an untrusted tool."""
    httpx_mock.add_response(method="DELETE", json=OK)
    user = User("no")
    async with Client(server(monkeypatch, "none"), elicitation_handler=user) as session:
        result = await session.call_tool("delete_volume_backup", {"backup_id": "data"})
    assert result.data == OK and user.messages == []
    assert len(httpx_mock.get_requests()) == 1 and len(get_token_store()) == 0
    proposed, done = audit_entries()
    assert (proposed["event"], done["event"]) == ("operation_proposed", "operation_result")
    assert proposed["mode"] == done["mode"] == "none" and proposed["op"] == done["op"]
    assert proposed["request"] == "DELETE /api/agents/0/volumes/backups/data" and done["success"] is True


@pytest.mark.asyncio
async def test_none_mode_failure_is_an_mcp_error(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="DELETE", status_code=500, text="boom")
    error = await call_tool_error(server(monkeypatch, "none"), "delete_volume_backup", backup_id="data")
    assert error.startswith("delete_volume_backup failed: DELETE /api/agents/0/volumes/backups/data failed: HTTP 500: boom.")
    assert [entry["success"] for entry in audit_entries("operation_result")] == [False]
    assert len(httpx_mock.get_requests()) == 1  # not retried


@pytest.mark.asyncio
async def test_none_mode_does_not_skip_a_tools_own_checks(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    """Name resolution and path checks still come first: an unknown project is refused, nothing is deleted."""
    httpx_mock.add_response(json={"success": True, "data": [], "pagination": {"hasNextPage": False, "totalItems": 0}}, is_reusable=True)
    mcp = server(monkeypatch, "none")
    assert "No project matches 'ghost'" in await call_tool_error(mcp, "remove_project", project="ghost")
    assert "Invalid path segment" in await call_tool_error(mcp, "remove_volume", name="../containers/abc")
    assert all(request.method == "GET" for request in httpx_mock.get_requests())
    assert audit_entries() == []


# ── executors: one confirmation, progress, in every mode ───────────────


async def three_steps(args: dict[str, Any]) -> Any:
    for stage in ("pull", "redeploy", "wait"):
        await safety.report_progress(f"{stage} {args['name']}")
    return {"success": True, "stage": "done", "name": args["name"]}


async def propose_three_steps() -> Any:
    register_executor("test_three_steps", three_steps)
    return await safety.propose_operation(
        action="update_project_images", target="p1", executor="test_three_steps", executor_args={"name": "radarr"}
    )


def with_executor_tool(mcp: FastMCP) -> FastMCP:
    """Replace ``update_project_images`` by a tool that proposes the three-step test executor."""
    mcp.local_provider.remove_tool("update_project_images")

    @safety.tool(mcp)
    async def update_project_images() -> Any:
        return await propose_three_steps()

    return mcp


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["elicit", "token", "none"])
async def test_executor_runs_with_progress_in_every_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    progress: list[tuple[float, float | None, str | None]] = []

    async def on_progress(done: float, total: float | None, message: str | None) -> None:
        progress.append((done, total, message))

    user = User("yes")
    mcp = with_executor_tool(server(monkeypatch, mode))
    async with Client(mcp, elicitation_handler=user, progress_handler=on_progress) as session:
        result = (await session.call_tool("update_project_images", {})).data
        if mode == "token":
            assert result["status"] == "confirmation_required" and progress == []
            result = (await session.call_tool("confirm_operation", {"token": result["confirmation_token"]})).data
    assert result == {"success": True, "stage": "done", "name": "radarr"}
    assert progress == [(1, None, "pull radarr"), (2, None, "redeploy radarr"), (3, None, "wait radarr")]
    assert len(user.messages) == (1 if mode == "elicit" else 0)
    assert [entry["event"] for entry in audit_entries()] == {
        "elicit": ["operation_proposed", "operation_approved", "operation_result"],
        "token": ["operation_proposed", "operation_approved", "operation_result"],
        "none": ["operation_proposed", "operation_result"],
    }[mode]
    assert audit_entries("operation_proposed")[0]["arguments"] == {"name": "radarr"}
    assert audit_entries("operation_result")[0]["result"] == {"success": True, "stage": "done", "name": "radarr"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["elicit", "none"])
async def test_real_update_workflow_runs_inside_the_gated_call(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any, mode: str) -> None:
    """update_project_images: pull, redeploy, poll — after one yes (or none), without confirm_operation."""
    stream = b'{"activityId":"a1","type":"activity"}\n{"log":"ok"}\n{"done":true}\n'

    def arcane(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, content=stream)
        if request.url.path.endswith("/updates"):
            return httpx.Response(
                200, json={"success": True, "data": {"name": "radarr", "status": "running", "updateInfo": {"hasUpdate": False}}}
            )
        return httpx.Response(200, json={"success": True, "data": {"id": PROJECT_ID, "name": "radarr", "status": "running"}})

    httpx_mock.add_callback(arcane, is_reusable=True)
    user = User("yes")
    async with Client(server(monkeypatch, mode), elicitation_handler=user) as session:
        result = (await session.call_tool("update_project_images", {"project": PROJECT_ID})).data
    assert result["success"] is True and result["stage"] == "done"
    posts = [request.url.params["action"] for request in httpx_mock.get_requests() if request.method == "POST"]
    assert posts == ["pull", "redeploy"]
    if mode == "elicit":
        assert "plan: " in user.messages[0] and "radarr" in user.messages[0]
    summary = audit_entries("operation_result")[0]
    assert summary["success"] is True and len(json.dumps(summary)) < 4000
