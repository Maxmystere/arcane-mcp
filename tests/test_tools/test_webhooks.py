"""Tests for webhook tools."""

from __future__ import annotations

import json
from typing import Any

import pytest

from arcane_mcp import budget
from arcane_mcp.safety import get_token_store
from tests.conftest import call_tool, call_tool_error, register_operations
from tests.spec_utils import load_spec

BASE = "http://localhost:3552"
WEBHOOKS = f"{BASE}/api/agents/0/webhooks"


def request_body(request: Any) -> Any:
    """Decode a mocked request's JSON body (httpx.Request has no ``.json()``)."""
    return json.loads(request.content)


@pytest.mark.asyncio
async def test_trigger_webhook_removed_in_v3(mcp: Any, httpx_mock: Any) -> None:
    """trigger_webhook is a notice in v3: it must not issue any request."""
    result = await call_tool_error(mcp, "trigger_webhook", token="tok_abc", action="deploy")
    assert "removed in Arcane v3" in result and "do not retry" in result
    assert "tok_abc" not in result  # the hook token is a credential: never echoed
    assert httpx_mock.get_requests() == []


def full_webhook(index: int, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"0e0e0e0e-0000-4000-8000-{index:012d}",
        "name": f"hook-{index}",
        "targetType": "project",
        "targetId": f"0a0a0a0a-0000-4000-8000-{index:012d}",
        "targetName": f"stack{index}",
        "actionType": "redeploy",
        "enabled": index % 2 == 0,
        "createdAt": "2026-01-01T00:00:00Z",
        "lastTriggeredAt": "2026-02-01T00:00:00Z",
        "tokenPrefix": f"arc_wh_{index:04d}",
    }
    record.update(overrides)
    return record


SIXTY = [full_webhook(i) for i in range(60)]


def test_list_webhooks_endpoint_has_no_query_parameters_in_the_v311_spec() -> None:
    """Not paginated and not filterable: nothing may be sent, so the tool exposes only limit/start/detail."""
    assert load_spec().query_params("GET", "/agents/{id}/webhooks") == set()


@pytest.mark.asyncio
async def test_list_webhooks_arguments(mcp: Any) -> None:
    tool = await mcp.get_tool("list_webhooks")
    assert set(tool.parameters["properties"]) == {"env_id", "limit", "start", "detail", "agent_token"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{}, {"limit": 5, "start": 10}, {"detail": True}])
async def test_list_webhooks_sends_no_query_parameters(mcp: Any, httpx_mock: Any, kwargs: dict[str, Any]) -> None:
    """Regression: the tool used to send ``start`` / ``limit``, which the endpoint does not have."""
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": SIXTY})
    await call_tool(mcp, "list_webhooks", **kwargs)
    requests = httpx_mock.get_requests()
    assert len(requests) == 1
    assert requests[0].url.path == "/api/agents/0/webhooks"
    assert requests[0].url.query == b""


@pytest.mark.asyncio
async def test_list_webhooks_is_compact_by_default(mcp: Any, httpx_mock: Any) -> None:
    rows = [
        SIXTY[0],
        full_webhook(1, targetName="", lastTriggeredAt=None),
        full_webhook(2, targetType="updater", targetId="", targetName="", actionType="run"),
        {},
    ]
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": rows})
    result = await call_tool(mcp, "list_webhooks")
    assert result["items"] == [
        {
            "id": "0e0e0e0e-0000-4000-8000-000000000000",
            "name": "hook-0",
            "targetType": "project",
            "targetName": "stack0",
            "actionType": "redeploy",
            "enabled": True,
            "lastTriggeredAt": "2026-02-01T00:00:00Z",
        },
        {
            "id": "0e0e0e0e-0000-4000-8000-000000000001",
            "name": "hook-1",
            "targetType": "project",
            "targetId": "0a0a0a0a-0000-4000-8000-000000000001",
            "actionType": "redeploy",
            "enabled": False,
        },
        {
            "id": "0e0e0e0e-0000-4000-8000-000000000002",
            "name": "hook-2",
            "targetType": "updater",
            "actionType": "run",
            "enabled": True,
            "lastTriggeredAt": "2026-02-01T00:00:00Z",
        },
        {},
    ]
    assert (result["total"], result["returned"], result["start"], result["limit"], result["has_more"]) == (4, 4, 0, 50, False)
    assert "next_start" not in result
    assert "data" not in result and "pagination" not in result


@pytest.mark.asyncio
async def test_list_webhooks_accepts_a_bare_array(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json=[SIXTY[0]])
    result = await call_tool(mcp, "list_webhooks")
    assert (result["total"], [item["name"] for item in result["items"]]) == (1, ["hook-0"])


@pytest.mark.asyncio
async def test_list_webhooks_window_is_cut_client_side(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": SIXTY})
    result = await call_tool(mcp, "list_webhooks", limit=10, start=20)
    assert [item["name"] for item in result["items"]] == [f"hook-{i}" for i in range(20, 30)]
    assert (result["total"], result["returned"], result["has_more"], result["next_start"]) == (60, 10, True, 30)

    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": SIXTY})
    last = await call_tool(mcp, "list_webhooks", limit=10, start=55)
    assert (last["total"], last["returned"], last["has_more"]) == (60, 5, False)
    assert "next_start" not in last


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"limit": 0}, {"start": -1}])
async def test_list_webhooks_bad_paging_is_an_error_without_a_request(mcp: Any, httpx_mock: Any, kwargs: dict[str, int]) -> None:
    result = await call_tool_error(mcp, "list_webhooks", **kwargs)
    assert "failed: " in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_list_webhooks_detail_returns_the_full_records(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": SIXTY[:2]})
    result = await call_tool(mcp, "list_webhooks", detail=True)
    assert result["items"] == SIXTY[:2]


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
async def test_list_webhooks_never_returns_token_material(mcp: Any, httpx_mock: Any, detail: bool) -> None:
    """v3.1.1 lists only a masked ``tokenPrefix``; if a server ever sent more, it must not be passed on."""
    leaky = full_webhook(0, token="arc_wh_RAWTOKEN", tokenHash="HASHHASH", secret="SIGNINGSECRET")
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": [leaky, "not-a-record"]})
    result = await call_tool(mcp, "list_webhooks", detail=detail)
    text = json.dumps(result)
    for secret in ("RAWTOKEN", "HASHHASH", "SIGNINGSECRET"):
        assert secret not in text
    assert ("tokenPrefix" in result["items"][0]) is detail
    assert result["items"][0]["name"] == "hook-0"
    assert result["items"][1] == "not-a-record"


@pytest.mark.asyncio
async def test_list_webhooks_detail_is_cut_to_the_budget(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_webhook(i, name="n" * 600) for i in range(60)]
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": rows})
    result = await call_tool(mcp, "list_webhooks", limit=60, detail=True)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 0 < result["returned"] < 60


@pytest.mark.asyncio
async def test_create_webhook_sends_v3_body(mcp: Any, httpx_mock: Any) -> None:
    """create_webhook posts a Webhook body (targetType/actionType), not a url."""
    httpx_mock.add_response(
        url=WEBHOOKS,
        method="POST",
        json={"id": "w3", "token": "wh_tok", "name": "deploy"},
    )
    result = await call_tool(
        mcp,
        "create_webhook",
        name="deploy",
        target_type="container",
        action_type="restart",
        target_id="abc123",
    )
    assert result["token"] == "wh_tok"

    body = request_body(httpx_mock.get_request())
    assert body == {
        "name": "deploy",
        "targetType": "container",
        "actionType": "restart",
        "targetId": "abc123",
    }


@pytest.mark.asyncio
async def test_update_webhook_uses_patch(mcp: Any, httpx_mock: Any) -> None:
    """update_webhook PATCHes the webhook's enabled flag."""
    httpx_mock.add_response(
        url=f"{WEBHOOKS}/w1",
        method="PATCH",
        json={"id": "w1", "enabled": False},
    )
    result = await call_tool(mcp, "update_webhook", webhook_id="w1", enabled=False)
    assert result["enabled"] is False
    assert request_body(httpx_mock.get_request()) == {"enabled": False}


@pytest.mark.asyncio
async def test_delete_webhook_proposes_without_request(mcp: Any, httpx_mock: Any) -> None:
    """delete_webhook returns a token and sends nothing."""
    ops_mcp = register_operations(mcp)
    result = await call_tool(ops_mcp, "delete_webhook", webhook_id="w1")
    assert result["action"] == "delete_webhook"
    assert result["confirmation_token"]
    assert httpx_mock.get_requests() == []


# ── path safety ──


@pytest.mark.asyncio
async def test_delete_webhook_traversal_cannot_leave_webhooks_route(mcp: Any, httpx_mock: Any) -> None:
    """Before the fix: ``delete_webhook("../containers/abc")`` confirmed as ``DELETE /api/agents/0/containers/abc``."""
    ops_mcp = register_operations(mcp)
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "webhook not found"})
    proposal = await call_tool(ops_mcp, "delete_webhook", webhook_id="up/containers/abc")
    assert proposal["target"] == "up/containers/abc"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry["endpoint"] == "/api/agents/0/webhooks/up%2Fcontainers%2Fabc"

    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/api/agents/0/webhooks/up%2Fcontainers%2Fabc"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("webhook_id", "raw_path"),
    [
        ("a/b", b"/api/agents/0/webhooks/a%2Fb"),
        ("w1?x=1", b"/api/agents/0/webhooks/w1%3Fx%3D1"),
        ("données", b"/api/agents/0/webhooks/donn%C3%A9es"),
    ],
)
async def test_update_webhook_encodes_id(mcp: Any, httpx_mock: Any, webhook_id: str, raw_path: bytes) -> None:
    httpx_mock.add_response(method="PATCH", status_code=404, json={"detail": "webhook not found"})
    result = await call_tool_error(mcp, "update_webhook", webhook_id=webhook_id, enabled=False)
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path
    assert request_body(request) == {"enabled": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("webhook_id", ["..", ".", "", "%2e%2e", "%252e%252e"])
@pytest.mark.parametrize("tool", ["update_webhook", "delete_webhook"])
async def test_webhook_tools_reject_dot_and_empty_ids(mcp: Any, httpx_mock: Any, tool: str, webhook_id: str) -> None:
    """Dot/empty ids are refused: error result, no token, no request."""
    kwargs: dict[str, Any] = {"webhook_id": webhook_id}
    if tool == "update_webhook":
        kwargs["enabled"] = True
    tokens_before = len(get_token_store())
    result = await call_tool_error(mcp, tool, **kwargs)
    assert "failed: " in result
    assert "Invalid path segment" in result
    assert len(get_token_store()) == tokens_before
    assert httpx_mock.get_requests() == []
