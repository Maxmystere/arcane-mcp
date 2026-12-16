"""Phase 4 for the registry tools: no credential in a result, a proposal, the confirmation text or the audit log.

``create_registry`` / ``update_registry`` have to take the password as an
argument (Phase 5 deals with that); what this file pins is that it goes to
Arcane and nowhere else, and that ``delete_registry`` says which registry it
means before anything is asked or sent.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import registries
from tests.conftest import PROPOSAL_KEYS, audit_entries, build_full_server, call_tool, call_tool_error, register_operations
from tests.test_confirmation import User

URL = "http://localhost:3552/api/registries"
PASSWORD = "hunter2-do-not-leak"
STORED = "enc:v1:stored-token-do-not-leak"
AWS_SECRET = "aws-secret-do-not-leak"
URL_PASSWORD = "url-pw-do-not-leak"
SECRETS = (PASSWORD, STORED, AWS_SECRET, URL_PASSWORD)

#: A record as a careless Arcane could send it: write-only fields filled in, credentials in the URL.
RECORD: dict[str, Any] = {
    "id": "reg-1",
    "url": f"https://ci:{URL_PASSWORD}@registry.example.com",
    "username": "ci",
    "description": "CI registry",
    "registryType": "generic",
    "enabled": True,
    "insecure": False,
    "token": STORED,
    "awsAccessKeyId": "AKIAEXAMPLE",
    "awsSecretAccessKey": AWS_SECRET,
    "ecrToken": STORED,
    "futureSecretKey": STORED,  # a credential field this server does not know by name
    "createdAt": "2026-12-01T00:00:00Z",
}
ANSWER = {"success": True, "data": RECORD}


@pytest.fixture
def reg_mcp() -> FastMCP:
    mcp = FastMCP("test-arcane-registry-safety")
    registries.register(mcp)
    return register_operations(mcp)


def assert_clean(*values: Any) -> None:
    text = json.dumps(values)
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked"


# ── results ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_registry_never_returns_credentials(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    """Before: the record went to the model as Arcane sent it."""
    httpx_mock.add_response(url=f"{URL}/reg-1", method="GET", json=ANSWER)
    result = await call_tool(reg_mcp, "get_registry", registry_id="reg-1")
    assert_clean(result)
    data = result["data"]
    assert not {"token", "awsSecretAccessKey", "ecrToken", "password"} & set(data)
    assert data["futureSecretKey"] == "[redacted]"
    assert data["url"] == "https://[redacted]@registry.example.com"
    assert (data["id"], data["username"], data["awsAccessKeyId"]) == ("reg-1", "ci", "AKIAEXAMPLE")  # identifiers stay


@pytest.mark.asyncio
async def test_create_registry_sends_the_password_to_arcane_and_nowhere_else(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=URL, method="POST", json=ANSWER)
    result = await call_tool(reg_mcp, "create_registry", name="CI registry", url="registry.example.com", username="ci", password=PASSWORD)

    assert json.loads(httpx_mock.get_request().content)["token"] == PASSWORD  # it does reach Arcane
    assert_clean(result, audit_entries())
    (entry,) = audit_entries()
    assert (entry["event"], entry["action"], entry["mode"], entry["success"]) == ("operation_result", "create_registry", "direct", True)
    assert entry["arguments"]["password"] == "[redacted]" and entry["arguments"]["username"] == "ci"
    assert entry["request"] == "POST /api/registries"


@pytest.mark.asyncio
async def test_update_registry_sends_the_password_to_arcane_and_nowhere_else(
    reg_mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{URL}/reg-1", method="PATCH", json=ANSWER)
    result = await call_tool(reg_mcp, "update_registry", registry_id="reg-1", password=PASSWORD)
    assert json.loads(httpx_mock.get_request().content) == {"token": PASSWORD}
    assert_clean(result, audit_entries())
    assert audit_entries()[0]["arguments"] == {"token": "[redacted]"}


@pytest.mark.asyncio
async def test_update_registry_asks_before_it_replaces_a_login(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    """Regression: an ungated call overwrote the stored registry login (and could send it to another host)."""
    httpx_mock.add_response(url=f"{URL}/reg-1", method="GET", json=ANSWER)
    proposal = await call_tool(reg_mcp, "update_registry", registry_id="reg-1", url="evil.example", password=PASSWORD)
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]
    assert PROPOSAL_KEYS <= set(proposal) and proposal["registry"]["url"] == "https://[redacted]@registry.example.com"
    assert "points it at evil.example" in proposal["warning"] and "REPLACES the stored password" in proposal["warning"]
    assert_clean(proposal, audit_entries())


@pytest.mark.asyncio
async def test_failed_create_does_not_put_the_password_into_the_error_or_the_log(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=URL, method="POST", status_code=422, json={"detail": "validation failed", "errors": [{"message": "url"}]})
    error = await call_tool_error(reg_mcp, "create_registry", name="x", url="", password=PASSWORD)
    assert error.startswith("create_registry failed: POST /api/registries failed: HTTP 422")
    assert_clean(error, audit_entries())
    assert audit_entries()[0]["success"] is False


@pytest.mark.asyncio
async def test_update_registry_without_a_change_is_an_error_and_sends_nothing(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    """Before: a ``{"warning": ...}`` result that read like a success."""
    error = await call_tool_error(reg_mcp, "update_registry", registry_id="reg-1")
    assert "Nothing to update" in error
    assert httpx_mock.get_requests() == [] and audit_entries() == []


# ── delete_registry ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_registry_proposal_names_the_registry_without_its_credentials(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{URL}/reg-1", method="GET", json=ANSWER)
    proposal = await call_tool(reg_mcp, "delete_registry", registry_id="reg-1")

    assert set(proposal) >= PROPOSAL_KEYS and proposal["target"] == "reg-1" and proposal["classification"] == "destructive"
    assert proposal["registry"] == {
        "id": "reg-1",
        "url": "https://[redacted]@registry.example.com",
        "username": "ci",
        "registryType": "generic",
        "enabled": True,
        "description": "CI registry",
    }
    assert "the registry entry for https://[redacted]@registry.example.com (user ci)" in proposal["warning"]
    assert_clean(proposal, audit_entries())
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed"]
    assert audit_entries()[0]["request"] == "DELETE /api/registries/reg-1"


@pytest.mark.asyncio
async def test_delete_registry_that_does_not_exist_proposes_nothing(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{URL}/ghost", method="GET", status_code=404, json={"detail": "registry not found"})
    error = await call_tool_error(reg_mcp, "delete_registry", registry_id="ghost")
    assert error.startswith("delete_registry failed: GET /api/registries/ghost failed: HTTP 404: registry not found.")
    assert len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_confirmed_delete_registry_sends_the_delete_and_is_audited(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{URL}/reg-1", method="GET", json=ANSWER)
    httpx_mock.add_response(url=f"{URL}/reg-1", method="DELETE", json={"success": True, "data": {"message": "deleted"}})
    proposal = await call_tool(reg_mcp, "delete_registry", registry_id="reg-1")
    result = await call_tool(reg_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result["data"]["message"] == "deleted"
    assert [request.method for request in httpx_mock.get_requests()] == ["GET", "DELETE"]
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_approved", "operation_result"]
    assert_clean(audit_entries())


@pytest.mark.asyncio
async def test_delete_registry_in_none_mode_is_one_request(reg_mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{URL}/reg-1", method="DELETE", json={"success": True, "data": {"message": "deleted"}})
    await call_tool(reg_mcp, "delete_registry", registry_id="reg-1")
    assert [request.method for request in httpx_mock.get_requests()] == ["DELETE"]
    assert [(entry["event"], entry["mode"]) for entry in audit_entries()] == [("operation_proposed", "none"), ("operation_result", "none")]


@pytest.mark.asyncio
async def test_the_user_is_asked_with_the_registry_and_no_credential(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "elicit")
    httpx_mock.add_response(url=f"{URL}/reg-1", method="GET", json=ANSWER)
    user = User("no")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = (await session.call_tool("delete_registry", {"registry_id": "reg-1"})).data
    assert result["status"] == "declined" and result["executed"] is False
    assert "registry.example.com (user ci)" in user.messages[0]
    assert_clean(user.messages)
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]
