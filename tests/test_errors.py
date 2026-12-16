"""A failed tool call is an MCP error (``isError: true``) with a short text.

The text says what was attempted (tool, method, path), the HTTP status,
Arcane's own error text and one hint line for the model.  Nothing is retried:
a POST or DELETE that failed may have been applied.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from arcane_mcp import budget, client
from arcane_mcp.client import MAX_ERROR_CHARS, ToolFailure, describe_failure
from tests.conftest import PROJECT_ID, build_full_server, call_tool_error

BASE = "http://localhost:3552/api/agents/0"


@client.handle_api_errors
async def get_thing() -> Any:
    return await client.api_request("GET", client.agent_path("0", "projects", "missing"), params={"apiKey": "sk-query-secret"})


@client.handle_api_errors
async def change_thing() -> Any:
    return await client.api_request("POST", client.agent_path("0", "containers", "web"), params={"action": "restart"})


async def failure_text(fn: Any) -> str:
    with pytest.raises(ToolFailure) as caught:
        await fn()
    return str(caught.value)


# ── on the wire ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_failed_call_is_an_mcp_error_on_the_wire(mcp: FastMCP, httpx_mock: Any) -> None:
    """What a client sees: ``isError`` set and one short text block — not a result with an ``error`` key."""
    httpx_mock.add_response(status_code=404, json={"title": "Not Found", "status": 404, "detail": "container not found"})
    async with Client(mcp) as session:
        result = await session.call_tool("inspect_container", {"container": "ghost"}, raise_on_error=False)
    assert result.is_error is True
    assert result.structured_content is None
    assert len(result.content) == 1
    text = result.content[0].text
    assert text.startswith("inspect_container failed: GET /api/agents/0/containers/ghost failed: HTTP 404: container not found.")
    assert "Hint: " in text and "list_" in text
    assert len(text) < 500


@pytest.mark.asyncio
async def test_fastmcp_client_raises_for_a_failed_call(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=500, text="boom")
    async with Client(mcp) as session:
        with pytest.raises(ToolError, match="list_projects failed: GET /api/agents/0/projects failed: HTTP 500: boom"):
            await session.call_tool("list_projects", {})


@pytest.mark.asyncio
async def test_a_successful_call_is_not_an_error(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True, "data": {"running": 3}})
    async with Client(mcp) as session:
        result = await session.call_tool("get_project_counts", {}, raise_on_error=False)
    assert result.is_error is False


# ── the text: what, status, Arcane's words, one hint ───────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "hint"),
    [
        (400, "rejected the arguments"),
        (401, "ARCANE_API_KEY"),
        (403, "not allowed"),
        (404, "check the ID or name"),
        (409, "current state"),
        (422, "rejected the arguments"),
        (429, "rate limiting"),
        (500, "Arcane or Docker failed"),
        (502, "Arcane or Docker failed"),
        (503, "Arcane or Docker failed"),
    ],
)
async def test_every_status_has_one_hint_line(httpx_mock: Any, status: int, hint: str) -> None:
    httpx_mock.add_response(status_code=status, json={"detail": "upstream words"})
    text = await failure_text(get_thing)
    assert text.startswith(f"get_thing failed: GET /api/agents/0/projects/missing failed: HTTP {status}: upstream words.")
    assert text.count("Hint: ") == 1 and hint in text.split("Hint: ")[1]
    assert len(text) < 500


@pytest.mark.asyncio
async def test_huma_field_errors_are_echoed(httpx_mock: Any) -> None:
    """A 422 names the fields: the model can only correct what it is told about."""
    httpx_mock.add_response(
        status_code=422,
        json={
            "title": "Unprocessable Entity",
            "status": 422,
            "detail": "validation failed",
            "errors": [
                {"message": "expected array", "location": "body.env", "value": "A=1"},
                {"message": "unexpected property", "location": "body.driver"},
            ],
        },
    )
    text = await failure_text(change_thing)
    assert "HTTP 422: validation failed (body.env: expected array; body.driver: unexpected property)." in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"success": False, "error": "volume is in use"}, "HTTP 409: volume is in use."),
        ({"success": False, "data": {"message": "name already taken"}}, "HTTP 409: name already taken."),
        ({"message": "conflict"}, "HTTP 409: conflict."),
    ],
)
async def test_arcane_handler_error_shapes(httpx_mock: Any, body: dict[str, Any], expected: str) -> None:
    httpx_mock.add_response(status_code=409, json=body)
    assert expected in await failure_text(change_thing)


@pytest.mark.asyncio
async def test_an_html_error_page_is_quoted_short(httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=502, text="<html>" + "x" * 100_000)
    text = await failure_text(get_thing)
    assert "HTTP 502: <html>xxx" in text
    assert len(text) < 800


@pytest.mark.asyncio
async def test_error_text_carries_no_secret(httpx_mock: Any) -> None:
    """Neither the API key (a header) nor the query string is part of the text."""
    httpx_mock.add_response(status_code=401, json={"detail": "unauthorized"})
    text = await failure_text(get_thing)
    assert "test-key-abc123" not in text and "sk-query-secret" not in text and "apiKey" not in text


@pytest.mark.asyncio
async def test_httpx_documentation_link_is_not_part_of_the_text(httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=500, text="boom")
    _, failure = await client.try_api_request("GET", client.agent_path("0", "projects"))
    assert failure is not None and failure.status_code == 500
    assert failure.message == "GET /api/agents/0/projects failed: HTTP 500: boom."
    assert "developer.mozilla.org" not in str(failure)


# ── transport failures ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_connection_failure_says_nothing_was_sent(httpx_mock: Any) -> None:
    httpx_mock.add_exception(httpx.ConnectError("All connection attempts failed"))
    text = await failure_text(change_thing)
    assert text.startswith("change_thing failed: POST /api/agents/0/containers/web failed: could not connect to Arcane (ConnectError)")
    assert "nothing was sent" in text and "ARCANE_BASE_URL" in text


@pytest.mark.asyncio
async def test_timeout_of_a_read_suggests_a_retry(httpx_mock: Any) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"))
    text = await failure_text(get_thing)
    assert "GET /api/agents/0/projects/missing timed out (ReadTimeout)" in text
    assert "Retry" in text and "ARCANE_HTTP_TIMEOUT" in text


@pytest.mark.asyncio
async def test_timeout_of_a_change_says_the_outcome_is_unknown_and_is_not_retried(httpx_mock: Any) -> None:
    """FastMCP's own text for a timeout is "please retry" — wrong for a POST that may have been applied."""
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"))
    text = await failure_text(change_thing)
    assert "POST /api/agents/0/containers/web timed out" in text
    assert "may have been applied" in text and "check the resource's state before repeating" in text
    assert "retry" not in text.lower()
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_a_failed_change_is_sent_exactly_once(mcp: FastMCP, httpx_mock: Any, status: int) -> None:
    """No automatic retry of a mutating request, whatever the status (a second response is not even registered)."""
    httpx_mock.add_response(method="POST", status_code=status, text="try later")
    text = await call_tool_error(mcp, "restart_container", container="web")
    assert f"HTTP {status}" in text
    assert [request.method for request in httpx_mock.get_requests()] == ["POST"]


@pytest.mark.asyncio
async def test_broken_connection_during_a_change(httpx_mock: Any) -> None:
    httpx_mock.add_exception(httpx.RemoteProtocolError("Server disconnected without sending a response."))
    text = await failure_text(change_thing)
    assert "RemoteProtocolError" in text and "may have been applied" in text


@pytest.mark.asyncio
async def test_unconfigured_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ARCANE_API_KEY", raising=False)
    monkeypatch.setattr(client, "_client", None)
    text = await failure_text(get_thing)
    assert text.startswith("get_thing failed: The Arcane client is not configured")
    assert "Hint: Set ARCANE_BASE_URL and ARCANE_API_KEY" in text


@pytest.mark.asyncio
async def test_a_body_that_is_not_json(httpx_mock: Any) -> None:
    httpx_mock.add_response(text="<html>login</html>")
    text = await failure_text(get_thing)
    assert "not JSON" in text and "ARCANE_BASE_URL" in text


@pytest.mark.asyncio
async def test_unexpected_exception_names_its_type() -> None:
    @client.handle_api_errors
    async def broken() -> Any:
        raise KeyError("data")

    assert await failure_text(broken) == "broken failed: KeyError: 'data'"


def test_describe_failure_keeps_a_tool_failure() -> None:
    failure = ToolFailure("x", hint="y")
    assert describe_failure(failure) is failure
    assert str(failure) == "x Hint: y"
    assert str(failure.with_prefix("a failed: ").with_prefix("b failed: ")) == "a failed: x Hint: y"


# ── failures with structure: candidates, streams ───────────────────────


@pytest.mark.asyncio
async def test_unknown_project_lists_candidates_with_ids_in_the_text(mcp: FastMCP, httpx_mock: Any) -> None:
    rows = [{"id": PROJECT_ID, "name": "radarr", "status": "running"}]

    def arcane(request: httpx.Request) -> httpx.Response:
        found = rows if request.url.params.get("search") or "name" not in request.url.params and "label" not in request.url.params else []
        return httpx.Response(200, json={"success": True, "data": found, "pagination": {"hasNextPage": False, "totalItems": len(found)}})

    httpx_mock.add_callback(arcane, is_reusable=True)
    text = await call_tool_error(mcp, "get_project", project="radar")
    assert text.startswith("get_project failed: No project matches 'radar' in environment 0.")
    assert f"Candidates: radarr (id {PROJECT_ID}, running)." in text
    assert "Hint: " in text
    assert all(request.method == "GET" for request in httpx_mock.get_requests())


@pytest.mark.asyncio
async def test_a_stream_that_reports_an_error_is_an_mcp_error_with_the_log_tail(mcp: FastMCP, httpx_mock: Any) -> None:
    """Decision: a single action whose stream says it failed is a failed call, not a result with success: false."""
    lines = [b'{"activityId":"act-1","type":"activity"}'] + [b'{"log":"layer %d"}' % i for i in range(40)]
    lines.append(b'{"error":"pull access denied for ghcr.io/x/y"}')
    httpx_mock.add_response(method="POST", content=b"\n".join(lines))
    text = await call_tool_error(mcp, "pull_project_images", project=PROJECT_ID)
    assert text.startswith(
        f"pull_project_images failed: POST /api/agents/0/projects/{PROJECT_ID}/deploy: Arcane reported that the action failed"
    )
    assert "pull access denied for ghcr.io/x/y" in text and "Activity act-1." in text
    assert "Last log lines: layer 35 | layer 36 | layer 37 | layer 38 | layer 39" in text
    assert "layer 3 " not in text and len(text) < 900


@pytest.mark.asyncio
async def test_a_cut_off_stream_is_an_mcp_error_saying_the_outcome_is_unknown(mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", content=b'{"log":"Pulling"}\n')
    text = await call_tool_error(mcp, "build_project", project=PROJECT_ID)
    assert "outcome is unknown" in text and "before retrying" in text


@pytest.mark.asyncio
async def test_stream_failure_keeps_the_parsed_stream_for_workflows(httpx_mock: Any) -> None:
    httpx_mock.add_response(method="POST", content=b'{"log":"a"}\n{"error":"boom"}\n')
    _, failure = await client.try_api_request("POST", client.agent_path("0", "images", "pull"), stream=True)
    assert failure is not None and failure.status_code is None
    assert failure.result == {"success": False, "logs": ["a"], "error": "boom"}


# ── the response budget bounds error text too ──────────────────────────


@pytest.mark.asyncio
async def test_error_text_is_short_whatever_arcane_sends(httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=500, json={"detail": "d" * 50_000, "errors": [{"message": "m" * 5_000, "location": "body"}] * 40})
    text = await failure_text(get_thing)
    assert len(text) <= 800


def test_tool_failure_text_never_exceeds_the_cap() -> None:
    failure = ToolFailure("m" * 10_000, hint="h" * 10_000, candidates=[{"id": "i" * 300, "name": "n" * 300}] * 50)
    assert len(str(failure)) <= MAX_ERROR_CHARS
    assert "chars truncated" in str(failure)


def test_error_text_respects_a_smaller_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(budget.ENV_VAR, "500")
    failure = ToolFailure("m" * 10_000, hint="check this")
    assert len(str(failure)) <= 500
    assert len(budget.fit_error_text("x" * 5_000)) <= 500
    monkeypatch.setenv(budget.ENV_VAR, "0")
    assert len(budget.fit_error_text("x" * 5_000)) == 5_000
    assert MAX_ERROR_CHARS - 5 <= len(str(ToolFailure("m" * 10_000))) <= MAX_ERROR_CHARS  # the cap holds without a budget


@pytest.mark.asyncio
async def test_middleware_bounds_errors_of_tools_without_the_decorator(monkeypatch: pytest.MonkeyPatch) -> None:
    """An exception from any tool (FastMCP wraps it as ``Error calling tool ...``) is cut to the budget."""
    monkeypatch.setenv(budget.ENV_VAR, "600")
    server = FastMCP("bare")
    budget.install_response_budget(server)

    @server.tool()
    async def explode() -> Any:
        raise RuntimeError("z" * 5_000)  # FastMCP logs the traceback through rich: a 50 KB message cost 20 s here

    with pytest.raises(ToolError) as caught:
        await server.call_tool("explode", {})
    assert len(str(caught.value)) <= 600 and str(caught.value).startswith("Error calling tool 'explode': zzz")
    async with Client(server) as session:
        result = await session.call_tool("explode", {}, raise_on_error=False)
    assert result.is_error is True and len(result.content[0].text) <= 600


@pytest.mark.asyncio
async def test_every_tool_fails_as_an_mcp_error_when_arcane_is_down(httpx_mock: Any) -> None:
    """Spot check across modules on the real server: no tool turns a transport failure into a result."""
    httpx_mock.add_exception(httpx.ConnectError("refused"), is_reusable=True)
    server = build_full_server()
    for name, args in (
        ("list_containers", {}),
        ("get_docker_info", {}),
        ("get_updater_status", {}),
        ("list_events", {}),
        ("start_container", {"container": "web"}),
        ("get_image_vulnerabilities", {"image_id": "nginx"}),
    ):
        text = await call_tool_error(server, name, **args)
        assert text.startswith(f"{name} failed: ") and "could not connect to Arcane" in text, text


# ── arguments that do not fit the schema ───────────────────────────────


@pytest.mark.asyncio
async def test_invalid_arguments_are_a_short_error_and_their_values_are_logged_nowhere() -> None:
    """Regression: FastMCP logged pydantic's error list, and each error carries its ``input``.

    For a missing or unknown argument the input is the whole argument dict,
    so ``create_registry`` without ``name`` wrote the password to stderr — the
    container log in the Hermes deployment.  The error text was pydantic's
    multi-line dump instead of ``"<tool> failed: ... Hint: ..."``.
    """
    import logging

    from fastmcp import Client

    from tests.conftest import build_full_server

    records: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    collector = Collect(level=logging.DEBUG)
    targets = [logging.getLogger(name) for name in ("", "fastmcp", "fastmcp.server.server", "arcane_mcp")]
    for target in targets:
        target.addHandler(collector)
    try:
        async with Client(build_full_server()) as session:
            arguments = {"url": "r.example.com", "username": "u", "password": "hunter2-arg", "insecure": "maybe-not-bool"}
            result = await session.call_tool("create_registry", arguments, raise_on_error=False)
    finally:
        for target in targets:
            target.removeHandler(collector)

    text = result.content[0].text
    assert result.is_error is True
    assert text.startswith("create_registry failed: invalid arguments: ")
    assert "name: Missing required argument" in text and "insecure: Unexpected keyword argument" in text
    assert text.endswith("Hint: Nothing was sent. Check the tool's parameters and call again with corrected arguments.")
    assert "hunter2-arg" not in text and "r.example.com" not in text and len(text) < 400
    logged = "\n".join(records)
    assert "Invalid arguments for tool 'create_registry'" in logged  # the warning is still there, without the values
    assert "hunter2-arg" not in logged and "maybe-not-bool" not in logged
