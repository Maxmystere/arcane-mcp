"""Response budget, end to end: no tool can hand more than the budget to the client.

``tests/test_budget.py`` checks :func:`arcane_mcp.budget.fit_to_budget` on
shapes; this drives **every registered tool** (the route guard's harness, so a
new tool is covered without being named) against an Arcane that answers each
request with far too much: 120 full records per list page with 3,000-character
texts and ``hasNextPage`` forever, inspect answers with 300-item arrays, action
streams of 300 lines of 2,000 characters.  Whatever the tool does with that,
the text an MCP client receives must fit ``ARCANE_MCP_MAX_RESPONSE_CHARS`` —
for the tool's own result and, for gated tools, for the result of
``confirm_operation`` too.

Two modes, because the spec does not say which operations stream (every
response is declared ``application/json``): in ``json`` mode every answer is
JSON; in ``stream`` mode every non-GET request is answered with an NDJSON
action stream, which the streaming tools parse and the others report as an
error result.
"""

from __future__ import annotations

import json
from dataclasses import replace
from functools import cache, lru_cache
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from arcane_mcp import budget
from tests import payloads
from tests.spec_utils import load_spec
from tests.test_spec_routes import TOOL_SCHEMAS, _catch_all, dummy_arguments

#: Much more than any real answer, small enough to keep the suite fast.
OVERSIZED = replace(payloads.HUGE, text=3000, top_arrays=300, leaves=4000)
LIST_ROWS = 120
#: The `limit` the guard asks list tools for: several full pages.
ASK_FOR = 300
STREAM_LINES = 300
STREAM_LINE_LENGTH = 2000


@cache
def _list_rows(template: str) -> tuple[Any, ...]:
    return tuple(payloads.records(load_spec(), "GET", template, LIST_ROWS, OVERSIZED))


@cache
def _object_body(method: str, template: str) -> bytes | None:
    answer = payloads.object_answer(load_spec(), method, template, OVERSIZED)
    return None if answer is None else json.dumps(answer).encode()


@lru_cache(maxsize=1)
def _stream() -> bytes:
    return payloads.stream_body(STREAM_LINES, STREAM_LINE_LENGTH)


class OversizedArcane:
    """Answers every request with an oversized body and records how much it sent."""

    def __init__(self, mode: str, tool_name: str) -> None:
        self.mode = mode
        #: Only a tool that takes `project` sends resolve_project's name lookup.
        self.resolves_projects = "project" in TOOL_SCHEMAS[tool_name].get("properties", {})
        self.sent = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        spec = load_spec()
        method, path = request.method, request.url.path
        if self.resolves_projects and method == "GET" and path.endswith("/projects") and "name" in request.url.params:
            return _catch_all(request)  # resolve_project's lookup: one small match, so the tool goes on
        if self.mode == "stream" and method != "GET":
            self.sent += len(_stream())
            return httpx.Response(200, content=_stream())
        match = spec.match(method, path)
        if match is None:
            return _catch_all(request)
        if method == "GET" and payloads.is_list_endpoint(spec, method, path):
            rows = list(_list_rows(match.template))
            start = int(request.url.params.get("start", 0))
            limit = min(int(request.url.params.get("limit", 100)), 100)
            # The list never ends: every page is full and claims another one.
            window = [rows[(start + i) % len(rows)] for i in range(limit)]
            body = {"success": True, "data": window, "pagination": {"totalItems": 5000, "hasNextPage": True}}
            encoded = json.dumps(body).encode()
            self.sent += len(encoded)
            return httpx.Response(200, content=encoded, headers={"content-type": "application/json"})
        content = _object_body(method, match.template)
        if content is None:
            return _catch_all(request)
        self.sent += len(content)
        return httpx.Response(200, content=content, headers={"content-type": "application/json"})


class Reply(str):
    """The text a client receives for one call; ``is_error`` marks an MCP error (plain text, not JSON)."""

    is_error = False


async def _text(server: FastMCP, tool_name: str, arguments: dict[str, Any]) -> Reply:
    """The text block the client receives — a result or an MCP error; ``""`` when the tool returned nothing."""
    try:
        result = await server.call_tool(tool_name, arguments)
    except ToolError as exc:
        reply = Reply(str(exc))
        reply.is_error = True
        return reply
    if not result.content:
        return Reply("")
    assert len(result.content) == 1 and hasattr(result.content[0], "text")
    return Reply(result.content[0].text)


def _arguments(tool_name: str, **overrides: Any) -> dict[str, Any]:
    """Dummy arguments, asking for as much as the tool allows: a long page, the whole log."""
    properties = TOOL_SCHEMAS[tool_name].get("properties", {})
    args = dummy_arguments(tool_name)
    for name, value in {"limit": ASK_FOR, "tail": 500, "lines": 500, **overrides}.items():
        if name in properties:
            args[name] = value
    return args


async def _drive(server: FastMCP, tool_name: str, **overrides: Any) -> list[Reply]:
    """Call the tool (and confirm a proposal); the text of every result or error."""
    texts = [await _text(server, tool_name, _arguments(tool_name, **overrides))]
    first = json.loads(texts[0]) if texts[0] and not texts[0].is_error else None
    if isinstance(first, dict) and first.get("confirmation_token"):
        texts.append(await _text(server, "confirm_operation", {"token": first["confirmation_token"]}))
    return texts


@pytest.fixture
def quick_update(monkeypatch: pytest.MonkeyPatch) -> None:
    """update_project_images polls until its timeout here (the project never settles): keep that to two rounds."""
    monkeypatch.setenv("ARCANE_MCP_UPDATE_TIMEOUT", "10")


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("mode", ["json", "stream"])
@pytest.mark.parametrize("tool_name", sorted(TOOL_SCHEMAS))
async def test_no_tool_result_exceeds_the_budget(tool_name: str, mode: str, full_mcp: FastMCP, httpx_mock: Any, quick_update: None) -> None:
    arcane = OversizedArcane(mode, tool_name)
    httpx_mock.add_callback(arcane, is_reusable=True)
    # Full records and compact items are different code paths: tools with `detail` are driven both ways.
    variants: list[dict[str, Any]] = [{"detail": True}, {"detail": False}] if "detail" in TOOL_SCHEMAS[tool_name]["properties"] else [{}]
    for overrides in variants:
        for text in await _drive(full_mcp, tool_name, **overrides):
            assert len(text) <= budget.DEFAULT_MAX_RESPONSE_CHARS, (
                f"{tool_name} ({mode}, {overrides}) returned {len(text)} chars after Arcane sent {arcane.sent}: {text[:300]}"
            )
            if text and not text.is_error:
                json.loads(text)  # still one valid JSON document


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize(
    ("tool_name", "mode", "minimum_sent", "marker"),
    [
        # The four results the brief's failed session could not read.
        ("list_projects", "json", 500_000, "truncated"),
        ("list_containers", "json", 500_000, "truncated"),
        ("list_events", "json", 500_000, "truncated"),
        ("list_activities", "json", 700_000, "truncated"),
        # A large inspect payload, a long activity log, a 300-line stream with long lines.
        ("inspect_container", "json", 100_000, "truncated_fields"),
        ("get_activity", "json", 500_000, "messages"),
        ("get_project_compose", "json", 3_000, "truncated"),
        ("redeploy_project", "stream", 600_000, "log_tail"),  # a summary: the last lines only
        ("pull_image", "stream", 600_000, "logs_dropped"),
        ("update_project_images", "stream", 600_000, "success"),
    ],
)
async def test_the_oversized_answers_really_are_oversized(
    tool_name: str, mode: str, minimum_sent: int, marker: str, full_mcp: FastMCP, httpx_mock: Any, quick_update: None
) -> None:
    """The guard above is not vacuous: these tools received far more than the budget and say what they cut."""
    arcane = OversizedArcane(mode, tool_name)
    httpx_mock.add_callback(arcane, is_reusable=True)
    texts = await _drive(full_mcp, tool_name, detail=False)
    assert arcane.sent >= minimum_sent, f"Arcane only sent {arcane.sent} chars"
    final = json.loads(texts[-1])
    assert marker in final, sorted(final)
    assert all(len(text) <= budget.DEFAULT_MAX_RESPONSE_CHARS for text in texts)
    if marker == "logs_dropped":
        # Head and tail of the log are kept, long lines are shortened, and the count of dropped lines is exact.
        kept = [line for line in final["logs"] if not line.startswith("... [")]
        assert final["logs_dropped"] == STREAM_LINES - len(kept)
        assert kept[0].startswith("0000 ") and kept[-1].startswith(f"{STREAM_LINES - 1:04d} ")
        assert all(len(line) <= 600 for line in kept)


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
async def test_audit_log_of_oversized_results_is_read_within_the_budget(full_mcp: FastMCP, httpx_mock: Any) -> None:
    """Oversized answers leave only summaries in the audit log; reading 50 entries back fits the budget untruncated."""
    arcane = OversizedArcane("json", "update_project")
    httpx_mock.add_callback(arcane, is_reusable=True)
    for _ in range(2):
        assert len(await _drive(full_mcp, "update_project")) == 2  # proposed, then confirmed: PATCH answers with the project
    assert arcane.sent > 200_000
    text = await _text(full_mcp, "read_audit_log", {"lines": 50})
    log = json.loads(text)
    assert log["returned"] == 6 and "truncated" not in log  # 2 x (proposed, approved, result)
    assert 0 < len(text) <= 12_000, len(text)  # Arcane sent 100 KB per answer; an entry is at most 4,000 characters


def test_budget_can_be_switched_off_but_defaults_to_20000(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(budget.ENV_VAR, raising=False)
    assert budget.max_response_chars() == 20000 == budget.DEFAULT_MAX_RESPONSE_CHARS
    monkeypatch.setenv(budget.ENV_VAR, "0")
    assert budget.max_response_chars() == 0
