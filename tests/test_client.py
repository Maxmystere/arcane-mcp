"""Tests for the client module."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from pytest_httpx import HTTPXMock

from arcane_mcp import client
from arcane_mcp.client import InvalidPathError

HOST = "http://localhost:3552"


@pytest.fixture(autouse=True)
def isolated_client() -> Iterator[None]:
    """Reset the cached client around every test here."""
    client._client = None
    yield
    client._client = None


def test_require_client_raises_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """require_client raises RuntimeError when env vars are missing."""
    monkeypatch.delenv("ARCANE_BASE_URL", raising=False)
    monkeypatch.delenv("ARCANE_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ARCANE_BASE_URL and ARCANE_API_KEY must be set"):
        client.require_client()


def test_require_client_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """require_client returns a client when env vars are set."""
    c = client.require_client()
    assert c is not None


def test_build_headers_empty() -> None:
    """_build_headers returns empty dict when no agent_token."""
    result = client._build_headers()
    assert result == {}


def test_build_headers_with_token() -> None:
    """_build_headers returns agent token header."""
    result = client._build_headers(agent_token="tok_abc")
    assert result == {"X-Arcane-Agent-Token": "tok_abc"}


# ── path building ─────────────────────────────────────────────────────


def test_no_v2_leftovers() -> None:
    """Version detection and the unencoded async path helpers are gone."""
    for name in ("detect_api_version", "_parse_major", "reset_version_cache", "api_prefix", "_version_major", "env_path", "api_collection"):
        assert not hasattr(client, name), name


def test_path_builders_are_synchronous_and_static() -> None:
    assert client.agent_collection_path() == "/api/agents"
    assert client.agent_path("0") == "/api/agents/0"
    assert client.agent_path("abc-123", "projects") == "/api/agents/abc-123/projects"
    assert client.agent_path("0", "projects", "p1", "workspace", "file") == "/api/agents/0/projects/p1/workspace/file"
    assert client.api_path("container-registries", "r1") == "/api/container-registries/r1"


@pytest.mark.parametrize(
    ("segment", "encoded"),
    [
        ("my-volume_1.0~x", "my-volume_1.0~x"),
        ("foo?x=1", "foo%3Fx%3D1"),
        ("a/b", "a%2Fb"),
        ("a\\b", "a%5Cb"),
        ("x#frag", "x%23frag"),
        ("a b", "a%20b"),
        ("a%2Fb", "a%252Fb"),
        ("nginx:latest", "nginx%3Alatest"),
        ("données-日本", "donn%C3%A9es-%E6%97%A5%E6%9C%AC"),
        ("...", "..."),
        ("..a", "..a"),
        (".hidden", ".hidden"),
    ],
)
def test_segments_are_percent_encoded(segment: str, encoded: str) -> None:
    """Every character outside the unreserved set is encoded; a segment stays one segment."""
    assert client.encode_segment(segment) == encoded
    path = client.agent_path("0", "volumes", segment)
    assert path == f"/api/agents/0/volumes/{encoded}"
    assert path.count("/") == 5


@pytest.mark.parametrize(
    "segment",
    ["", ".", "..", "%2e%2e", "%2E%2E", "%2e", ".%2e", "%2e.", "%252e%252e", "%25252e%25252e"],
)
def test_empty_and_dot_segments_are_rejected(segment: str) -> None:
    """Empty and dot segments — literal or percent-encoded, at any depth — never build a path."""
    with pytest.raises(InvalidPathError):
        client.encode_segment(segment)
    with pytest.raises(InvalidPathError):
        client.agent_path("0", "volumes", segment)
    with pytest.raises(InvalidPathError):
        client.api_path("events", segment)


@pytest.mark.parametrize("env_id", ["", "..", "%2e%2e", "."])
def test_env_id_is_a_validated_segment(env_id: str) -> None:
    with pytest.raises(InvalidPathError):
        client.agent_path(env_id, "containers")


def test_env_id_is_encoded() -> None:
    assert client.agent_path("0/1", "containers") == "/api/agents/0%2F1/containers"
    with pytest.raises(InvalidPathError):
        client.agent_path("0/../1", "containers")


@pytest.mark.parametrize(
    "segment",
    [
        "../containers/abc",
        "x/../../containers/abc",
        "a/./b",
        "a/..",
        "..\\containers\\abc",
        "a\\..\\b",
        "..%2Fcontainers%2Fabc",
        "%2e%2e%2Fcontainers%2Fabc",
        "x%2F%2e%2e%2Fy",
        "x%252F..%252Fy",
        "..%5Cx",
    ],
)
def test_dot_parts_inside_a_segment_are_rejected(segment: str) -> None:
    """``..%2Fcontainers%2Fabc`` would be decoded by Arcane and joined into the Docker URL one hop later."""
    with pytest.raises(InvalidPathError, match="Invalid path segment"):
        client.encode_segment(segment)
    with pytest.raises(InvalidPathError):
        client.agent_path("0", "volumes", segment)
    with pytest.raises(InvalidPathError):
        client.agent_path(segment, "volumes")


#: Not dot segments for us or for httpx, but the Docker client Arcane uses trims
#: an ID (``strings.TrimSpace``) before ``path.Join``-ing it into its own URL.
WHITESPACE_AND_CONTROL_SEGMENTS = [
    " ../containers/abc",
    "\t..",
    "..\n",
    ".. ",
    " .",
    "\u00a0..",
    "\u2028..",
    "..\u3000",
    "\r\n../x",
    "a/ ../b",
    "a/..\t/b",
    "%20..%2Fcontainers%2Fabc",
    "..%0A",
    "%09..",
    "%2520..%252Fx",
    "%C2%A0..",
    " leading",
    "trailing ",
    "%20leading",
    "a\nb",
    "a\x00b",
    "a%00b",
    "a\x7fb",
    "a\x85b",
    " ",
    "%20",
]


@pytest.mark.parametrize("segment", WHITESPACE_AND_CONTROL_SEGMENTS)
def test_whitespace_padding_and_control_characters_are_rejected(segment: str) -> None:
    """``remove_volume(" ../containers/abc")`` reached ``DELETE /containers/abc`` one hop downstream."""
    with pytest.raises(InvalidPathError, match="Invalid path segment"):
        client.encode_segment(segment)
    with pytest.raises(InvalidPathError):
        client.agent_path("0", "volumes", segment)
    with pytest.raises(InvalidPathError):
        client.agent_path(segment, "volumes")


def test_oversized_segment_is_rejected_with_a_short_message() -> None:
    """A 100 KB "name" must not come back as a 100 KB error (or reach the log whole)."""
    assert client.encode_segment("x" * client.MAX_SEGMENT_LENGTH) == "x" * client.MAX_SEGMENT_LENGTH
    for value in ("x" * (client.MAX_SEGMENT_LENGTH + 1), "x" * 100_000, "../" + "x" * 200_000, " " + "x" * 100_000):
        with pytest.raises(InvalidPathError, match="Invalid path segment") as excinfo:
            client.encode_segment(value)
        message = str(excinfo.value)
        assert len(message) < 300, len(message)
        assert f"({len(value)} chars)" in message


@pytest.mark.parametrize(
    ("value", "limit"),
    [("../" + "x" * 500, 300), ("%2e%2e/" + "y" * 900, 300), (" " + "z" * 1000, 300)],
)
def test_invalid_path_error_quotes_a_bounded_prefix(value: str, limit: int) -> None:
    with pytest.raises(InvalidPathError) as excinfo:
        client.encode_segment(value)
    message = str(excinfo.value)
    assert len(message) < limit
    assert repr(value[:80]) in message
    assert f"({len(value)} chars)" in message
    # short values are still quoted whole
    with pytest.raises(InvalidPathError, match=re.escape(repr("../containers/abc"))):
        client.encode_segment("../containers/abc")
    with pytest.raises(InvalidPathError) as excinfo:
        client.encode_segment(["x" * 5000])  # type: ignore[arg-type]
    assert len(str(excinfo.value)) < 300


@pytest.mark.asyncio
async def test_oversized_name_gives_a_small_error_result(httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture) -> None:
    @client.handle_api_errors
    async def remove_volume_like(volume: str) -> Any:
        return await client.api_request("DELETE", client.agent_path("0", "volumes", volume))

    with caplog.at_level("WARNING", logger="arcane_mcp.client"):
        result = await remove_volume_like("../" + "x" * 100_000)
    assert set(result) == {"error"}
    assert len(result["error"]) < 300
    assert all(len(record.getMessage()) < 400 for record in caplog.records)
    assert httpx_mock.get_requests() == []


def test_builder_output_always_passes_the_request_path_check() -> None:
    """The path check decodes one round more than the builder, so it never refuses what the builder accepted."""
    value = "a/b"
    for _ in range(12):
        try:
            path = client.agent_path("0", "volumes", value)
        except InvalidPathError as exc:
            assert "too many layers" in str(exc)
            break
        client._check_request_path(path)
        value = quote(value, safe="")
    else:
        pytest.fail("encode_segment never hit its percent-encoding depth limit")


@pytest.mark.parametrize(
    ("segment", "encoded"),
    [
        ("library/nginx:latest", "library%2Fnginx%3Alatest"),
        ("ghcr.io/org/app:1.2.3", "ghcr.io%2Forg%2Fapp%3A1.2.3"),
        ("registry.local:5000/team/app@sha256:abc", "registry.local%3A5000%2Fteam%2Fapp%40sha256%3Aabc"),
        ("my..volume", "my..volume"),
        ("...", "..."),
        (".hidden", ".hidden"),
        ("a/.../b", "a%2F...%2Fb"),
    ],
)
def test_slashes_and_dots_in_ordinary_names_are_still_encoded(segment: str, encoded: str) -> None:
    """Image references contain ``/``; only a ``.`` / ``..`` *part* is refused."""
    assert client.encode_segment(segment) == encoded


def test_invalid_path_error_is_a_value_error() -> None:
    assert issubclass(InvalidPathError, ValueError)
    with pytest.raises(InvalidPathError, match="at least one"):
        client.api_path()
    with pytest.raises(InvalidPathError, match="expected a string"):
        client.encode_segment(7)  # type: ignore[arg-type]


# ── what actually goes on the wire ────────────────────────────────────


def test_httpx_normalises_dot_segments() -> None:
    """Why rejection (not encoding) is needed: httpx rewrites ``..`` before sending.

    This pins the library behaviour the path-traversal bug relied on.  If it
    ever changes, the builder's checks are still correct — just less urgent.
    """
    request = httpx.Client(base_url=HOST).build_request("DELETE", "/api/agents/0/volumes/../containers/abc")
    assert request.url.raw_path == b"/api/agents/0/containers/abc"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "raw_path"),
    [
        ("foo?x=1", b"/api/agents/0/volumes/foo%3Fx%3D1"),
        ("a/b", b"/api/agents/0/volumes/a%2Fb"),
        ("up/containers/abc", b"/api/agents/0/volumes/up%2Fcontainers%2Fabc"),
        ("données", b"/api/agents/0/volumes/donn%C3%A9es"),
        ("a%2Fb", b"/api/agents/0/volumes/a%252Fb"),
    ],
)
async def test_request_url_keeps_hostile_names_inside_their_segment(httpx_mock: HTTPXMock, name: str, raw_path: bytes) -> None:
    """The raw request path httpx sends stays under ``/volumes/`` with no query string.

    (``../containers/abc``, the confirmed traversal, is not encoded but
    refused — see ``test_rejected_names_send_no_request``.)
    """
    httpx_mock.add_response(json={"success": True})
    await client.api_request("DELETE", client.agent_path("0", "volumes", name))
    request = httpx_mock.get_requests()[0]
    assert request.url.raw_path == raw_path
    assert request.url.query == b""
    assert request.url.raw_path.startswith(b"/api/agents/0/volumes/")
    assert b"/containers" not in request.url.raw_path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "%2e%2e",
        "%252e%252e",
        "../containers/abc",
        "x/../../containers/abc",
        "..%2Fcontainers%2Fabc",
        " ../containers/abc",
        "\t..",
        "..\n",
        ".. ",
        "%20..%2Fcontainers%2Fabc",
    ],
)
async def test_rejected_names_send_no_request(httpx_mock: HTTPXMock, name: str) -> None:
    """A rejected segment surfaces as an ``{"error": ...}`` result and nothing is sent."""

    @client.handle_api_errors
    async def remove_volume_like(volume: str) -> Any:
        return await client.api_request("DELETE", client.agent_path("0", "volumes", volume))

    result = await remove_volume_like(name)
    assert set(result) == {"error"}
    assert "Invalid path segment" in result["error"]
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/agents/0/volumes/../containers/abc",
        "/api/agents/0/volumes/./x",
        "/api/agents/0/volumes/%2e%2e/containers/abc",
        "/api/agents/0/volumes/x/..",
        "/api/agents/0/volumes/..%2Fcontainers%2Fabc",
        "/api/agents/0/volumes/x%2F%2e%2e%2Fy",
        "/api/agents/0/volumes/x%252F..%252Fy",
        "/api/agents/0/volumes/x?force=true",
        "/api/agents/0/volumes/x#frag",
        "api/agents/0/volumes",
        "",
        # network-path reference: httpx would take "evil.example" as the authority
        "//evil.example/x",
        "//a/api/agents/0/containers/abc",
        "/api//agents/0/volumes",
        "/api/agents/0/volumes/",
        "/api/agents/0/volumes\\..\\containers",
        "/api/agents/0/volumes/a\\b",
        # dot segment under more layers of percent-encoding than the check will peel
        "/api/%" + "25" * 12 + "2e%" + "25" * 12 + "2e/x",
        "/api/agents/0/volumes/%" + "25" * 20 + "41",
        # trimmed into a dot segment by the Docker client behind Arcane
        "/api/agents/0/volumes/%20..%2Fcontainers%2Fabc",
        "/api/agents/0/volumes/..%0A",
        "/api/agents/0/volumes/ ..",
        "/api/agents/0/volumes/%2520..",
        "/api/agents/0/volumes/a%00b",
    ],
)
async def test_api_request_refuses_unsafe_prebuilt_paths(httpx_mock: HTTPXMock, path: str) -> None:
    """Defence in depth for paths that bypassed the builders (f-strings, stored endpoints)."""
    with pytest.raises(InvalidPathError):
        await client.api_request("DELETE", path)
    with pytest.raises(InvalidPathError):
        await client.paginate_all(path)
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_api_request_path_error_is_bounded(httpx_mock: HTTPXMock) -> None:
    with pytest.raises(InvalidPathError) as excinfo:
        await client.api_request("GET", "/api/agents/0/volumes/../" + "x" * 100_000)
    assert len(str(excinfo.value)) < 300
    assert httpx_mock.get_requests() == []


# ── api_request ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_api_request_returns_json_and_sends_api_key(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=f"{HOST}/api/agents/0/projects/p1", method="GET", json={"id": "p1"})
    assert await client.api_request("get", client.agent_path("0", "projects", "p1")) == {"id": "p1"}
    request = httpx_mock.get_requests()[0]
    assert request.method == "GET"
    assert request.headers["X-Api-Key"] == "test-key-abc123"
    assert "X-Arcane-Agent-Token" not in request.headers
    assert request.content == b""


@pytest.mark.asyncio
async def test_api_request_params_json_and_agent_token(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(json={"ok": True})
    await client.api_request(
        "POST",
        client.agent_path("0", "projects", "p1", "deploy"),
        params={"action": "pull"},
        json={},
        agent_token="tok_abc",
    )
    request = httpx_mock.get_requests()[0]
    assert str(request.url) == f"{HOST}/api/agents/0/projects/p1/deploy?action=pull"
    assert request.content == b"{}"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["X-Arcane-Agent-Token"] == "tok_abc"


@pytest.mark.asyncio
async def test_api_request_multipart_fields(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(json={"ok": True})
    await client.api_request(
        "POST",
        client.agent_path("0", "projects"),
        files=client.multipart_fields({"project": '{"name": "x"}', "n": 3}),
    )
    request = httpx_mock.get_requests()[0]
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert b'name="project"\r\n\r\n{"name": "x"}' in request.content
    assert b'name="n"\r\n\r\n3' in request.content
    assert b"filename" not in request.content


@pytest.mark.asyncio
async def test_api_request_stream_parses_ndjson(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        text='{"activityId":"a1","type":"activity"}\n{"log":"pulling"}\n{"done":true}\n',
        headers={"content-type": "application/x-json-stream"},
    )
    result = await client.api_request("POST", client.agent_path("0", "projects", "p1", "build"), stream=True)
    assert result == {"success": True, "logs": ["pulling"], "activityId": "a1", "done": True}


@pytest.mark.asyncio
async def test_api_request_raw_returns_response_without_raising(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(method="HEAD", status_code=503)
    resp = await client.api_request("HEAD", client.agent_path("0", "system", "health"), raw=True)
    assert isinstance(resp, httpx.Response)
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_api_request_raises_http_status_error(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(status_code=404, text="nope")
    with pytest.raises(httpx.HTTPStatusError):
        await client.api_request("GET", client.agent_path("0", "projects", "missing"))


# ── error conversion ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_handle_api_errors_http_status_shape(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(status_code=404, text='{"detail":"project not found"}')

    @client.handle_api_errors
    async def tool() -> Any:
        return await client.api_request("GET", client.agent_path("0", "projects", "missing"))

    result = await tool()
    assert set(result) == {"error", "status_code", "detail"}
    assert result["status_code"] == 404
    assert result["detail"] == '{"detail":"project not found"}'
    assert "404 Not Found" in result["error"]
    assert "/api/agents/0/projects/missing" in result["error"]


@pytest.mark.asyncio
async def test_handle_api_errors_transport_and_decode_errors(httpx_mock: HTTPXMock) -> None:
    @client.handle_api_errors
    async def tool() -> Any:
        return await client.api_request("GET", client.agent_path("0", "projects"))

    httpx_mock.add_exception(httpx.ReadTimeout("timed out"))
    assert await tool() == {"error": "timed out"}

    httpx_mock.add_response(text="<html>not json</html>")
    result = await tool()
    assert set(result) == {"error"}


@pytest.mark.asyncio
async def test_handle_api_errors_unconfigured_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ARCANE_API_KEY", raising=False)

    @client.handle_api_errors
    async def tool() -> Any:
        return await client.api_request("GET", client.agent_path("0", "projects"))

    result = await tool()
    assert "ARCANE_BASE_URL and ARCANE_API_KEY must be set" in result["error"]


@pytest.mark.asyncio
async def test_handle_api_errors_passes_results_and_keeps_signature() -> None:
    import inspect

    @client.handle_api_errors
    async def tool(project_id: str, env_id: str = "0") -> Any:
        """Doc."""
        return {"project_id": project_id, "env_id": env_id}

    assert await tool("p1") == {"project_id": "p1", "env_id": "0"}
    assert tool.__name__ == "tool"
    assert tool.__doc__ == "Doc."
    assert list(inspect.signature(tool).parameters) == ["project_id", "env_id"]


# ── paginate_all ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_paginate_all_walks_pages_and_forwards_agent_token(httpx_mock: HTTPXMock) -> None:
    path = client.agent_path("0", "projects")
    httpx_mock.add_response(
        url=f"{HOST}{path}?start=0&limit=2",
        json={"success": True, "data": [{"id": 1}, {"id": 2}], "pagination": {"hasNextPage": True, "totalItems": 3}},
    )
    httpx_mock.add_response(
        url=f"{HOST}{path}?start=2&limit=2",
        json={"success": True, "data": [{"id": 3}], "pagination": {"hasNextPage": False, "totalItems": 3}},
    )
    result = await client.paginate_all(path, agent_token="tok_abc", page_size=2)
    assert [item["id"] for item in result["data"]] == [1, 2, 3]
    assert result["pagination"]["totalItems"] == 3
    requests = httpx_mock.get_requests()
    assert len(requests) == 2
    assert all(r.headers["X-Arcane-Agent-Token"] == "tok_abc" for r in requests)


@pytest.mark.asyncio
async def test_paginate_all_keeps_caller_params(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(json={"data": [], "pagination": {"hasNextPage": False}})
    await client.paginate_all(client.agent_path("0", "containers"), params={"all": "true"})
    request = httpx_mock.get_requests()[0]
    assert dict(request.url.params) == {"all": "true", "start": "0", "limit": "100"}
    assert "X-Arcane-Agent-Token" not in request.headers


@pytest.mark.asyncio
async def test_paginate_all_raises_http_status_error(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(status_code=500, text="boom")
    with pytest.raises(httpx.HTTPStatusError):
        await client.paginate_all(client.agent_path("0", "projects"))
