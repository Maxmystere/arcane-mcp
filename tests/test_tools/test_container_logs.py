"""``get_container_logs``: the end of a log Arcane can only send whole.

``GET /api/agents/{id}/containers/{containerId}/logs/download`` has no
parameters and answers with the whole log as ``application/octet-stream``
(``docs/api-notes.md`` §1.5).  The tool streams it, keeps the last ``tail``
lines that contain ``search`` and returns them cleaned, masked and within the
response budget.  The line collector itself is tested in ``tests/test_logs.py``.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from pytest_httpx import IteratorStream

from arcane_mcp import logs
from arcane_mcp.audit import REDACTED
from arcane_mcp.budget import serialized_size
from arcane_mcp.safety import TOOLS, ToolClass
from tests.conftest import audit_entries, build_full_server, call_tool, call_tool_error
from tests.spec_utils import load_spec

URL = "http://localhost:3552/api/agents/0/containers/web/logs/download"
SECRET = "hunter2-do-not-leak"


def log(count: int, text: str = "request {n} served") -> bytes:
    """``count`` lines as Docker writes them: nanosecond timestamp, a space, the line."""
    return b"".join(f"2026-01-31T12:{n // 60 % 60:02d}:{n % 60:02d}.123456789Z {text.format(n=n)}\n".encode() for n in range(count))


def chunks(data: bytes, size: int) -> IteratorStream:
    return IteratorStream([data[index : index + size] for index in range(0, len(data), size)])


def add_log(httpx_mock: Any, data: bytes, size: int = 1000) -> None:
    httpx_mock.add_response(url=URL, method="GET", stream=chunks(data, size), headers={"Content-Type": "application/octet-stream"})


def test_the_route_exists_in_the_v311_spec_and_takes_no_parameters() -> None:
    """Nothing can be asked of the server: no tail, no since, no filter — hence the client-side tail."""
    spec = load_spec()
    assert spec.has_route("GET", "/api/agents/0/containers/web/logs/download")
    assert spec.query_params("GET", "/api/agents/0/containers/web/logs/download") == set()


@pytest.mark.asyncio
async def test_default_is_the_last_50_lines_oldest_first(mcp: Any, httpx_mock: Any) -> None:
    add_log(httpx_mock, log(500))
    result = await call_tool(mcp, "get_container_logs", container="web")
    assert (result["container"], result["lines_total"], result["returned"]) == ("web", 500, 50)
    assert result["lines"][0] == "2026-01-31T12:07:30Z request 450 served"  # the timestamp's fraction is dropped
    assert result["lines"][-1] == "2026-01-31T12:08:19Z request 499 served"
    assert "truncated" not in result and "search" not in result and "note" not in result
    (request,) = httpx_mock.get_requests()
    assert (request.method, request.url.path, request.url.query) == ("GET", "/api/agents/0/containers/web/logs/download", b"")
    assert audit_entries() == []  # a read


@pytest.mark.asyncio
async def test_tail_chooses_how_many_and_a_short_log_is_returned_whole(mcp: Any, httpx_mock: Any) -> None:
    add_log(httpx_mock, log(7))
    add_log(httpx_mock, log(7))
    three = await call_tool(mcp, "get_container_logs", container="web", tail=3)
    assert [line.split(" ", 1)[1] for line in three["lines"]] == ["request 4 served", "request 5 served", "request 6 served"]
    whole = await call_tool(mcp, "get_container_logs", container="web", tail=100)
    assert (whole["lines_total"], whole["returned"]) == (7, 7)


@pytest.mark.asyncio
async def test_search_keeps_the_newest_matching_lines(mcp: Any, httpx_mock: Any) -> None:
    data = log(300) + b"2026-01-31T13:00:00.5Z ERROR database gone\n" + log(300) + b"2026-01-31T14:00:00.5Z error again\n" + log(10)
    add_log(httpx_mock, data, size=777)
    result = await call_tool(mcp, "get_container_logs", container="web", search=" Error ")
    assert (result["lines_total"], result["search"], result["lines_matched"], result["returned"]) == (612, "Error", 2, 2)
    assert result["lines"] == ["2026-01-31T13:00:00Z ERROR database gone", "2026-01-31T14:00:00Z error again"]


@pytest.mark.asyncio
async def test_no_match_and_an_empty_log_say_so(mcp: Any, httpx_mock: Any) -> None:
    add_log(httpx_mock, log(20))
    httpx_mock.add_response(url=URL, method="GET", content=b"")
    nothing = await call_tool(mcp, "get_container_logs", container="web", search="panic")
    assert (nothing["lines_total"], nothing["lines_matched"], nothing["returned"], nothing["lines"]) == (20, 0, 0, [])
    empty = await call_tool(mcp, "get_container_logs", container="web")
    assert (empty["lines_total"], empty["lines"]) == (0, []) and "no log lines" in empty["note"]


@pytest.mark.asyncio
async def test_secrets_in_log_lines_are_masked(mcp: Any, httpx_mock: Any) -> None:
    """Applications print connection strings and tokens; a log line is prose and is masked like every result."""
    data = (
        f"2026-01-31T12:00:00.1Z connecting to postgres://app:{SECRET}@db:5432/app\n"
        f"2026-01-31T12:00:01.1Z config loaded API_TOKEN={SECRET} retries=3\n"
        f'2026-01-31T12:00:02.1Z {{"level":"info","password":"{SECRET}","msg":"login"}}\n'
        "2026-01-31T12:00:03.1Z ready\n"
    ).encode()
    add_log(httpx_mock, data)
    result = await call_tool(mcp, "get_container_logs", container="web")
    assert SECRET not in str(result)
    assert result["lines"][0] == f"2026-01-31T12:00:00Z connecting to postgres://{REDACTED}@db:5432/app"
    assert f"API_TOKEN={REDACTED} retries=3" in result["lines"][1]
    assert REDACTED in result["lines"][2] and "login" in result["lines"][2]
    assert result["lines"][3].endswith("ready")
    tool = await mcp.get_tool("get_container_logs")
    assert "reveal_secrets" not in tool.parameters["properties"]


@pytest.mark.asyncio
async def test_terminal_escapes_and_control_characters_are_removed(mcp: Any, httpx_mock: Any) -> None:
    """A container with a TTY logs colours and carriage returns; none of it helps a model."""
    add_log(httpx_mock, b"2026-01-31T12:00:00.1Z \x1b[1;31mERROR\x1b[0m disk \x07full\r\n\xff\xfe not utf-8\n")
    result = await call_tool(mcp, "get_container_logs", container="web")
    assert result["lines"] == ["2026-01-31T12:00:00Z ERROR disk  full", "\ufffd\ufffd not utf-8"]


@pytest.mark.asyncio
async def test_long_lines_are_shortened(mcp: Any, httpx_mock: Any) -> None:
    add_log(httpx_mock, b"2026-01-31T12:00:00.1Z " + b"word " * 400 + b"\n" + b"x" * 30_000 + b"\nshort\n")
    result = await call_tool(mcp, "get_container_logs", container="web")
    long, unbroken, short = result["lines"]
    assert long.endswith(" … [line shortened]") and len(long) < logs.MAX_LINE_CHARS + 30
    assert unbroken == f"[a line longer than {logs.LINE_CAP} bytes without spaces is not shown]"
    assert short == "short" and result["lines_total"] == 3


@pytest.mark.asyncio
async def test_a_line_cut_at_the_cap_cannot_show_half_a_url_password(mcp: Any, httpx_mock: Any) -> None:
    """The collector keeps 8 KB of a line.  A URL cut before its ``@`` would not be recognised as carrying a password."""
    prefix = b"started with TOKEN=" + b"t" * (logs.LINE_CAP - 41) + b" "
    line = prefix + f"https://user:{SECRET}{'p' * 100}@host/path".encode()
    assert len(prefix) < logs.LINE_CAP < len(prefix) + len(f"https://user:{SECRET}")
    add_log(httpx_mock, line + b"\n")
    result = await call_tool(mcp, "get_container_logs", container="web")
    assert SECRET[:8] not in str(result)
    assert result["lines"] == [f"started with TOKEN={REDACTED} … [line shortened]"]


@pytest.mark.asyncio
async def test_result_stays_within_the_response_budget_and_keeps_the_newest_lines(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_MAX_RESPONSE_CHARS", "5000")
    add_log(httpx_mock, log(2000, "request {n} " + "é" * 150))
    result = await call_tool(mcp, "get_container_logs", container="web", tail=1000)
    assert serialized_size(result) <= 5000
    assert result["truncated"] is True and "smaller tail or a search text" in result["hint"]
    assert 5 < result["returned"] == len(result["lines"]) < 1000
    assert result["lines"][-1].startswith("2026-01-31T12:33:19Z request 1999 ")  # the newest line survives
    assert f"newest {result['returned']} of the 1000 requested lines" in result["hint"]


@pytest.mark.asyncio
async def test_tail_is_capped_and_a_bad_tail_sends_nothing(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_MAX_RESPONSE_CHARS", "0")
    add_log(httpx_mock, log(1500, "{n}"), size=65536)
    result = await call_tool(mcp, "get_container_logs", container="web", tail=5000)
    assert result["returned"] == logs.MAX_TAIL == 1000
    error = await call_tool_error(mcp, "get_container_logs", container="web", tail=0)
    assert "tail must be an integer >= 1" in error
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_a_log_larger_than_the_download_limit_fails_instead_of_returning_old_lines(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lines read before the limit are the oldest; returning them as "the tail" would mislead."""
    monkeypatch.setenv("ARCANE_MCP_MAX_LOG_BYTES", "20000")
    served: list[int] = []

    def body() -> Any:
        for index in range(1000):
            served.append(index)
            yield log(20)  # about 1 KB a chunk, 1 MB in all

    httpx_mock.add_response(url=URL, method="GET", stream=IteratorStream(body()))
    error = await call_tool_error(mcp, "get_container_logs", container="web")
    assert "larger than 20000 bytes (ARCANE_MCP_MAX_LOG_BYTES)" in error and "do not retry" in error
    assert len(served) < 40, "the download went on after the limit"
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_memory_stays_bounded_while_a_large_log_streams_past(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """20 MB go by; what is held is the last ``tail`` lines, never the body."""
    held: list[int] = []
    original = logs.LineTail.feed

    def watching(self: logs.LineTail, chunk: bytes) -> None:
        original(self, chunk)
        held.append(sum(len(line) for line, _ in self.lines))

    monkeypatch.setattr(logs.LineTail, "feed", watching)
    block = log(1000)
    httpx_mock.add_response(url=URL, method="GET", stream=IteratorStream(block for _ in range(400)))
    result = await call_tool(mcp, "get_container_logs", container="web", tail=10)
    assert result["lines_total"] == 400_000 and result["returned"] == 10
    assert len(held) == 400 and max(held) < 1000


@pytest.mark.asyncio
async def test_an_unknown_container_is_an_mcp_error_with_arcanes_text(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(
        url=URL, method="GET", status_code=404, json={"detail": "Failed to download container logs: No such container: web"}
    )
    error = await call_tool_error(mcp, "get_container_logs", container="web")
    assert error.startswith("get_container_logs failed: GET /api/agents/0/containers/web/logs/download failed: HTTP 404")
    assert "No such container: web" in error


@pytest.mark.asyncio
async def test_a_connection_cut_mid_download_is_an_error_not_a_short_log(mcp: Any, httpx_mock: Any) -> None:
    def body() -> Any:
        yield log(5)
        raise httpx.ReadError("connection reset")

    httpx_mock.add_response(url=URL, method="GET", stream=IteratorStream(body()))
    error = await call_tool_error(mcp, "get_container_logs", container="web")
    assert "get_container_logs failed" in error and "request 4" not in error
    assert len(httpx_mock.get_requests()) == 1  # nothing is retried


@pytest.mark.asyncio
@pytest.mark.parametrize("container", ["..", "", "%2e%2e", "../volumes/data"])
async def test_a_bad_container_reference_sends_nothing(mcp: Any, httpx_mock: Any, container: str) -> None:
    error = await call_tool_error(mcp, "get_container_logs", container=container)
    assert "Invalid path segment" in error
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_it_is_a_read_tool_with_a_small_described_schema() -> None:
    assert TOOLS["get_container_logs"].cls is ToolClass.READ
    tool = await build_full_server().get_tool("get_container_logs")
    assert tool.annotations.readOnlyHint is True and tool.annotations.destructiveHint is False
    properties = tool.parameters["properties"]
    assert set(properties) == {"container", "tail", "search", "env_id"} and tool.parameters["required"] == ["container"]
    assert properties["tail"]["default"] == logs.DEFAULT_TAIL == 50
    assert all(properties[name].get("description") for name in ("container", "tail", "search"))
