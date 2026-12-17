"""Phase 4 for the registry tools: no credential in a result, a proposal, the confirmation text or the audit log.

``create_registry`` / ``update_registry`` have to take the password as an
argument (there is no other way to set it); what this file pins is that it goes to
Arcane and nowhere else, and that ``delete_registry`` says which registry it
means before anything is asked or sent.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from arcane_mcp.audit import is_secret_key
from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import registries
from tests.conftest import PROPOSAL_KEYS, audit_entries, build_full_server, call_tool, call_tool_error, register_operations
from tests.test_confirmation import User
from tests.test_spec_routes import TOOL_SCHEMAS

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


# ── Phase 5: the password argument goes to Arcane and nowhere else ─────

#: Huma's validation error for a body field quotes the offending value.
ECHO = {
    "title": "Unprocessable Entity",
    "status": 422,
    "detail": f"validation failed: token {PASSWORD} rejected",
    "errors": [{"message": "unexpected value", "location": "body.token", "value": PASSWORD}],
}


def _password_arguments() -> dict[str, list[str]]:
    schemas = {name: registries_schema for name, registries_schema in TOOL_SCHEMAS.items() if name.endswith("_registry")}
    return {name: [arg for arg in schema["properties"] if is_secret_key(arg)] for name, schema in schemas.items()}


def test_password_is_an_argument_of_the_two_tools_that_store_it_and_is_described() -> None:
    assert _password_arguments() == {
        "create_registry": ["password"],
        "update_registry": ["password"],
        "get_registry": [],
        "delete_registry": [],
        "test_registry": [],
    }
    for name in ("create_registry", "update_registry"):
        assert "never returned or logged" in TOOL_SCHEMAS[name]["properties"]["password"]["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["none", "token", "elicit"])
async def test_update_registry_password_in_every_mode(mode: str, monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    """Proposal, confirmation text, status, result and audit log of each mode — and over the wire, both representations."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", mode)
    httpx_mock.add_response(url=f"{URL}/reg-1", method="GET", json=ANSWER, is_optional=True)
    httpx_mock.add_response(url=f"{URL}/reg-1", method="PATCH", json=ANSWER)
    user = User("yes")
    seen: list[Any] = []
    async with Client(build_full_server(), elicitation_handler=user) as session:
        first = await session.call_tool("update_registry", {"registry_id": "reg-1", "username": "ci2", "password": PASSWORD})
        seen += [first.data, first.structured_content, [block.text for block in first.content]]
        if mode == "token":
            token = first.data["confirmation_token"]
            assert get_token_store().peek(token).body == {"username": "ci2", "token": PASSWORD}  # in memory only, to be sent
            for tool_name in ("get_operation_status", "confirm_operation"):
                later = await session.call_tool(tool_name, {"token": token})
                seen += [later.data, later.structured_content, [block.text for block in later.content]]
    patch = [request for request in httpx_mock.get_requests() if request.method == "PATCH"]
    assert [json.loads(request.content) for request in patch] == [{"username": "ci2", "token": PASSWORD}]  # sent exactly once
    assert_clean(seen, user.messages, audit_entries())
    assert len(user.messages) == (1 if mode == "elicit" else 0)
    results = audit_entries("operation_result")
    assert len(results) == 1 and results[0]["success"] is True
    assert audit_entries("operation_proposed")[0]["arguments"] == {"username": "ci2", "token": "[redacted]"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["create_registry", "update_registry"])
async def test_a_password_arcane_echoes_in_its_error_is_not_passed_on(
    reg_mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tool_name: str
) -> None:
    """Regression: a validation error that quotes the rejected value put the password into the MCP error, the log and the audit log."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(status_code=422, json=ECHO)
    arguments = {"name": "x", "url": "r.example"} if tool_name == "create_registry" else {"registry_id": "reg-1"}
    error = await call_tool_error(reg_mcp, tool_name, password=PASSWORD, **arguments)
    assert "HTTP 422" in error and "validation failed: token [redacted] rejected" in error
    assert_clean(error, audit_entries(), caplog.text)
    assert audit_entries("operation_result")[-1]["success"] is False


@pytest.mark.asyncio
async def test_a_failed_confirmation_does_not_reveal_the_stored_password(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{URL}/reg-1", method="GET", json=ANSWER)
    httpx_mock.add_response(url=f"{URL}/reg-1", method="PATCH", status_code=422, json=ECHO)
    proposal = await call_tool(reg_mcp, "update_registry", registry_id="reg-1", password=PASSWORD)
    error = await call_tool_error(reg_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 422" in error
    assert_clean(proposal, error, audit_entries())


@pytest.mark.asyncio
async def test_credentials_inside_a_url_argument_are_not_shown(reg_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{URL}/reg-1", method="GET", json=ANSWER)
    httpx_mock.add_response(url=URL, method="POST", json=ANSWER)
    url = f"https://ci:{PASSWORD}@registry.example.com"
    proposal = await call_tool(reg_mcp, "update_registry", registry_id="reg-1", url=url)
    assert "registry.example.com" in proposal["warning"]
    created = await call_tool(reg_mcp, "create_registry", name="x", url=url)
    assert json.loads(httpx_mock.get_requests()[-1].content)["url"] == url
    assert_clean(proposal, created, audit_entries())
