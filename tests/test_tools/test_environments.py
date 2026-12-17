"""Tests for environment (agent) tools against the Arcane v3 routes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from arcane_mcp.safety import get_token_store
from tests.conftest import audit_entries, call_tool, call_tool_error, register_operations
from tests.spec_utils import load_spec

BASE = "http://localhost:3552/api/agents"


@pytest.fixture
def ops_mcp(mcp: Any) -> Any:
    """MCP instance with the safety tools registered (for confirm_operation)."""
    return register_operations(mcp)


@pytest.mark.asyncio
async def test_list_environments(mcp: Any, httpx_mock: Any) -> None:
    """list_environments reads the paginated agent collection."""
    httpx_mock.add_response(
        url=BASE,
        method="GET",
        match_params={"start": "0", "limit": "50"},
        json={
            "data": [{"id": "0", "name": "local"}, {"id": "uuid-1", "name": "remote"}],
            "pagination": {"hasNextPage": False, "totalItems": 2},
            "success": True,
        },
    )
    result = await call_tool(mcp, "list_environments")
    assert result["items"] == [{"id": "0", "name": "local"}, {"id": "uuid-1", "name": "remote"}]
    assert result["total"] == 2 and result["returned"] == 2 and result["has_more"] is False

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents"
    assert dict(request.url.params) == {"start": "0", "limit": "50"}


ENVIRONMENT_FILTERS = {"search": "nas", "environment_type": "agent,websocket", "sort": "name", "order": "desc"}
ENVIRONMENT_API_NAMES = {"environment_type": "type"}

FULL_ENVIRONMENT: dict[str, Any] = {
    "id": "5f0c1c8e-1111-4222-8333-444455556666",
    "name": "nas",
    "apiUrl": "https://nas.example:3553",
    "status": "online",
    "enabled": True,
    "connected": False,
    "agentTransport": "websocket",
    "lastSeen": "2026-12-14T08:00:00Z",
    "lastHeartbeat": "2026-12-14T08:00:00Z",
    "agentCapabilities": ["exec", "stats"],
    "agentHost": {"hostname": "nas", "os": "linux", "kernel": "6.12", "cpus": 8},
    "agentMTLSCertificate": {"subject": "CN=nas", "notAfter": "2027-01-01T00:00:00Z", "fingerprint": "ab" * 32},
    "agentTunnelStats": {"bytesIn": 1, "bytesOut": 2},
    "agentSessionId": "session-1",
}


@pytest.mark.parametrize("param", ["search", "type", "sort", "order", "start", "limit"])
def test_every_list_environments_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", "/agents", param)


def test_list_environments_exposes_every_filter_the_spec_has() -> None:
    sent = {ENVIRONMENT_API_NAMES.get(name, name) for name in ENVIRONMENT_FILTERS}
    assert set(load_spec().query_params("GET", "/agents")) == {*sent, "start", "limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), list(ENVIRONMENT_FILTERS.items()))
async def test_each_environment_filter_reaches_the_query_string(mcp: Any, httpx_mock: Any, argument: str, value: str) -> None:
    httpx_mock.add_response(json={"data": [], "pagination": {"hasNextPage": False, "totalItems": 0}})
    await call_tool(mcp, "list_environments", **{argument: value})
    params = dict(httpx_mock.get_requests()[0].url.params)
    assert params == {ENVIRONMENT_API_NAMES.get(argument, argument): value, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_list_environments_compact_and_detail(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(
        json={"data": [FULL_ENVIRONMENT, {}], "pagination": {"hasNextPage": False, "totalItems": 2}},
        is_reusable=True,
    )
    compact = await call_tool(mcp, "list_environments")
    assert compact["items"] == [
        {
            "id": FULL_ENVIRONMENT["id"],
            "name": "nas",
            "apiUrl": "https://nas.example:3553",
            "status": "online",
            "enabled": True,
            "connected": False,
            "agentTransport": "websocket",
            "lastSeen": "2026-12-14T08:00:00Z",
        },
        {},
    ]
    detail = await call_tool(mcp, "list_environments", detail=True)
    assert detail["items"] == [FULL_ENVIRONMENT, {}]


@pytest.mark.asyncio
async def test_list_environments_paging(mcp: Any, httpx_mock: Any) -> None:
    """limit/start are forwarded; has_more and next_start tell the agent how to go on."""
    httpx_mock.add_response(
        url=BASE,
        method="GET",
        match_params={"start": "2", "limit": "1"},
        json={"data": [{"id": "uuid-3"}], "pagination": {"hasNextPage": True, "totalItems": 5}, "success": True},
    )
    result = await call_tool(mcp, "list_environments", limit=1, start=2)
    assert result == {"total": 5, "returned": 1, "start": 2, "limit": 1, "has_more": True, "next_start": 3, "items": [{"id": "uuid-3"}]}
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_list_environments_detail_is_cut_to_the_budget(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_MAX_RESPONSE_CHARS", "1500")
    rows = [{**FULL_ENVIRONMENT, "id": f"env-{i}"} for i in range(20)]
    httpx_mock.add_response(json={"data": rows, "pagination": {"hasNextPage": False, "totalItems": 20}})
    result = await call_tool(mcp, "list_environments", detail=True)
    assert result["truncated"] is True
    assert 0 < result["returned"] < 20
    assert "Filters: search, environment_type" in result["hint"]


@pytest.mark.asyncio
async def test_list_environments_rejects_a_bad_limit(mcp: Any, httpx_mock: Any) -> None:
    result = await call_tool_error(mcp, "list_environments", limit=0)
    assert "limit" in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_get_environment(mcp: Any, httpx_mock: Any) -> None:
    """get_environment wraps the agent in a credential-sensitive envelope."""
    httpx_mock.add_response(
        url=f"{BASE}/0",
        method="GET",
        json={"id": "0", "name": "local"},
    )
    result = await call_tool(mcp, "get_environment", env_id="0")
    assert result["secrets_redacted"] == 0 and "classification" not in result
    assert result["data"]["id"] == "0"


@pytest.mark.asyncio
async def test_create_environment_sends_the_fields_the_spec_has(mcp: Any, httpx_mock: Any) -> None:
    """Regression: the tool sent ``apiUrl`` (read-only) and ``accessToken`` (not a field: 422) — taken from the model."""
    created = {"id": "new-uuid", "name": "staging", "apiUrl": "agent://staging", "status": "pending", "enabled": True}
    httpx_mock.add_response(url=BASE, method="POST", json={"success": True, "data": created})
    result = await call_tool(mcp, "create_environment", name="staging")
    assert result["data"] == created

    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents"
    body = json.loads(request.content)
    assert body == {"name": "staging", "enabled": True}
    writable = {name for name, schema in load_spec().schema("Environment")["properties"].items() if not schema.get("readOnly")}
    assert set(body) <= writable == {"name", "enabled"}
    assert audit_entries("operation_result")[-1]["request"] == "POST /api/agents"


@pytest.mark.asyncio
async def test_create_environment_can_start_disabled(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=BASE, method="POST", json={"success": True, "data": {"id": "e2"}})
    await call_tool(mcp, "create_environment", name="spare", enabled=False)
    assert json.loads(httpx_mock.get_requests()[0].content) == {"name": "spare", "enabled": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["create_environment", "update_environment"])
async def test_environment_tools_take_no_url_and_no_token(mcp: Any, tool_name: str) -> None:
    """Phase 5: an access token is issued by Arcane during pairing; it is never a tool argument."""
    properties = (await mcp.get_tool(tool_name)).parameters["properties"]
    assert set(properties) == ({"name", "enabled"} if tool_name == "create_environment" else {"env_id", "name", "enabled"})
    assert all(schema.get("description") for schema in properties.values())


@pytest.mark.asyncio
async def test_update_environment_uses_patch(mcp: Any, httpx_mock: Any) -> None:
    """update_environment sends a partial PATCH, not a PUT, and only what was given."""
    httpx_mock.add_response(url=f"{BASE}/e1", method="PATCH", json={"id": "e1", "name": "renamed"}, is_reusable=True)
    result = await call_tool(mcp, "update_environment", env_id="e1", name="renamed")
    assert result["name"] == "renamed"
    await call_tool(mcp, "update_environment", env_id="e1", enabled=False)
    await call_tool(mcp, "update_environment", env_id="e1", name="nas", enabled=True)

    requests = httpx_mock.get_requests()
    assert [request.method for request in requests] == ["PATCH"] * 3  # no lookup, no confirmation: both changes are reversible
    assert [json.loads(request.content) for request in requests] == [
        {"name": "renamed"},
        {"enabled": False},
        {"name": "nas", "enabled": True},
    ]
    entries = audit_entries("operation_result")
    assert [entry["mode"] for entry in entries] == ["direct"] * 3 and entries[1]["arguments"] == {"enabled": False}


@pytest.mark.asyncio
async def test_update_environment_refuses_to_switch_the_local_host(mcp: Any, httpx_mock: Any) -> None:
    """Arcane ignores ``enabled`` for environment 0 and answers 200; the tool says so instead of reporting a change."""
    error = await call_tool_error(mcp, "update_environment", env_id="0", enabled=False)
    assert "cannot be enabled or disabled" in error and "Nothing was sent" in error
    assert httpx_mock.get_requests() == []
    httpx_mock.add_response(url=f"{BASE}/0", method="PATCH", json={"id": "0", "name": "home"})
    assert (await call_tool(mcp, "update_environment", env_id="0", name="home"))["name"] == "home"


@pytest.mark.asyncio
async def test_remove_environment_needs_confirm(mcp: Any, httpx_mock: Any) -> None:
    """remove_environment returns a proposal and touches no endpoint."""
    result = await call_tool(mcp, "remove_environment", env_id="0")
    assert result["action"] == "remove_environment"
    assert result["target"] == "0"
    assert result["classification"] == "destructive"
    assert result["confirmation_token"]
    assert "warning" in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_remove_environment_confirmed(ops_mcp: Any, httpx_mock: Any) -> None:
    """remove_environment executes the DELETE after confirm_operation."""
    httpx_mock.add_response(
        url=f"{BASE}/0",
        method="DELETE",
        json={"message": "removed"},
    )
    proposal = await call_tool(ops_mcp, "remove_environment", env_id="0")
    assert httpx_mock.get_requests() == []

    result = await call_tool(
        ops_mcp,
        "confirm_operation",
        token=proposal["confirmation_token"],
    )
    assert result == {"message": "removed"}

    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.path == "/api/agents/0"
    assert request.content == b""


# ── path safety (review finding 4) ────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["get_environment", "update_environment", "remove_environment"])
@pytest.mark.parametrize("env_id", ["..", ".", "", "%2e%2e"])
async def test_environment_tools_reject_dot_and_empty_ids(mcp: Any, httpx_mock: Any, tool_name: str, env_id: str) -> None:
    """A dot/empty ID is refused — ``get_environment("..")`` used to request ``GET /api``."""
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, tool_name, env_id=env_id)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert httpx_mock.get_requests() == []
    assert len(get_token_store()) == tokens_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_id", "raw_path"),
    [
        ("up/users", b"/api/agents/up%2Fusers"),
        ("a/b", b"/api/agents/a%2Fb"),
        ("1?x=1", b"/api/agents/1%3Fx%3D1"),
    ],
)
async def test_get_environment_cannot_leave_the_agents_route(mcp: Any, httpx_mock: Any, env_id: str, raw_path: bytes) -> None:
    """Before the fix: ``get_environment("../users")`` used to send ``GET /api/users``."""
    httpx_mock.add_response(status_code=404, json={"detail": "environment not found"})
    result = await call_tool_error(mcp, "get_environment", env_id=env_id)
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path


@pytest.mark.asyncio
async def test_update_environment_without_a_change_sends_nothing(mcp: Any, httpx_mock: Any) -> None:
    assert "Nothing to update" in await call_tool_error(mcp, "update_environment", env_id="e1")
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_update_environment_encodes_hostile_id(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="PATCH", status_code=404, json={"detail": "environment not found"})
    result = await call_tool_error(mcp, "update_environment", env_id="up/users/u1", name="x")
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == b"/api/agents/up%2Fusers%2Fu1"
    assert json.loads(request.content) == {"name": "x"}


@pytest.mark.asyncio
async def test_remove_environment_replays_the_encoded_path(ops_mcp: Any, httpx_mock: Any) -> None:
    """Before the fix: ``remove_environment("../users/u1")`` confirmed into ``DELETE /api/users/u1``."""
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "environment not found"})
    proposal = await call_tool(ops_mcp, "remove_environment", env_id="up/users/u1")
    assert proposal["target"] == "up/users/u1"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == "/api/agents/up%2Fusers%2Fu1"

    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/api/agents/up%2Fusers%2Fu1"
