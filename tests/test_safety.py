"""Token store, proposal validation, the token flow and its audit trail.

The three confirmation modes are tested end to end in
``tests/test_confirmation.py``; the classification table in
``tests/test_classification.py``.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp import safety
from arcane_mcp.safety import (
    ConfigurationError,
    ConfirmMode,
    Operation,
    TokenStore,
    confirm_mode,
    get_token_store,
    propose_operation,
    register_executor,
    token_tools_enabled,
)
from tests.conftest import audit_entries, call_tool, call_tool_error, parse_multipart, register_operations

BASE = "http://localhost:3552/api/agents/0"


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A clock the test moves: ``now[0] += 121`` expires every token."""
    current = [1000.0]
    monkeypatch.setattr(safety, "clock", lambda: current[0])
    return current


@pytest.fixture
def ops_mcp(mcp: FastMCP) -> FastMCP:
    return register_operations(mcp)


def operation(**overrides: Any) -> Operation:
    return Operation(
        **{"action": "remove_volume", "target": "volume:data", "endpoint": "/api/agents/0/volumes/data", "method": "DELETE", **overrides}
    )


# ── confirmation mode ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "mode"),
    [(None, ConfirmMode.ELICIT), ("", ConfirmMode.ELICIT), ("  ", ConfirmMode.ELICIT), ("elicit", ConfirmMode.ELICIT)]
    + [("token", ConfirmMode.TOKEN), ("TOKEN", ConfirmMode.TOKEN), (" none ", ConfirmMode.NONE)],
)
def test_confirm_mode_values(monkeypatch: pytest.MonkeyPatch, value: str | None, mode: ConfirmMode) -> None:
    if value is None:
        monkeypatch.delenv(safety.CONFIRM_ENV_VAR)
    else:
        monkeypatch.setenv(safety.CONFIRM_ENV_VAR, value)
    assert confirm_mode() is mode
    assert token_tools_enabled() is (mode is not ConfirmMode.NONE)


@pytest.mark.parametrize("value", ["off", "no", "false", "0", "disabled", "elicitation", "tokens", "auto", "yes"])
def test_unknown_confirm_mode_fails_closed(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """A typo must never be read as some mode — least of all as "no confirmation"."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, value)
    with pytest.raises(ConfigurationError, match="is not a confirmation mode; use one of: elicit, token, none"):
        confirm_mode()


@pytest.mark.asyncio
async def test_gated_tool_with_an_unknown_mode_does_nothing(mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "off")
    error = await call_tool_error(mcp, "remove_volume", name="data")
    assert error.startswith("remove_volume failed: ARCANE_MCP_CONFIRM='off' is not a confirmation mode")
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0
    assert audit_entries() == []


def test_server_does_not_start_with_an_unknown_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import sys

    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "of")
    saved = sys.modules.pop("arcane_mcp.server", None)
    try:
        with pytest.raises(ConfigurationError):
            importlib.import_module("arcane_mcp.server")
    finally:
        sys.modules.pop("arcane_mcp.server", None)
        if saved is not None:
            sys.modules["arcane_mcp.server"] = saved


# ── token store ────────────────────────────────────────────────────────


def test_token_works_once(now: list[float]) -> None:
    store = TokenStore()
    token = store.create(operation())
    assert len(token) == 16 and len(store) == 1
    first = store.consume(token)
    assert first is not None and first.target == "volume:data"
    assert store.consume(token) is None  # reuse
    assert len(store) == 0


def test_token_expires_after_120_seconds(now: list[float]) -> None:
    store = TokenStore()
    token = store.create(operation())
    now[0] += 119
    assert store.peek(token) is not None
    now[0] += 2
    assert store.peek(token) is None and store.consume(token) is None and len(store) == 0


@pytest.mark.parametrize("token", ["", "nope", "0" * 16, "../x"])
def test_unknown_token(token: str) -> None:
    store = TokenStore()
    store.create(operation())
    assert store.consume(token) is None and store.peek(token) is None
    assert len(store) == 1


def test_tokens_are_unpredictable_and_do_not_leak_the_operation_id() -> None:
    store = TokenStore()
    stored = [operation() for _ in range(50)]
    tokens = [store.create(item) for item in stored]
    assert len(set(tokens)) == 50
    assert not {item.id for item in stored} & set(tokens)


def test_peek_does_not_consume(now: list[float]) -> None:
    store = TokenStore()
    token = store.create(operation())
    assert store.peek(token) is store.peek(token)
    assert store.consume(token) is not None


def test_expired_tokens_are_purged_when_a_new_one_is_created(now: list[float]) -> None:
    store = TokenStore()
    for _ in range(5):
        store.create(operation())
    now[0] += 500
    store.create(operation())
    assert len(store._tokens) == 1


# ── propose_operation: validation ──────────────────────────────────────


@pytest.mark.asyncio
async def test_action_must_be_a_classified_tool() -> None:
    with pytest.raises(ValueError, match="must be the tool's name as listed in safety.TOOLS"):
        await propose_operation(action="rm_rf", target="x", endpoint="/api/agents/0/volumes/x")
    assert len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_endpoint_xor_executor_and_known_encoding() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        await propose_operation(action="remove_volume", target="x")
    with pytest.raises(ValueError, match="exactly one"):
        await propose_operation(action="remove_volume", target="x", endpoint="/api/agents/0/volumes/x", executor="update_project_images")
    with pytest.raises(ValueError, match="No executor named"):
        await propose_operation(action="remove_volume", target="x", executor="no_such_executor")
    with pytest.raises(ValueError, match="encoding must be"):
        await propose_operation(action="remove_volume", target="x", endpoint="/api/agents/0/volumes/x", encoding="xml")
    assert len(get_token_store()) == 0 and audit_entries() == []


# ── token mode: the proposal ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_proposal_shape_in_token_mode(mcp: FastMCP, httpx_mock: Any) -> None:
    proposal = await call_tool(mcp, "delete_volume_backup", backup_id="data")
    assert set(proposal) == {
        "status",
        "confirmation_token",
        "expires_in_seconds",
        "action",
        "target",
        "classification",
        "warning",
        "next_step",
    }
    assert proposal["status"] == "confirmation_required" and proposal["expires_in_seconds"] == 120
    assert proposal["action"] == "delete_volume_backup" and proposal["target"] == "backup:data"
    assert proposal["classification"] == "destructive"
    assert "cannot be undone" in proposal["warning"]
    assert "confirm_operation(token=" in proposal["next_step"] and "not an approval by the user" in proposal["next_step"]
    assert "operation_hash" not in proposal and "note" not in proposal
    assert httpx_mock.get_requests() == []  # nothing was sent


@pytest.mark.asyncio
async def test_write_class_gated_tool_says_what_it_is() -> None:
    """The default warning of a gated ``write`` row (the tool itself adds a preview and its own text)."""
    proposal = await propose_operation(
        action="start_all_containers",
        target="system:0",
        endpoint="/api/agents/0/system/containers",
        params={"action": "startall"},
    )
    assert proposal["classification"] == "write"
    assert proposal["warning"] == "This changes running state for everything it targets."


@pytest.mark.asyncio
async def test_extra_is_merged_but_cannot_override_the_standard_keys() -> None:
    proposal = await propose_operation(
        action="remove_volume",
        target="volume:data",
        endpoint="/api/agents/0/volumes/data",
        method="DELETE",
        warning="Deletes the volume and its data.",
        extra={"preview": {"size": "2 GB"}, "action": "something_else", "confirmation_token": "forged", "status": "done"},
    )
    assert proposal["preview"] == {"size": "2 GB"} and proposal["warning"] == "Deletes the volume and its data."
    assert proposal["action"] == "remove_volume" and proposal["status"] == "confirmation_required"
    assert proposal["confirmation_token"] != "forged" and get_token_store().peek(proposal["confirmation_token"]) is not None


@pytest.mark.asyncio
async def test_stored_operation_is_what_was_proposed() -> None:
    proposal = await propose_operation(
        action="restore_volume_backup",
        target="volume:data",
        endpoint="/api/agents/7/volumes/data/backups/b1",
        method="post",
        params={"action": "restore"},
        body={"x": 1},
        env_id="7",
    )
    stored = get_token_store().peek(proposal["confirmation_token"])
    assert stored is not None
    assert (stored.method, stored.endpoint, stored.params, stored.body, stored.env_id, stored.encoding) == (
        "POST",
        "/api/agents/7/volumes/data/backups/b1",
        {"action": "restore"},
        {"x": 1},
        "7",
        "json",
    )
    assert stored.request_line() == "POST /api/agents/7/volumes/data/backups/b1?action=restore"


# ── token mode: confirm_operation ──────────────────────────────────────


@pytest.mark.asyncio
async def test_confirm_runs_the_stored_request_once(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="DELETE", json={"success": True})
    proposal = await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {"success": True}
    assert [(r.method, r.url.path) for r in httpx_mock.get_requests()] == [("DELETE", "/api/agents/0/volumes/backups/data")]

    error = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])  # reuse
    assert error.startswith("confirm_operation failed: Invalid, used or expired confirmation token; nothing was executed.")
    assert "Call the original tool again" in error
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_confirm_with_a_wrong_token_executes_nothing(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    proposal = await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    wrong = proposal["confirmation_token"][::-1]
    error = await call_tool_error(ops_mcp, "confirm_operation", token=wrong)
    assert "nothing was executed" in error
    assert httpx_mock.get_requests() == []
    assert get_token_store().peek(proposal["confirmation_token"]) is not None  # the real one is untouched
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed"]


@pytest.mark.asyncio
async def test_confirm_with_an_expired_token_executes_nothing(ops_mcp: FastMCP, httpx_mock: Any, now: list[float]) -> None:
    proposal = await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    now[0] += 121
    error = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "expired confirmation token" in error and "120 seconds" in error
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_confirm_operation_takes_only_the_token(ops_mcp: FastMCP) -> None:
    """Regression (review finding 1): ``operation_hash`` added nothing — the token already keys the stored operation."""
    tool = await ops_mcp.get_tool("confirm_operation")
    assert list(tool.parameters["properties"]) == ["token"]
    status = await ops_mcp.get_tool("get_operation_status")
    assert list(status.parameters["properties"]) == ["token"]
    assert not hasattr(safety, "compute_operation_hash") and not hasattr(safety, "compute_resource_hash")


@pytest.mark.asyncio
async def test_get_operation_status(ops_mcp: FastMCP, now: list[float]) -> None:
    proposal = await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    now[0] += 20
    status = await call_tool(ops_mcp, "get_operation_status", token=proposal["confirmation_token"])
    assert status == {
        "valid": True,
        "expires_in_seconds": 100,
        "action": "delete_volume_backup",
        "target": "backup:data",
        "classification": "destructive",
        "request": "DELETE /api/agents/0/volumes/backups/data",
    }
    assert (await call_tool(ops_mcp, "get_operation_status", token="nope"))["valid"] is False
    assert get_token_store().peek(proposal["confirmation_token"]) is not None  # looking is not using


# ── encodings ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_multipart_operation_is_sent_as_multipart(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    """Project create is multipart-only: a JSON body would be a 422."""
    httpx_mock.add_response(url=f"{BASE}/projects", method="POST", json={"success": True, "data": {"id": "p1"}})
    proposal = await call_tool(ops_mcp, "deploy_project", compose_content="services: {a: {image: x}}\n", project_name="demo")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    request = httpx_mock.get_requests()[0]
    parts = parse_multipart(request)
    assert json.loads(parts["project"]) == {"name": "demo", "composeContent": "services: {a: {image: x}}\n"}
    assert json.loads(parts["manifest"]) == {"fileChanges": []}


@pytest.mark.asyncio
async def test_json_operation_is_sent_as_json(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", json={"success": True})
    proposal = await call_tool(ops_mcp, "trigger_upgrade")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    request = httpx_mock.get_requests()[0]
    assert request.headers["content-type"].startswith("application/json")
    assert json.loads(request.content) == {"environmentIds": ["0"]}


@pytest.mark.asyncio
async def test_stream_operation_is_parsed_and_its_failure_is_an_error(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    ok = b'{"activityId":"a1","type":"activity"}\n{"log":"working"}\n{"done":true}\n'
    httpx_mock.add_response(method="POST", content=ok)
    first = await propose_operation(action="trigger_upgrade", target="system:0", endpoint="/api/agents/0/system/upgrade", encoding="stream")
    result = await call_tool(ops_mcp, "confirm_operation", token=first["confirmation_token"])
    assert result == {"success": True, "logs": ["working"], "activityId": "a1", "done": True}

    httpx_mock.add_response(method="POST", content=b'{"log":"pulling"}\n{"error":"upgrade failed"}\n{"done":true}\n')
    second = await propose_operation(
        action="trigger_upgrade", target="system:0", endpoint="/api/agents/0/system/upgrade", encoding="stream"
    )
    error = await call_tool_error(ops_mcp, "confirm_operation", token=second["confirmation_token"])
    assert error.startswith(
        "trigger_upgrade failed: POST /api/agents/0/system/upgrade: Arcane reported that the action failed: upgrade failed."
    )

    results = audit_entries("operation_result")
    assert [entry["success"] for entry in results] == [True, False]
    assert results[0]["result"]["activityId"] == "a1" and "error" not in results[0]
    assert "upgrade failed" in results[1]["error"] and "result" not in results[1]


# ── audit trail of the token flow ──────────────────────────────────────


@pytest.mark.asyncio
async def test_token_flow_writes_proposed_approved_result(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="DELETE", json={"success": True})
    proposal = await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])

    proposed, approved, result = audit_entries()
    assert [proposed["event"], approved["event"], result["event"]] == ["operation_proposed", "operation_approved", "operation_result"]
    assert len({proposed["op"], approved["op"], result["op"]}) == 1  # one operation
    for entry in (proposed, approved, result):
        assert (entry["action"], entry["target"], entry["env_id"], entry["classification"]) == (
            "delete_volume_backup",
            "backup:data",
            "0",
            "destructive",
        )
        assert entry["mode"] == "token"
    assert proposed["request"] == "DELETE /api/agents/0/volumes/backups/data"
    assert approved["approved_by"] == "agent (confirm_operation)"
    assert result["success"] is True and isinstance(result["duration_ms"], int) and result["result"] == {"success": True}
    # the confirmation token itself is never logged
    assert proposal["confirmation_token"] not in json.dumps(audit_entries())


@pytest.mark.asyncio
async def test_failed_operation_is_audited_with_its_error_and_duration(ops_mcp: FastMCP, httpx_mock: Any, now: list[float]) -> None:
    def conflict(request: Any) -> Any:
        import httpx

        now[0] += 0.25
        return httpx.Response(409, json={"detail": "volume is in use"})

    httpx_mock.add_callback(conflict)
    proposal = await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    error = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert error.startswith("delete_volume_backup failed: DELETE /api/agents/0/volumes/backups/data failed: HTTP 409: volume is in use.")
    result = audit_entries("operation_result")[-1]
    assert result["success"] is False and result["duration_ms"] == 250
    assert result["error"] == "DELETE /api/agents/0/volumes/backups/data failed: HTTP 409: volume is in use."


@pytest.mark.asyncio
async def test_audit_holds_summaries_not_bodies_or_logs(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    """Regression (review finding 3): ``log_result`` wrote whole responses — entire build logs — to the file."""
    lines = [json.dumps({"log": f"step {i} " + "x" * 300}) for i in range(3000)] + ['{"done":true}']
    httpx_mock.add_response(method="POST", content="\n".join(lines).encode())
    compose = "services:\n  app:\n    image: nginx\n    environment:\n      DB_PASSWORD: hunter2\n" + "# pad\n" * 5000
    proposal = await propose_operation(
        action="update_project",
        target="p1",
        endpoint="/api/agents/0/projects/p1",
        method="POST",
        body={"composeContent": compose, "registryToken": "tok-123"},
        encoding="stream",
    )
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    entries = audit_entries()
    text = json.dumps(entries)
    assert len(text) < 6000, len(text)
    assert "hunter2" not in text and "tok-123" not in text
    result = entries[-1]["result"]
    assert result["logs"][0].startswith("step 0 ") and result["logs"][-1].startswith("step 2999 ") and len(result["logs"]) == 7


@pytest.mark.asyncio
async def test_a_stored_operation_carries_no_credential(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    """Phase 5: an operation is a request line and a body; the token store never holds a credential to replay."""
    assert "agent_token" not in {f.name for f in dataclasses.fields(Operation)}
    httpx_mock.add_response(method="DELETE", json={"success": True})
    proposal = await call_tool(ops_mcp, "delete_volume_backup", backup_id="data", env_id="env-remote")
    await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    request = httpx_mock.get_requests()[-1]
    assert request.url.path == "/api/agents/env-remote/volumes/backups/data"
    assert request.headers["X-Api-Key"] == "test-key-abc123" and "X-Arcane-Agent-Token" not in request.headers
    assert "test-key-abc123" not in json.dumps(audit_entries()) and "test-key-abc123" not in json.dumps(proposal)


# ── changes made by ungated tools ──────────────────────────────────────


@pytest.mark.asyncio
async def test_ungated_write_is_audited_as_a_direct_operation(mcp: FastMCP, httpx_mock: Any) -> None:
    """HERMES item 5: restart_container & co. wrote no audit entry at all."""
    httpx_mock.add_response(method="POST", json={"success": True, "data": {"message": "restarted"}})
    await call_tool(mcp, "restart_container", container="web", env_id="3")
    (entry,) = audit_entries()
    assert entry["event"] == "operation_result" and entry["mode"] == "direct"
    assert (entry["action"], entry["env_id"], entry["classification"], entry["success"]) == ("restart_container", "3", "write", True)
    assert entry["arguments"] == {"container": "web", "timeout": 10} and isinstance(entry["duration_ms"], int)
    assert entry["request"] == "POST /api/agents/3/containers/web?action=restart"
    assert entry["result"] == {"success": True, "data": {"message": "restarted"}}


@pytest.mark.asyncio
async def test_failed_ungated_write_is_audited_too(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", status_code=404, json={"detail": "container not found"})
    await call_tool_error(mcp, "start_container", container="ghost")
    (entry,) = audit_entries()
    assert entry["success"] is False and entry["mode"] == "direct" and "result" not in entry
    assert entry["error"] == "POST /api/agents/0/containers/ghost failed: HTTP 404: container not found."


@pytest.mark.asyncio
async def test_reads_and_dry_runs_are_not_audited(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True, "data": {"running": 1}}, is_reusable=True)  # the dry run reads the image list
    await call_tool(ops_mcp, "get_container_counts")
    await call_tool(ops_mcp, "prune_images", dry_run=True)
    await call_tool(ops_mcp, "read_audit_log")
    assert audit_entries() == []


@pytest.mark.asyncio
async def test_gated_tool_is_audited_once_not_also_as_direct(ops_mcp: FastMCP) -> None:
    await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    assert [(entry["event"], entry["mode"]) for entry in audit_entries()] == [("operation_proposed", "token")]


# ── executors ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_executor_result_with_success_false_is_returned_and_audited_as_failed(ops_mcp: FastMCP) -> None:
    """Decision: a multi-step operation that ran and reports failure stays a result (it says which steps happened)."""

    async def partial(args: dict[str, Any]) -> Any:
        return {"success": False, "stage": "redeploy", "error": "step 2 failed", "pull": {"success": True}}

    register_executor("test_partial", partial)
    proposal = await propose_operation(
        action="update_project_images", target="p1", executor="test_partial", executor_args={"project_id": "p1"}
    )
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {"success": False, "stage": "redeploy", "error": "step 2 failed", "pull": {"success": True}}
    entry = audit_entries("operation_result")[-1]
    assert entry["success"] is False and entry["error"] == "step 2 failed" and entry["result"]["stage"] == "redeploy"
    assert audit_entries("operation_proposed")[0]["request"] == "steps: test_partial"


@pytest.mark.asyncio
async def test_executor_exception_is_an_mcp_error_and_audited(ops_mcp: FastMCP) -> None:
    async def exploding(args: dict[str, Any]) -> Any:
        raise RuntimeError("exploded")

    register_executor("test_exploding", exploding)
    proposal = await propose_operation(action="update_project_images", target="p1", executor="test_exploding")
    error = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert error == "update_project_images failed: RuntimeError: exploded"
    assert audit_entries("operation_result")[-1]["success"] is False


# ── read_audit_log ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_read_audit_log_returns_the_newest_entries(ops_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", json={"success": True}, is_reusable=True)
    for index in range(6):
        await call_tool(ops_mcp, "start_container", container=f"c{index}")
    await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    result = await call_tool(ops_mcp, "read_audit_log", lines=3)
    assert result["returned"] == 3 and result["log"].endswith("audit.log")
    assert [entry.get("arguments", {}).get("container") for entry in result["items"]] == ["c4", "c5", None]
    proposed = await call_tool(ops_mcp, "read_audit_log", lines=50, event_type="operation_proposed")
    assert proposed["returned"] == 1 and proposed["items"][0]["action"] == "delete_volume_backup"
    assert "lines must be" in await call_tool_error(ops_mcp, "read_audit_log", lines=0)


@pytest.mark.asyncio
async def test_read_audit_log_says_when_the_log_goes_to_stderr(
    ops_mcp: FastMCP, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from arcane_mcp import audit

    monkeypatch.setenv(audit.ENV_VAR, "stderr")
    audit.reset_audit_log()
    await call_tool(ops_mcp, "delete_volume_backup", backup_id="data")
    result = await call_tool(ops_mcp, "read_audit_log")
    assert result["log"] == "stderr" and result["items"] == [] and "standard error" in result["note"]
    captured = capsys.readouterr()
    assert captured.out == ""  # never stdout: it carries the MCP stdio transport
    assert '"event": "operation_proposed"' in captured.err
