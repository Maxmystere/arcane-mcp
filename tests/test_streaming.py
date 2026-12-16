"""Tests for the newline-delimited JSON action-stream parser.

Arcane action endpoints (project build/redeploy/pull, image pull/build, volume
backup creation, system upgrade) answer with ``application/x-json-stream`` — an
activity header, one ``{"log": ...}`` line per step, then ``{"done": true}``.
``httpx.Response.json()`` raises ``Extra data: line 2 column 1`` on that body,
so ``client.parse_stream_response`` turns it into a plain dict.  These tests pin
the parser semantics and one tool-level call site.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from arcane_mcp.client import STREAM_INCOMPLETE, parse_stream_response
from tests.conftest import PROJECT_ID, call_tool

STREAM = (
    b'{"activityId":"a1","type":"activity"}\n'
    b"\n"
    b'{"log":"#1 [internal] load remote build context"}\n'
    b'{"log":"#1 CACHED"}\n'
    b'{"log":""}\n'
    b'{"done":true}\n'
)


def _resp(body: bytes, content_type: str = "application/x-json-stream") -> httpx.Response:
    """Build a stand-alone Response with an attached request (for .text/.headers)."""
    return httpx.Response(
        200,
        content=body,
        headers={"content-type": content_type},
        request=httpx.Request("POST", "http://localhost:3552/api/environments/0/projects/p1/build"),
    )


# ── parser ────────────────────────────────────────────────────────────


def test_parses_normal_stream() -> None:
    """A normal action stream yields success, the activity id, every log and done."""
    result = parse_stream_response(_resp(STREAM))
    assert result["success"] is True
    assert result["activityId"] == "a1"
    assert result["logs"] == [
        "#1 [internal] load remote build context",
        "#1 CACHED",
        "",
    ]
    assert result["done"] is True


def test_first_activity_id_wins() -> None:
    """Only the first activityId encountered is kept; later events do not overwrite it."""
    body = b'{"activityId":"first","type":"activity"}\n{"activityId":"second","type":"activity"}\n{"log":"step"}\n'
    result = parse_stream_response(_resp(body))
    assert result["activityId"] == "first"
    assert "done" not in result


def test_stream_without_done_is_incomplete_not_a_success() -> None:
    """Arcane ends a stream with done or error; one that just stops was cut off and its outcome is unknown."""
    result = parse_stream_response(_resp(b'{"activityId":"a1","type":"activity"}\n{"log":"still running"}\n'))
    assert result["success"] is False
    assert result["incomplete"] is True
    assert result["error"] == STREAM_INCOMPLETE and "outcome is unknown" in result["error"]
    assert "done" not in result
    assert result["logs"] == ["still running"] and result["activityId"] == "a1"


def test_done_false_does_not_complete_the_stream() -> None:
    result = parse_stream_response(_resp(b'{"log":"x"}\n{"done":false}\n'))
    assert result["success"] is False and result["incomplete"] is True


def test_html_error_page_with_status_200_is_not_a_success() -> None:
    """A reverse proxy's error page is not an action stream."""
    result = parse_stream_response(_resp(b"<html>proxy error</html>", "text/html"))
    assert result["success"] is False and result["incomplete"] is True
    assert result["logs"] == ["<html>proxy error</html>"]


@pytest.mark.parametrize(("body", "success"), [(b'{"success":true,"data":{"id":"b1"}}', True), (b'{"success":false,"data":null}', False)])
def test_plain_json_envelope_is_not_an_incomplete_stream(body: bytes, success: bool) -> None:
    """An endpoint that answers with Arcane's ordinary {success, data} document (volume backups) keeps its own verdict."""
    result = parse_stream_response(_resp(body, "application/json"))
    assert result["success"] is success
    assert "incomplete" not in result and "error" not in result


def test_non_json_line_is_tolerated() -> None:
    """A malformed line is appended to logs verbatim instead of raising."""
    body = b'{"log":"before"}\nthis is not json\n{"log":"after"}\n'
    result = parse_stream_response(_resp(body + b'{"done":true}\n'))
    assert result["success"] is True
    assert result["logs"] == ["before", "this is not json", "after"]


def test_error_event_marks_failure() -> None:
    """A truthy error key flips success to False and surfaces the error."""
    body = b'{"log":"step"}\n{"error":"compose build failed"}\n{"done":true}\n'
    result = parse_stream_response(_resp(body))
    assert result["success"] is False
    assert result["error"] == "compose build failed"
    assert result["logs"] == ["step"]


def test_empty_body_is_incomplete() -> None:
    """An empty 200 body says nothing about the operation: not a success."""
    result = parse_stream_response(_resp(b""))
    assert result == {"success": False, "logs": [], "incomplete": True, "error": STREAM_INCOMPLETE}


# ── tool call site ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_redeploy_project_parses_stream(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """redeploy_project reads the stream (no JSONDecodeError) and returns its short summary."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")  # gated: run it in one call
    httpx_mock.add_response(method="GET", json={"success": True, "data": {"id": PROJECT_ID, "name": "radarr"}})
    httpx_mock.add_response(
        url=f"http://localhost:3552/api/agents/0/projects/{PROJECT_ID}/deploy",
        method="POST",
        match_params={"action": "redeploy"},
        content=b'{"activityId":"a1","type":"activity"}\n{"log":"step"}\n{"done":true}\n',
        headers={"content-type": "application/x-json-stream"},
    )
    result = await call_tool(mcp, "redeploy_project", project=PROJECT_ID)
    assert result["success"] is True
    assert result["activityId"] == "a1"
    assert result["log_lines"] == 1 and result["log_tail"] == ["step"]
