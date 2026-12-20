"""``ARCANE_MCP_CONFIRM_WRITES=1``: every changing tool asks the user first, not only the gated ones.

Off by default.  On, an ungated ``write`` tool (``restart_container``,
``pull_project_images`` ...) asks through MCP elicitation before it sends
anything; yes runs it, no / cancel sends nothing.  It has no token fallback,
so a client that cannot be asked gets an MCP error.  The switch needs
``ARCANE_MCP_CONFIRM=elicit``; anything else stops the server at startup.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import Client, FastMCP

from arcane_mcp import safety
from arcane_mcp.safety import TOKEN_TOOLS, TOOLS, ConfigurationError, ToolClass, confirm_writes
from tests.conftest import PROJECT_ID, audit_entries, build_full_server, call_tool_error
from tests.test_confirmation import OK, User, events
from tests.test_spec_routes import dummy_arguments

BASE = "/api/agents/0"
UNGATED_WRITES = sorted(
    name for name, spec in TOOLS.items() if spec.cls is not ToolClass.READ and not spec.gated and name not in TOKEN_TOOLS
)
PROJECT = {"id": PROJECT_ID, "name": "radarr", "dirName": "radarr", "composeName": "radarr", "status": "running"}
PULL_STREAM = '{"status":"pulling"}\n{"done":true}\n'


def server(monkeypatch: pytest.MonkeyPatch, writes: str | None = "1", mode: str = "elicit") -> FastMCP:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    if writes is None:
        monkeypatch.delenv(safety.CONFIRM_WRITES_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(safety.CONFIRM_WRITES_ENV_VAR, writes)
    return build_full_server()


# ── the switch ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "0", "false", "no", "off", " OFF "])
def test_off_values(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "none")  # off is fine with any mode
    if value is None:
        monkeypatch.delenv(safety.CONFIRM_WRITES_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(safety.CONFIRM_WRITES_ENV_VAR, value)
    assert confirm_writes() is False


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", " On "])
def test_on_values_with_elicit(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    monkeypatch.setenv(safety.CONFIRM_WRITES_ENV_VAR, value)
    assert confirm_writes() is True


@pytest.mark.parametrize("mode", ["token", "none"])
def test_on_with_another_mode_fails_closed(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    monkeypatch.setenv(safety.CONFIRM_WRITES_ENV_VAR, "1")
    with pytest.raises(ConfigurationError, match="needs ARCANE_MCP_CONFIRM=elicit"):
        confirm_writes()


@pytest.mark.parametrize("value", ["2", "enabled", "always"])
def test_an_unreadable_value_fails_closed(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    monkeypatch.setenv(safety.CONFIRM_WRITES_ENV_VAR, value)
    with pytest.raises(ConfigurationError, match="is not a switch"):
        confirm_writes()


def test_the_server_does_not_start_with_a_mode_that_cannot_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server.build_server()`` checks the switch before anything is registered."""
    from arcane_mcp import server as server_module

    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "none")
    monkeypatch.setenv(safety.CONFIRM_WRITES_ENV_VAR, "1")
    with pytest.raises(ConfigurationError, match="needs ARCANE_MCP_CONFIRM=elicit"):
        server_module.build_server()


def test_the_startup_line_says_so(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from arcane_mcp import server as server_module

    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    monkeypatch.setenv(safety.CONFIRM_WRITES_ENV_VAR, "1")
    with caplog.at_level("INFO", logger="arcane_mcp.server"):
        server_module.build_server()
    assert "confirmation mode: elicit (every write asks)" in caplog.text


# ── the four action tools of the Hermes deployment ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["restart", "start"])
async def test_container_action_asks_then_runs(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any, action: str) -> None:
    httpx_mock.add_response(method="POST", json=OK)
    user = User("yes")
    async with Client(server(monkeypatch), elicitation_handler=user) as session:
        result = await session.call_tool(f"{action}_container", {"container": "radarr"})
    assert result.is_error is False
    assert [(r.method, r.url.path, r.url.params.get("action")) for r in httpx_mock.get_requests()] == [
        ("POST", f"{BASE}/containers/radarr", action)
    ]
    (message,) = user.messages
    title = TOOLS[f"{action}_container"].title
    assert message.splitlines()[:3] == [
        f"Arcane: {title} ({action}_container)",
        "Target: radarr in environment 0",
        f'Request: {action}_container({{"container":"radarr"}})',
    ]
    assert message.endswith("Run it?")
    assert events() == [("operation_proposed", "elicit"), ("operation_approved", "elicit"), ("operation_result", "elicit")]
    proposed, approved, done = audit_entries()
    assert proposed["op"] == approved["op"] == done["op"]  # one operation, three events
    assert done["success"] is True and done["action"] == f"{action}_container"


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "status"), [("no", "declined"), ("decline", "declined"), ("cancel", "cancelled")])
async def test_no_sends_nothing(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any, answer: str, status: str) -> None:
    async with Client(server(monkeypatch), elicitation_handler=User(answer)) as session:
        result = await session.call_tool("restart_container", {"container": "radarr"}, raise_on_error=False)
    assert result.is_error is False
    assert result.data["status"] == status and result.data["executed"] is False
    assert result.data["action"] == "restart_container" and result.data["target"] == "radarr"
    assert httpx_mock.get_requests() == []
    assert events() == [("operation_proposed", "elicit"), ("operation_declined", "elicit")]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["error", "crash", {"value": "YES"}, None])
async def test_an_unusable_answer_is_an_error_and_sends_nothing(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any, answer: Any) -> None:
    async with Client(server(monkeypatch), elicitation_handler=User(answer)) as session:
        result = await session.call_tool("start_container", {"container": "radarr"}, raise_on_error=False)
    assert result.is_error is True
    assert "could not be asked to confirm start_container" in result.content[0].text
    assert httpx_mock.get_requests() == []
    assert events()[-1] == ("operation_declined", "elicit")


@pytest.mark.asyncio
async def test_a_client_without_elicitation_gets_an_error_not_a_token(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    async with Client(server(monkeypatch)) as session:  # no handler: elicitation not advertised
        result = await session.call_tool("restart_container", {"container": "radarr"}, raise_on_error=False)
    assert result.is_error is True
    text = result.content[0].text
    assert "does not support elicitation" in text and "confirmation_token" not in text
    assert httpx_mock.get_requests() == [] and len(safety.get_token_store()) == 0
    assert audit_entries()[-1]["reason"] == "the client cannot elicit (ARCANE_MCP_CONFIRM_WRITES needs it)"


@pytest.mark.asyncio
async def test_pull_project_images_asks_before_resolving_or_pulling(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    user = User("no")
    async with Client(server(monkeypatch), elicitation_handler=user) as session:
        result = await session.call_tool("pull_project_images", {"project": "radarr"})
    assert result.data["status"] == "declined"
    assert httpx_mock.get_requests() == []  # not even the name lookup
    assert "Target: radarr" in user.messages[0]


@pytest.mark.asyncio
async def test_pull_project_images_runs_after_yes(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="GET", json={"success": True, "data": [PROJECT], "pagination": {"totalItems": 1}}, is_reusable=True)
    httpx_mock.add_response(method="POST", text=PULL_STREAM)
    async with Client(server(monkeypatch), elicitation_handler=User("yes")) as session:
        result = await session.call_tool("pull_project_images", {"project": "radarr"})
    assert result.data["success"] is True
    posts = [r for r in httpx_mock.get_requests() if r.method == "POST"]
    assert [(r.url.path, r.url.params.get("action")) for r in posts] == [(f"{BASE}/projects/{PROJECT_ID}/deploy", "pull")]
    assert [event for event, _ in events()] == ["operation_proposed", "operation_approved", "operation_result"]


@pytest.mark.asyncio
async def test_a_gated_tool_asks_once_not_twice(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    """``redeploy_project`` already asks through propose_operation; the switch must not add a second question."""
    httpx_mock.add_response(method="GET", json={"success": True, "data": [PROJECT], "pagination": {"totalItems": 1}}, is_reusable=True)
    httpx_mock.add_response(method="POST", text=PULL_STREAM, is_reusable=True)
    user = User("yes")
    async with Client(server(monkeypatch), elicitation_handler=user) as session:
        await session.call_tool("redeploy_project", {"project": "radarr"})
    assert len(user.messages) == 1 and "Redeploy project (redeploy_project)" in user.messages[0]


@pytest.mark.asyncio
async def test_read_tools_never_ask(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=OK, is_reusable=True)
    user = User("no")
    async with Client(server(monkeypatch), elicitation_handler=user) as session:
        await session.call_tool("get_container_counts", {})
        await session.call_tool("prune_images", {"dry_run": True})  # a dry run is a read inside a gated tool
    assert user.messages == []


@pytest.mark.asyncio
async def test_off_by_default_nothing_changes(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", json=OK)
    user = User("no")
    async with Client(server(monkeypatch, writes=None), elicitation_handler=user) as session:
        await session.call_tool("restart_container", {"container": "radarr"})
    assert user.messages == [] and len(httpx_mock.get_requests()) == 1
    assert events() == [("operation_result", "direct")]


@pytest.mark.asyncio
async def test_secrets_in_arguments_are_not_shown_or_logged(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    user = User("no")
    planted = "hunter2-very-secret-value"
    async with Client(server(monkeypatch), elicitation_handler=user) as session:
        await session.call_tool(
            "create_registry",
            {"name": "reg", "url": "https://registry.example", "username": "bob", "password": planted},
        )
    assert planted not in user.messages[0]
    assert all(planted not in str(entry) for entry in audit_entries())
    assert httpx_mock.get_requests() == []


# ── every ungated write tool ───────────────────────────────────────────


def test_the_hermes_actions_are_covered() -> None:
    for name in ("restart_container", "start_container", "pull_project_images"):
        assert name in UNGATED_WRITES
    assert "redeploy_project" not in UNGATED_WRITES and TOOLS["redeploy_project"].gated


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", UNGATED_WRITES)
async def test_every_ungated_write_asks_and_sends_nothing_without_an_answer(
    monkeypatch: pytest.MonkeyPatch, httpx_mock: Any, tool_name: str
) -> None:
    """Without an MCP session nobody can be asked: every ungated write tool must refuse before any request."""
    text = await call_tool_error(server(monkeypatch), tool_name, **dummy_arguments(tool_name))
    assert "does not support elicitation" in text, text
    assert httpx_mock.get_requests() == []
