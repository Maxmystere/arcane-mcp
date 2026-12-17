"""Phase 4 for the container tools: secrets in inspect results, and the gated redeploy / update.

* ``inspect_container`` and ``list_containers(detail=True)`` mask secret-looking
  env vars and labels; ``reveal_secrets=True`` returns them and is audited
  (brief 4.7).
* ``redeploy_container`` and ``update_container`` recreate a container: they
  go through the confirmation path in every mode (brief 4.2, review finding 6)
  and say which container they mean before anything is sent.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import Client

from arcane_mcp.audit import REDACTED
from arcane_mcp.safety import SENSITIVE_WARNING, get_token_store
from tests.conftest import PROPOSAL_KEYS, audit_entries, build_full_server, call_tool, call_tool_error, register_operations
from tests.test_confirmation import User

BASE = "http://localhost:3552/api/agents/0"
FULL_ID = "4f9a1c2b3d4e" + "0" * 52
NEW_ID = "9e8d7c6b5a4f" + "1" * 52
SECRET = "hunter2-do-not-leak"

DETAILS: dict[str, Any] = {
    "id": FULL_ID,
    "name": "/radarr",
    "image": "lscr.io/linuxserver/radarr:latest",
    "state": {"status": "running", "running": True},
    "config": {
        "env": ["TZ=Europe/Berlin", f"RADARR__AUTH__APIKEY={SECRET}", f"DATABASE_URL=postgres://radarr:{SECRET}@db/radarr"],
        "cmd": ["/init"],
    },
    "labels": {"com.docker.compose.project": "media", "com.docker.compose.service": "radarr", "backup.restic.password": SECRET},
    "composeInfo": {"projectName": "media", "serviceName": "radarr"},
    "updateInfo": {"hasUpdate": True, "currentVersion": "5.1", "latestVersion": "5.2", "usedCredential": False},
    "networkSettings": {"networks": {"keycloak_default": {"ipAddress": "172.18.0.2"}}},
}


def inspect_answer(httpx_mock: Any, reference: str = "radarr", **changes: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/containers/{reference}", method="GET", json={"success": True, "data": {**DETAILS, **changes}})


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    return register_operations(mcp)


# ── inspect_container: secrets ────────────────────────────────────────


@pytest.mark.asyncio
async def test_inspect_container_masks_secret_env_vars_and_labels(mcp: Any, httpx_mock: Any) -> None:
    """Before: the API key, the database password and the label value went to the model as they were."""
    inspect_answer(httpx_mock)
    result = await call_tool(mcp, "inspect_container", container="radarr")

    assert SECRET not in str(result)
    data = result["data"]
    assert data["config"]["env"] == [
        "TZ=Europe/Berlin",
        f"RADARR__AUTH__APIKEY={REDACTED}",
        f"DATABASE_URL=postgres://{REDACTED}@db/radarr",
    ]
    assert data["labels"]["backup.restic.password"] == REDACTED
    assert data["labels"]["com.docker.compose.project"] == "media"
    assert data["networkSettings"] == DETAILS["networkSettings"]
    assert result["secrets_redacted"] == 3
    assert "redacted" in result["note"]
    assert "classification" not in result
    assert audit_entries() == []  # an ordinary read is not audited


@pytest.mark.asyncio
async def test_inspect_container_reveals_secrets_on_request_and_audits_it(mcp: Any, httpx_mock: Any) -> None:
    inspect_answer(httpx_mock)
    result = await call_tool(mcp, "inspect_container", container="radarr", reveal_secrets=True)

    assert result["classification"] == "credential_sensitive"
    assert result["warning"] == SENSITIVE_WARNING
    assert result["data"]["config"]["env"][1] == f"RADARR__AUTH__APIKEY={SECRET}"

    (entry,) = audit_entries()
    assert entry["event"] == "secrets_revealed"
    assert (entry["action"], entry["target"], entry["env_id"]) == ("inspect_container", "radarr", "0")
    assert SECRET not in str(entry)


@pytest.mark.asyncio
async def test_a_failed_reveal_is_not_audited(mcp: Any, httpx_mock: Any) -> None:
    """Nothing was disclosed, so nothing is recorded."""
    httpx_mock.add_response(method="GET", status_code=404, json={"detail": "container not found"})
    text = await call_tool_error(mcp, "inspect_container", container="ghost", reveal_secrets=True)
    assert "HTTP 404" in text
    assert audit_entries() == []


@pytest.mark.asyncio
async def test_reveal_secrets_is_off_by_default_and_described(mcp: Any) -> None:
    tool = await mcp.get_tool("inspect_container")
    schema = tool.parameters["properties"]["reveal_secrets"]
    assert schema["default"] is False
    assert "audit log" in schema["description"]
    assert tool.annotations.readOnlyHint is True  # it still changes nothing on the Arcane side


@pytest.mark.asyncio
async def test_list_containers_detail_masks_secret_labels(mcp: Any, httpx_mock: Any) -> None:
    row = {"id": FULL_ID, "names": ["/radarr"], "state": "running", "labels": {"backup.restic.password": SECRET, "tier": "media"}}
    httpx_mock.add_response(json={"success": True, "data": [row], "pagination": {"totalItems": 1, "hasNextPage": False}}, is_reusable=True)

    full = await call_tool(mcp, "list_containers", detail=True)
    assert full["items"][0]["labels"] == {"backup.restic.password": REDACTED, "tier": "media"}
    assert full["items"][0]["id"] == FULL_ID

    compact = await call_tool(mcp, "list_containers")
    assert compact["items"] == [{"id": FULL_ID[:12], "name": "radarr", "state": "running"}]


# ── redeploy_container ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_redeploy_container_proposes_and_sends_nothing(ops_mcp: Any, httpx_mock: Any) -> None:
    """Review finding 6: it used to recreate the container on the first call."""
    inspect_answer(httpx_mock)
    proposal = await call_tool(ops_mcp, "redeploy_container", container="radarr")

    assert set(proposal) >= PROPOSAL_KEYS
    assert proposal["status"] == "confirmation_required"
    assert proposal["classification"] == "destructive"
    assert proposal["target"] == FULL_ID
    assert proposal["container"] == {
        "id": FULL_ID[:12],
        "name": "radarr",
        "image": "lscr.io/linuxserver/radarr:latest",
        "state": "running",
        "project": "media",
        "service": "radarr",
    }
    assert "'radarr' (4f9a1c2b3d4e)" in proposal["warning"]
    assert SECRET not in str(proposal)
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed"]


@pytest.mark.asyncio
async def test_redeploy_container_confirmed_returns_a_compact_summary_without_secrets(ops_mcp: Any, httpx_mock: Any) -> None:
    """The endpoint answers with the new container's full details, env vars included; the tool does not pass them on."""
    inspect_answer(httpx_mock)
    httpx_mock.add_response(
        url=f"{BASE}/containers/{FULL_ID}/redeploy", method="POST", json={"success": True, "data": {**DETAILS, "id": NEW_ID}}
    )
    proposal = await call_tool(ops_mcp, "redeploy_container", container="radarr")
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])

    assert result == {
        "success": True,
        "replaced": FULL_ID[:12],
        "container": {
            "id": NEW_ID[:12],
            "name": "radarr",
            "image": "lscr.io/linuxserver/radarr:latest",
            "state": "running",
            "project": "media",
            "service": "radarr",
        },
    }
    post = httpx_mock.get_requests()[-1]
    assert (post.method, post.url.path, post.content) == ("POST", f"/api/agents/0/containers/{FULL_ID}/redeploy", b"")
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_approved", "operation_result"]
    done = audit_entries("operation_result")[-1]
    assert done["action"] == "redeploy_container" and done["target"] == FULL_ID and done["success"] is True
    assert SECRET not in str(audit_entries())


@pytest.mark.asyncio
async def test_redeploy_container_runs_at_once_in_none_mode_and_is_audited(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    inspect_answer(httpx_mock, reference="4f9a1c2b3d4e")
    httpx_mock.add_response(method="POST", json={"success": True, "data": {**DETAILS, "id": NEW_ID}})
    result = await call_tool(mcp, "redeploy_container", container="4f9a1c2b3d4e")

    assert result["success"] is True and result["container"]["id"] == NEW_ID[:12]
    assert [request.method for request in httpx_mock.get_requests()] == ["GET", "POST"]
    assert [(entry["event"], entry["mode"]) for entry in audit_entries()] == [("operation_proposed", "none"), ("operation_result", "none")]


@pytest.mark.asyncio
async def test_redeploy_container_failure_is_an_mcp_error_and_audited(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    inspect_answer(httpx_mock)
    httpx_mock.add_response(method="POST", status_code=500, json={"detail": "Failed to redeploy container: pull access denied"})
    text = await call_tool_error(mcp, "redeploy_container", container="radarr")

    assert text.startswith(f"redeploy_container failed: POST /api/agents/0/containers/{FULL_ID}/redeploy failed: HTTP 500")
    assert "pull access denied" in text
    assert len([request for request in httpx_mock.get_requests() if request.method == "POST"]) == 1  # never retried
    assert audit_entries("operation_result")[-1]["success"] is False


@pytest.mark.asyncio
async def test_redeploy_of_an_unknown_container_proposes_nothing(ops_mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="GET", status_code=404, json={"detail": "container not found"})
    text = await call_tool_error(ops_mcp, "redeploy_container", container="ghost")
    assert "HTTP 404" in text
    assert len(get_token_store()) == 0
    assert audit_entries() == []


@pytest.mark.asyncio
async def test_redeploy_container_asks_the_user_with_name_and_id(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "elicit")
    inspect_answer(httpx_mock)
    user = User("no")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = (await session.call_tool("redeploy_container", {"container": "radarr"})).data

    assert result["status"] == "declined" and result["executed"] is False
    (message,) = user.messages
    assert "Redeploy container" in message
    assert "'radarr' (4f9a1c2b3d4e)" in message
    assert "lscr.io/linuxserver/radarr:latest" in message
    assert SECRET not in message
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]


# ── update_container ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_container_proposes_with_the_pending_update(ops_mcp: Any, httpx_mock: Any) -> None:
    """Review finding 6: it used to pull and recreate on the first call."""
    inspect_answer(httpx_mock)
    proposal = await call_tool(ops_mcp, "update_container", container="radarr")

    assert proposal["status"] == "confirmation_required"
    assert proposal["classification"] == "destructive"
    assert proposal["target"] == FULL_ID
    assert proposal["container"]["name"] == "radarr"
    assert proposal["update"] == {"hasUpdate": True, "currentVersion": "5.1", "latestVersion": "5.2"}
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]

    httpx_mock.add_response(url=f"{BASE}/containers/{FULL_ID}/update", method="POST", json={"success": True, "data": {"updated": 1}})
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {"success": True, "data": {"updated": 1}}
    post = httpx_mock.get_requests()[-1]
    assert post.url.query == b"" and post.content == b""
    request_logged = audit_entries("operation_proposed")[-1]["request"]
    assert request_logged == f"POST /api/agents/0/containers/{FULL_ID}/update"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["redeploy_container", "update_container"])
async def test_descriptions_say_that_the_tool_asks(mcp: Any, tool_name: str) -> None:
    tool = await mcp.get_tool(tool_name)
    assert "Asks for confirmation." in tool.description
    assert tool.annotations.destructiveHint is True and tool.annotations.readOnlyHint is False


# ── create_container: environment values are credentials ──────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("env", [{"DB_PASSWORD": SECRET}, [f"DB_PASSWORD={SECRET}"]], ids=["map", "list"])
async def test_create_container_env_secret_reaches_arcane_only(
    mcp: Any, httpx_mock: Any, caplog: pytest.LogCaptureFixture, env: Any
) -> None:
    """The value is sent, and it is in no error text, log line or audit entry — even when Arcane quotes it back bare."""
    httpx_mock.add_response(method="POST", status_code=400, json={"detail": f"cannot start: bad value {SECRET} in environment"})
    error = await call_tool_error(mcp, "create_container", image="postgres:16", name="db", env=env)
    assert f"DB_PASSWORD={SECRET}".encode() in httpx_mock.get_requests()[0].content
    assert "HTTP 400" in error and REDACTED in error
    (entry,) = audit_entries("operation_result")
    assert entry["action"] == "create_container" and entry["success"] is False
    for text in (error, str(audit_entries()), caplog.text):
        assert SECRET not in text
