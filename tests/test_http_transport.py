"""The optional Streamable HTTP transport (``ARCANE_MCP_TRANSPORT=http``).

* The ASGI application of the real server is driven in-process
  (``httpx.ASGITransport``): nothing of it answers without the bearer token,
  with a ``Host`` that is not on the allowlist, or with a foreign ``Origin``.
* A missing or unusable token is a startup error; stdio stays the default and
  needs none of this.
* Once, the server really listens on a loopback port and a FastMCP client
  talks to it: tools, elicitation and progress work as they do over stdio.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.utilities.tests import run_server_async

from arcane_mcp import safety, toolsets, transport
from arcane_mcp.safety import ConfigurationError
from arcane_mcp.transport import (
    ALLOWED_HOSTS_ENV_VAR,
    HEALTH_PATH,
    HOST_ENV_VAR,
    MCP_PATH,
    PORT_ENV_VAR,
    TOKEN_ENV_VAR,
    TRANSPORT_ENV_VAR,
    HostRule,
    parse_authority,
    read_http_settings,
    read_transport,
)
from tests.conftest import audit_entries
from tests.test_confirmation import User, with_executor_tool

TOKEN = "t0ken-3f9c1e7a5b2d4c6e8f0a"
TOKEN_FILE_VAR = f"{TOKEN_ENV_VAR}_FILE"
CORE = {name for name, spec in safety.TOOLS.items() if spec.core}

HTTP_VARS = (TRANSPORT_ENV_VAR, HOST_ENV_VAR, PORT_ENV_VAR, TOKEN_ENV_VAR, TOKEN_FILE_VAR, ALLOWED_HOSTS_ENV_VAR)
SELECTION_VARS = (toolsets.TOOLSET_ENV_VAR, toolsets.INCLUDE_ENV_VAR, toolsets.EXCLUDE_ENV_VAR, toolsets.READ_ONLY_ENV_VAR)


def start_server(monkeypatch: pytest.MonkeyPatch, **env: str) -> FastMCP:
    """The real server (``server.build_server``) as it starts with these variables and no other transport or tool-set ones."""
    from arcane_mcp.server import build_server

    for variable in (*HTTP_VARS, *SELECTION_VARS):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    for variable, value in env.items():
        monkeypatch.setenv(variable, value)
    return build_server()


def http_server(monkeypatch: pytest.MonkeyPatch, **env: str) -> FastMCP:
    return start_server(monkeypatch, **{TRANSPORT_ENV_VAR: "http", TOKEN_ENV_VAR: TOKEN, **env})


@asynccontextmanager
async def http_client(server: FastMCP, host: str = "localhost:8000") -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client wired to the server's ASGI application, with its lifespan (the MCP session manager) running."""
    app = server.http_app(path=MCP_PATH)
    async with app.lifespan(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{host}") as client:
        yield client


def bearer(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
}


def rpc_result(response: httpx.Response) -> dict[str, Any]:
    """The JSON-RPC message of a Streamable HTTP answer (an SSE stream with one ``data:`` line, or plain JSON)."""
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("application/json"):
        return dict(response.json())
    (data,) = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:") and line[5:].strip()]
    return dict(json.loads(data))


async def list_tools_over_http(client: httpx.AsyncClient, headers: dict[str, str]) -> set[str]:
    """initialize -> initialized -> tools/list, as raw JSON-RPC over POST /mcp."""
    opened = await client.post(MCP_PATH, json=INITIALIZE, headers={**MCP_HEADERS, **headers})
    assert rpc_result(opened)["result"]["serverInfo"]["name"] == "arcane-mcp"
    session = {**MCP_HEADERS, **headers, "Mcp-Session-Id": opened.headers["mcp-session-id"]}
    notified = await client.post(MCP_PATH, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=session)
    assert notified.status_code == 202
    listed = await client.post(MCP_PATH, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=session)
    return {tool["name"] for tool in rpc_result(listed)["result"]["tools"]}


# ── the bearer token ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_token_is_401_on_every_path(monkeypatch: pytest.MonkeyPatch) -> None:
    async with http_client(http_server(monkeypatch)) as client:
        answers = [
            await client.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS),
            await client.get(MCP_PATH, headers={"Accept": "text/event-stream"}),
            await client.delete(MCP_PATH),
            await client.get(HEALTH_PATH),
            await client.get("/"),
            await client.get("/no/such/path"),
            await client.options(MCP_PATH, headers={"Access-Control-Request-Method": "POST"}),
        ]
    for answer in answers:
        assert answer.status_code == 401, answer.request.url
        assert answer.headers["www-authenticate"] == 'Bearer realm="arcane-mcp"'
        assert answer.json() == {"error": "Unauthorized"}
        assert "mcp-session-id" not in answer.headers


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer wrong-token-0000000000000000",
        f"Bearer {TOKEN[:-1]}",  # a prefix
        f"Bearer {TOKEN}x",  # the token and more
        f"Bearer {TOKEN.upper()}",
        f"Bearer {TOKEN} {TOKEN}",
        f"Basic {TOKEN}",
        f"Token {TOKEN}",
        TOKEN,  # no scheme
        "Bearer",
        "Bearer ",
        "",
    ],
)
@pytest.mark.asyncio
async def test_a_wrong_token_is_401(authorization: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async with http_client(http_server(monkeypatch)) as client:
        for path in (MCP_PATH, HEALTH_PATH):
            answer = await client.post(path, json=INITIALIZE, headers={**MCP_HEADERS, "Authorization": authorization})
            assert answer.status_code == 401
            presented = authorization.lower().startswith("bearer ") and bool(authorization[7:].strip())
            expected = 'Bearer realm="arcane-mcp"' + (', error="invalid_token"' if presented else "")
            assert answer.headers["www-authenticate"] == expected
            assert TOKEN not in answer.text


@pytest.mark.asyncio
async def test_the_token_is_not_accepted_anywhere_but_the_authorization_header(monkeypatch: pytest.MonkeyPatch) -> None:
    async with http_client(http_server(monkeypatch)) as client:
        for answer in (
            await client.get(HEALTH_PATH, params={"token": TOKEN, "access_token": TOKEN}),
            await client.get(HEALTH_PATH, headers={"X-Api-Key": TOKEN, "Proxy-Authorization": f"Bearer {TOKEN}"}),
            await client.get(HEALTH_PATH, headers={"Cookie": f"token={TOKEN}; Authorization=Bearer {TOKEN}"}),
            # two Authorization headers: which one would count?
            await client.get(
                HEALTH_PATH, headers=[("Authorization", f"Bearer {TOKEN}"), ("Authorization", "Bearer other-0000000000000000")]
            ),
        ):
            assert answer.status_code == 401


@pytest.mark.asyncio
async def test_the_right_token_lists_the_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    async with http_client(http_server(monkeypatch)) as client:
        assert await list_tools_over_http(client, bearer()) == CORE
        assert await list_tools_over_http(client, {"authorization": f"bearer   {TOKEN} "}) == CORE  # scheme is case-insensitive


@pytest.mark.asyncio
async def test_healthz_needs_the_token_and_asks_arcane_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """No ``httpx_mock`` here: a request to Arcane would be a real one and fail."""
    async with http_client(http_server(monkeypatch)) as client:
        assert (await client.get(HEALTH_PATH)).status_code == 401
        healthy = await client.get(HEALTH_PATH, headers=bearer())
        assert (healthy.status_code, healthy.json()) == (200, {"status": "ok"})
        assert (await client.get("/no/such/path", headers=bearer())).status_code == 404


@pytest.mark.asyncio
async def test_the_token_comes_from_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = tmp_path / "http-token"
    secret.write_text(f"{TOKEN}\n", encoding="utf-8")
    server = start_server(monkeypatch, **{TRANSPORT_ENV_VAR: "http", TOKEN_FILE_VAR: str(secret)})
    async with http_client(server) as client:
        assert (await client.get(HEALTH_PATH, headers=bearer())).status_code == 200
        assert (await client.get(HEALTH_PATH, headers=bearer(TOKEN + "\n".strip() + "x"))).status_code == 401


# ── Host and Origin ────────────────────────────────────────────────────


@pytest.mark.parametrize("host", ["localhost", "localhost:8000", "LOCALHOST:9", "127.0.0.1:8000", "[::1]:8000", "[::1]"])
@pytest.mark.asyncio
async def test_loopback_hosts_are_allowed_by_default(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async with http_client(http_server(monkeypatch)) as client:
        assert (await client.get(HEALTH_PATH, headers={**bearer(), "Host": host})).status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "evil.example:8000",
        "localhost.evil.example",
        "evil.example.localhost",
        "127.0.0.1.nip.io",
        "localhost:8000@evil.example",
        "localhost:8000, evil.example",
        "localhost:port",
        "localhost:0",
        "localhost:65536",
        "localhost.",
        "::1",
        "[::1",
        "0.0.0.0:8000",
        "arcane-mcp:8000",  # not configured here
        "",
    ],
)
@pytest.mark.asyncio
async def test_another_host_is_refused_even_with_the_token(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async with http_client(http_server(monkeypatch)) as client:
        for path in (MCP_PATH, HEALTH_PATH):
            answer = await client.post(path, json=INITIALIZE, headers={**MCP_HEADERS, **bearer(), "Host": host})
            assert (answer.status_code, answer.json()) == (421, {"error": "Host not allowed"})
            assert "www-authenticate" not in answer.headers


@pytest.mark.asyncio
async def test_a_request_without_exactly_one_host_header_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP/1.0 without Host, or two Host headers — straight at the ASGI application."""
    app = http_server(monkeypatch).http_app(path=MCP_PATH)
    for hosts in ([], [b"localhost:8000", b"localhost:8000"], [b"localhost", b"evil.example"]):
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any], sent: list[dict[str, Any]] = sent) -> None:
            sent.append(message)

        headers = [(b"host", host) for host in hosts] + [(b"authorization", f"Bearer {TOKEN}".encode())]
        scope = {"type": "http", "method": "GET", "path": HEALTH_PATH, "raw_path": b"/healthz", "query_string": b"", "headers": headers}
        async with app.lifespan(app):
            await app({**scope, "app": app, "http_version": "1.1", "scheme": "http"}, receive, send)
        assert sent[0]["status"] == 421


@pytest.mark.asyncio
async def test_configured_hosts_and_the_bind_host_are_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    server = http_server(
        monkeypatch, **{HOST_ENV_VAR: "192.0.2.10", ALLOWED_HOSTS_ENV_VAR: " arcane-mcp:8000 , MCP.Example.org ,, [2001:db8::1]:443 "}
    )
    allowed = [
        "arcane-mcp:8000",
        "mcp.example.org",
        "mcp.example.org:443",
        "192.0.2.10:8000",
        "192.0.2.10",
        "[2001:db8::1]:443",
        "localhost:1",
    ]
    refused = ["arcane-mcp", "arcane-mcp:8001", "example.org", "192.0.2.11:8000", "[2001:db8::1]", "[2001:db8::1]:8000"]
    async with http_client(server) as client:
        for host in allowed:
            assert (await client.get(HEALTH_PATH, headers={**bearer(), "Host": host})).status_code == 200, host
        for host in refused:
            assert (await client.get(HEALTH_PATH, headers={**bearer(), "Host": host})).status_code == 421, host


@pytest.mark.parametrize("bind", ["0.0.0.0", "::"])
@pytest.mark.asyncio
async def test_a_wildcard_bind_address_adds_no_allowed_host(bind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    server = http_server(monkeypatch, **{HOST_ENV_VAR: bind})
    assert [str(rule) for rule in read_http_settings().allowed_hosts] == ["localhost", "127.0.0.1", "[::1]"]
    async with http_client(server) as client:
        assert (await client.get(HEALTH_PATH, headers={**bearer(), "Host": "10.0.0.5:8000"})).status_code == 421


@pytest.mark.parametrize(
    ("origin", "status"),
    [
        ("http://localhost:8000", 200),
        ("https://localhost", 200),
        ("http://127.0.0.1:5173", 200),
        ("http://mcp.example.org", 200),
        ("https://evil.example", 403),
        ("http://localhost.evil.example", 403),
        ("http://localhost:8000@evil.example", 403),
        ("null", 403),
        ("file://", 403),
        ("localhost:8000", 403),
        ("", 403),
    ],
)
@pytest.mark.asyncio
async def test_an_origin_must_name_an_allowed_host(origin: str, status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """A browser sends Origin; a page of another site must not reach the server even if it somehow had the token."""
    async with http_client(http_server(monkeypatch, **{ALLOWED_HOSTS_ENV_VAR: "mcp.example.org"})) as client:
        answer = await client.get(HEALTH_PATH, headers={**bearer(), "Origin": origin})
        assert answer.status_code == status
        if status == 403:
            assert answer.json() == {"error": "Origin not allowed"}
            assert "access-control-allow-origin" not in answer.headers


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Example.ORG", ("example.org", None)),
        ("example.org:8443", ("example.org", 8443)),
        ("[::1]", ("[::1]", None)),
        ("[2001:DB8::1]:80", ("[2001:db8::1]", 80)),
        ("http://example.org", None),
        ("example.org/path", None),
        ("*.example.org", None),
        ("example.org:*", None),
        ("user@example.org", None),
        ("a b", None),
        ("::1", None),
        ("[::1]x", None),
        ("[]", None),
        ("[zz]", None),
        (":80", None),
        ("example.org:", None),
        ("example.org:٣", None),
        ("x" * 256, None),
    ],
)
def test_parse_authority(value: str, expected: tuple[str, int | None] | None) -> None:
    assert parse_authority(value) == expected


def test_host_rule() -> None:
    assert HostRule("a").matches("a", None) and HostRule("a").matches("a", 1) and not HostRule("a").matches("b", None)
    assert HostRule("a", 1).matches("a", 1) and not HostRule("a", 1).matches("a", 2) and not HostRule("a", 1).matches("a", None)


# ── the token never shows ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_token_is_in_no_log_line_and_no_audit_entry(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        server = http_server(monkeypatch)
        async with http_client(server) as client:
            assert (await client.get(HEALTH_PATH)).status_code == 401
            assert (await client.get(HEALTH_PATH, headers=bearer(TOKEN[:-1]))).status_code == 401
            assert (await client.get(HEALTH_PATH, headers={**bearer(), "Host": "evil.example"})).status_code == 421
            assert (await client.get(HEALTH_PATH, headers={**bearer(), "Origin": "https://evil.example"})).status_code == 403
            assert await list_tools_over_http(client, bearer()) == CORE
    # Every logger at DEBUG: this package, FastMCP, the MCP SDK, Starlette.
    text = caplog.text
    assert "arcane_mcp.transport" in text and "mcp.server" in text
    assert TOKEN not in text and TOKEN[:-1] not in text
    assert "transport: http on 127.0.0.1:8000/mcp (bearer token required; allowed hosts: localhost, 127.0.0.1, [::1])" in text
    refusals = [record.getMessage() for record in caplog.records if record.name == "arcane_mcp.transport"]
    assert refusals == [
        "HTTP request refused (401): no bearer token; GET '/healthz' from 127.0.0.1",
        "HTTP request refused (401): wrong bearer token; GET '/healthz' from 127.0.0.1",
        "HTTP request refused (421): Host 'evil.example' is not allowed; GET '/healthz' from 127.0.0.1",
        "HTTP request refused (403): Origin 'https://evil.example' is not allowed; GET '/healthz' from 127.0.0.1",
    ]
    settings = read_http_settings()
    assert TOKEN not in repr(settings) and TOKEN not in settings.describe() and settings.token == TOKEN
    assert TOKEN not in json.dumps(audit_entries())


@pytest.mark.asyncio
async def test_a_refusal_log_line_is_bounded_and_escaped(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    async with http_client(http_server(monkeypatch)) as client:
        with caplog.at_level(logging.WARNING, logger="arcane_mcp.transport"):
            await client.get("/" + "a" * 500, headers={"Host": "evil\x1b[31m.example" + "x" * 500})
    (line,) = [record.getMessage() for record in caplog.records]
    assert len(line) < 300 and "\x1b" not in line and "\n" not in line


# ── configuration: fail closed ─────────────────────────────────────────


def test_stdio_is_the_default_and_needs_no_token(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="arcane_mcp.server"):
        server = start_server(monkeypatch)
        start_server(monkeypatch, **{TRANSPORT_ENV_VAR: " STDIO "})
        # The HTTP variables are not read in stdio mode — not even a broken one stops a stdio server.
        start_server(monkeypatch, **{PORT_ENV_VAR: "nope", TOKEN_FILE_VAR: "/no/such/file"})
    assert read_transport() == "stdio"
    assert caplog.text.count("confirmation mode: elicit; transport: stdio") == 3
    assert server.name == "arcane-mcp"


def test_main_runs_stdio_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    import arcane_mcp.server as entrypoint

    for variable in HTTP_VARS:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("FASTMCP_TRANSPORT", "http")  # FastMCP's own switch does not turn this server into a network service
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(entrypoint.mcp, "run", lambda **kwargs: calls.append(kwargs))
    entrypoint.main()
    assert calls == [{"transport": "stdio"}]


def test_main_runs_http_where_it_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    import arcane_mcp.server as entrypoint

    for variable in HTTP_VARS:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv(TRANSPORT_ENV_VAR, "http")
    monkeypatch.setenv(TOKEN_ENV_VAR, TOKEN)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(entrypoint.mcp, "run", lambda **kwargs: calls.append(kwargs))
    entrypoint.main()
    monkeypatch.setenv(HOST_ENV_VAR, "[::1]")
    monkeypatch.setenv(PORT_ENV_VAR, "9443")
    entrypoint.main()
    assert calls == [
        {"transport": "http", "host": "127.0.0.1", "port": 8000, "path": "/mcp"},
        {"transport": "http", "host": "::1", "port": 9443, "path": "/mcp"},
    ]
    monkeypatch.delenv(TOKEN_ENV_VAR)
    with pytest.raises(ConfigurationError, match="needs a bearer token"):
        entrypoint.main()
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({TRANSPORT_ENV_VAR: "http", TOKEN_ENV_VAR: ""}, f"set {TOKEN_ENV_VAR} or {TOKEN_FILE_VAR}"),
        ({TRANSPORT_ENV_VAR: "http", TOKEN_ENV_VAR: "   "}, "no unauthenticated HTTP mode"),
        ({TRANSPORT_ENV_VAR: "http", TOKEN_ENV_VAR: "short-secret"}, "shorter than 16 characters"),
        ({TRANSPORT_ENV_VAR: "http", TOKEN_ENV_VAR: "with space 0123456789abcdef"}, "visible ASCII"),
        ({TRANSPORT_ENV_VAR: "http", TOKEN_ENV_VAR: "geheim-äöü-0123456789abcdef"}, "visible ASCII"),
        ({TRANSPORT_ENV_VAR: "http", TOKEN_FILE_VAR: "/no/such/arcane-token"}, "cannot be read"),
        ({TRANSPORT_ENV_VAR: "http", PORT_ENV_VAR: "http"}, f"{PORT_ENV_VAR}='http' is not a port"),
        ({TRANSPORT_ENV_VAR: "http", PORT_ENV_VAR: "0"}, "is not a port"),
        ({TRANSPORT_ENV_VAR: "http", PORT_ENV_VAR: "70000"}, "is not a port"),
        ({TRANSPORT_ENV_VAR: "http", HOST_ENV_VAR: "http://0.0.0.0"}, "is not a host name or IP address"),
        ({TRANSPORT_ENV_VAR: "http", HOST_ENV_VAR: "localhost:8000"}, "is not a host name or IP address"),
        (
            {TRANSPORT_ENV_VAR: "http", ALLOWED_HOSTS_ENV_VAR: "ok.example, https://mcp.example.org"},
            "'https://mcp.example.org' is not host or host:port",
        ),
        ({TRANSPORT_ENV_VAR: "http", ALLOWED_HOSTS_ENV_VAR: "*"}, "is not host or host:port"),
        ({TRANSPORT_ENV_VAR: "http", ALLOWED_HOSTS_ENV_VAR: "*.example.org"}, "is not host or host:port"),
        ({TRANSPORT_ENV_VAR: "sse"}, "'sse' is not a transport; use one of: stdio, http"),
        ({TRANSPORT_ENV_VAR: "streamable-http"}, "is not a transport"),
        ({TRANSPORT_ENV_VAR: "https"}, "is not a transport"),
    ],
)
def test_the_server_does_not_start(env: dict[str, str], named: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ConfigurationError) as caught:
        # the token is valid unless the case sets it
        start_server(monkeypatch, **({} if TOKEN_ENV_VAR in env or TOKEN_FILE_VAR in env else {TOKEN_ENV_VAR: TOKEN}), **env)
    text = str(caught.value)
    assert named in text
    assert TOKEN not in text and "short-secret" not in text and "0123456789abcdef" not in text


def test_token_and_token_file_together_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = tmp_path / "http-token"
    secret.write_text("file-token-0123456789abcdef", encoding="utf-8")
    with pytest.raises(ConfigurationError) as caught:
        http_server(monkeypatch, **{TOKEN_FILE_VAR: str(secret)})
    assert f"{TOKEN_ENV_VAR} and {TOKEN_FILE_VAR} are both set" in str(caught.value)
    assert TOKEN not in str(caught.value) and "file-token" not in str(caught.value)


def test_importing_the_entrypoint_fails_closed_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """``arcane_mcp.server`` builds its server at import: with ``http`` and no token the process ends before it listens."""
    import importlib
    import sys

    for variable in HTTP_VARS:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv(TRANSPORT_ENV_VAR, "http")
    saved = sys.modules.pop("arcane_mcp.server", None)
    try:
        with pytest.raises(ConfigurationError, match="needs a bearer token"):
            importlib.import_module("arcane_mcp.server")
    finally:
        sys.modules.pop("arcane_mcp.server", None)
        if saved is not None:
            sys.modules["arcane_mcp.server"] = saved


@pytest.mark.parametrize("kind", ["http", "streamable-http", "sse"])
@pytest.mark.asyncio
async def test_there_is_no_way_to_an_http_application_without_the_guard(kind: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``fastmcp run server.py --transport http`` on a server configured for stdio: FastMCP asks ``http_app`` too."""
    server = start_server(monkeypatch)  # stdio, no token
    with pytest.raises(ConfigurationError, match="needs a bearer token"):
        server.http_app(transport=kind)
    with pytest.raises(ConfigurationError, match="needs a bearer token"):
        await server.run_http_async(transport=kind, show_banner=False, port=1)

    monkeypatch.setenv(TOKEN_ENV_VAR, TOKEN)
    app = server.http_app(transport=kind)
    async with app.lifespan(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        for path in ("/mcp", "/sse", "/messages/", HEALTH_PATH):
            assert (await client.get(path)).status_code == 401
        assert (await client.get(HEALTH_PATH, headers=bearer())).status_code == 200


@pytest.mark.asyncio
async def test_a_websocket_does_not_pass_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    app = http_server(monkeypatch).http_app(path=MCP_PATH)
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    headers = [(b"host", b"localhost"), (b"authorization", f"Bearer {TOKEN}".encode())]
    await app({"type": "websocket", "path": MCP_PATH, "headers": headers, "app": app}, receive, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]


# ── a real client over a real socket: tools, elicitation, progress ─────


@asynccontextmanager
async def listening(server: FastMCP) -> AsyncIterator[str]:
    async with run_server_async(server, path=MCP_PATH) as url:
        yield url


@pytest.mark.asyncio
async def test_a_client_without_the_token_cannot_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    async with listening(http_server(monkeypatch)) as url:
        for auth in (None, "wrong-token-0000000000000000"):
            with pytest.raises(httpx.HTTPStatusError) as caught:
                async with Client(StreamableHttpTransport(url, auth=auth)):
                    pass
            assert caught.value.response.status_code == 401
        async with httpx.AsyncClient() as raw:  # uvicorn hands the real Host header on
            assert (await raw.get(url.replace(MCP_PATH, HEALTH_PATH), headers={**bearer(), "Host": "evil.example"})).status_code == 421
            assert (await raw.get(url.replace(MCP_PATH, HEALTH_PATH), headers=bearer())).status_code == 200


@pytest.mark.asyncio
async def test_elicitation_and_progress_work_over_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default confirmation mode end to end: the tool asks the user through the HTTP session and reports progress."""
    progress: list[tuple[float, float | None, str | None]] = []

    async def on_progress(done: float, total: float | None, message: str | None) -> None:
        progress.append((done, total, message))

    user = User("yes")
    server = with_executor_tool(http_server(monkeypatch))
    async with listening(server) as url:
        async with Client(StreamableHttpTransport(url, auth=TOKEN), elicitation_handler=user, progress_handler=on_progress) as session:
            assert {tool.name for tool in await session.list_tools()} == CORE
            result = await session.call_tool("update_project_images", {})
    assert result.data == {"success": True, "stage": "done", "name": "radarr"}
    assert progress == [(1, None, "pull radarr"), (2, None, "redeploy radarr"), (3, None, "wait radarr")]
    assert len(user.messages) == 1 and user.messages[0].endswith("Run it?")
    assert [(entry["event"], entry["mode"]) for entry in audit_entries()] == [
        ("operation_proposed", "elicit"),
        ("operation_approved", "elicit"),
        ("operation_result", "elicit"),
    ]


@pytest.mark.asyncio
async def test_a_declined_elicitation_over_http_runs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    user = User("decline")
    server = with_executor_tool(http_server(monkeypatch))
    async with listening(server) as url:
        async with Client(StreamableHttpTransport(url, auth=TOKEN), elicitation_handler=user) as session:
            result = await session.call_tool("update_project_images", {})
    assert result.data["status"] == "declined" and result.data["executed"] is False
    assert [entry["event"] for entry in audit_entries()] == ["operation_proposed", "operation_declined"]


def test_transport_module_exports_what_the_docs_name() -> None:
    assert (transport.DEFAULT_HOST, transport.DEFAULT_PORT, transport.MCP_PATH, transport.HEALTH_PATH) == (
        "127.0.0.1",
        8000,
        "/mcp",
        "/healthz",
    )
