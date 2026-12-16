"""Tests for webhook tools."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client

from arcane_mcp import budget
from arcane_mcp.safety import get_token_store
from arcane_mcp.tools import webhooks
from tests.conftest import audit_entries, build_full_server, call_tool, call_tool_error, register_operations
from tests.spec_utils import load_spec
from tests.test_confirmation import User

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

RAW_TOKEN = "arc_wh_0123456789abcdef0123456789abcdef"
#: ``POST .../webhooks`` as v3.1.1 answers it (``ApiResponseWebhookCreated``).
CREATED = {
    "success": True,
    "data": {
        "id": "w3",
        "name": "deploy",
        "token": RAW_TOKEN,
        "targetType": "container",
        "actionType": "restart",
        "targetId": "abc123",
        "createdAt": "2026-12-16T10:00:00Z",
    },
}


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
async def test_list_webhooks_detail_returns_the_full_records_without_the_token_prefix(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": SIXTY[:2]})
    result = await call_tool(mcp, "list_webhooks", detail=True)
    assert result["items"] == [{key: value for key, value in row.items() if key != "tokenPrefix"} for row in SIXTY[:2]]
    assert set(result["items"][0]) == set(SIXTY[0]) - {"tokenPrefix"}


def test_token_prefix_is_the_only_secret_looking_field_of_a_listed_webhook_in_the_v311_spec() -> None:
    """What ``detail=True`` drops is decided by name (``audit.is_secret_key``): in v3.1.1 exactly ``tokenPrefix``."""
    from arcane_mcp.audit import is_secret_key

    fields = load_spec().document["components"]["schemas"]["Webhook"]["properties"]
    assert sorted(name for name in fields if is_secret_key(name)) == ["tokenPrefix"]
    created = load_spec().document["components"]["schemas"]["WebhookCreated"]["properties"]
    assert sorted(name for name in created if is_secret_key(name)) == ["token"]


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
async def test_list_webhooks_never_returns_token_material(mcp: Any, httpx_mock: Any, detail: bool) -> None:
    """Regression: ``detail=True`` passed ``tokenPrefix`` (the first characters of the token) on.

    v3.1.1 lists only that prefix; if a server ever sent more, it must not be passed on either.
    """
    leaky = full_webhook(0, tokenPrefix="arc_wh_PREFIX12", token="arc_wh_RAWTOKEN", tokenHash="HASHHASH", secret="SIGNINGSECRET")
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": [leaky, "not-a-record"]})
    result = await call_tool(mcp, "list_webhooks", detail=detail)
    text = json.dumps(result)
    for secret in ("RAWTOKEN", "HASHHASH", "SIGNINGSECRET", "PREFIX12", "arc_wh_"):
        assert secret not in text
    assert "tokenPrefix" not in result["items"][0]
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
    httpx_mock.add_response(url=WEBHOOKS, method="POST", json=CREATED)
    result = await call_tool(
        mcp,
        "create_webhook",
        name="deploy",
        target_type="container",
        action_type="restart",
        target_id="abc123",
    )
    assert result == {
        "id": "w3",
        "name": "deploy",
        "targetType": "container",
        "targetId": "abc123",
        "actionType": "restart",
        "createdAt": "2026-12-16T10:00:00Z",
        "token": RAW_TOKEN,  # the one time Arcane returns it
        "note": webhooks.TOKEN_NOTE,
    }

    body = request_body(httpx_mock.get_request())
    assert body == {
        "name": "deploy",
        "targetType": "container",
        "actionType": "restart",
        "targetId": "abc123",
    }


@pytest.mark.asyncio
async def test_create_webhook_token_is_not_written_to_the_audit_log(mcp: Any, httpx_mock: Any) -> None:
    """The created token goes to the caller once — and nowhere else."""
    httpx_mock.add_response(url=WEBHOOKS, method="POST", json=CREATED)
    await call_tool(mcp, "create_webhook", name="deploy", target_type="container", action_type="restart", target_id="abc123")
    (entry,) = audit_entries()
    assert (entry["event"], entry["action"], entry["mode"], entry["success"]) == ("operation_result", "create_webhook", "direct", True)
    assert entry["result"]["token"] == "[redacted]" and entry["result"]["id"] == "w3"
    assert RAW_TOKEN not in json.dumps(audit_entries()) and "0123456789abcdef" not in json.dumps(audit_entries())


@pytest.mark.asyncio
async def test_create_webhook_passes_an_answer_without_a_token_on_unchanged(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=WEBHOOKS, method="POST", json={"success": True, "data": {"id": "w3"}})
    result = await call_tool(mcp, "create_webhook", name="deploy", target_type="updater", action_type="run")
    assert result == {"success": True, "data": {"id": "w3"}}
    assert request_body(httpx_mock.get_request()) == {"name": "deploy", "targetType": "updater", "actionType": "run"}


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
    """delete_webhook returns a proposal that says what the hook triggers; it only reads."""
    ops_mcp = register_operations(mcp)
    hook = full_webhook(7, tokenPrefix="arc_wh_PREFIX12")
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": [SIXTY[0], hook]})
    result = await call_tool(ops_mcp, "delete_webhook", webhook_id=hook["id"])
    assert result["action"] == "delete_webhook"
    assert result["confirmation_token"]
    assert result["warning"] == (
        "Deletes webhook 'hook-7' (redeploy project stack7, disabled); "
        "its token stops working and cannot be restored (a new webhook gets a new token)."
    )
    assert result["webhook"] == {
        "id": hook["id"],
        "name": "hook-7",
        "targetType": "project",
        "targetName": "stack7",
        "actionType": "redeploy",
        "enabled": False,
        "lastTriggeredAt": "2026-02-01T00:00:00Z",
    }
    assert "PREFIX12" not in json.dumps(result)
    assert [request.method for request in httpx_mock.get_requests()] == ["GET"]


@pytest.mark.asyncio
async def test_delete_webhook_says_when_the_id_is_not_listed(mcp: Any, httpx_mock: Any) -> None:
    """Not a refusal — the DELETE answers 404 for an unknown id — but whoever approves is told."""
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": SIXTY[:3]})
    result = await call_tool(mcp, "delete_webhook", webhook_id="w1")
    assert result["confirmation_token"]
    assert result["webhook"] == "not in this environment's webhook list; check list_webhooks"
    assert result["warning"].startswith("Deletes webhook w1; its token stops working")


@pytest.mark.asyncio
async def test_delete_webhook_proposes_even_when_the_list_cannot_be_read(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=WEBHOOKS, method="GET", status_code=500, json={"detail": "failed to list webhooks"})
    result = await call_tool(mcp, "delete_webhook", webhook_id="w1")
    assert result["confirmation_token"] and "webhook" not in result


@pytest.mark.asyncio
async def test_delete_webhook_asks_the_user_and_runs_on_yes(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``elicit`` mode: the user sees what the hook does, never token material; yes deletes in the same call."""
    monkeypatch.delenv("ARCANE_MCP_CONFIRM")
    hook = full_webhook(7, tokenPrefix="arc_wh_PREFIX12")
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": [hook]})
    httpx_mock.add_response(url=f"{WEBHOOKS}/{hook['id']}", method="DELETE", json={"success": True})
    user = User("yes")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = await session.call_tool("delete_webhook", {"webhook_id": hook["id"]})
    assert result.data == {"success": True}
    assert "'hook-7' (redeploy project stack7, disabled)" in user.messages[0]
    assert "PREFIX12" not in user.messages[0] and "PREFIX12" not in json.dumps(audit_entries())
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_approved", "operation_result"]


@pytest.mark.asyncio
async def test_delete_webhook_without_confirmation_mode_is_one_request(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")
    httpx_mock.add_response(url=f"{WEBHOOKS}/w1", method="DELETE", json={"success": True})
    assert await call_tool(mcp, "delete_webhook", webhook_id="w1") == {"success": True}
    assert [request.method for request in httpx_mock.get_requests()] == ["DELETE"]
    done = audit_entries("operation_result")[-1]
    assert (done["action"], done["target"], done["mode"], done["success"]) == ("delete_webhook", "w1", "none", True)


# ── path safety ──


@pytest.mark.asyncio
async def test_delete_webhook_traversal_cannot_leave_webhooks_route(mcp: Any, httpx_mock: Any) -> None:
    """Before the fix: ``delete_webhook("../containers/abc")`` confirmed as ``DELETE /api/agents/0/containers/abc``."""
    ops_mcp = register_operations(mcp)
    httpx_mock.add_response(method="DELETE", status_code=404, json={"detail": "webhook not found"})
    httpx_mock.add_response(url=WEBHOOKS, method="GET", json={"success": True, "data": []})
    proposal = await call_tool(ops_mcp, "delete_webhook", webhook_id="up/containers/abc")
    assert proposal["target"] == "up/containers/abc"
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry.endpoint == "/api/agents/0/webhooks/up%2Fcontainers%2Fabc"

    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert "HTTP 404" in result
    request = httpx_mock.get_requests()[-1]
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
