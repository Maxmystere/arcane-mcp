"""Shared test fixtures for arcane-mcp tests."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from arcane_mcp.tools import (
    activities,
    containers,
    environments,
    images,
    networks,
    ports,
    projects,
    registries,
    system,
    updater,
    volumes,
    vulnerabilities,
    webhooks,
)

#: Every resource tool module.  ``operations`` (confirm_operation, audit log) is
#: left out on purpose: which of its tools exist depends on the confirmation
#: mode at registration; tests that need them call :func:`register_operations`.
RESOURCE_MODULES = (
    activities,
    containers,
    environments,
    images,
    networks,
    ports,
    projects,
    registries,
    system,
    updater,
    volumes,
    vulnerabilities,
    webhooks,
)


@pytest.fixture(autouse=True)
def setup_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set default env vars for all tests."""
    monkeypatch.setenv("ARCANE_BASE_URL", "http://localhost:3552")
    monkeypatch.setenv("ARCANE_API_KEY", "test-key-abc123")


@pytest.fixture(autouse=True)
def isolated_safety_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """Every test gets its own audit log file and token store, and the ``token`` confirmation mode.

    * Without this the audit log of every write tool a test calls would land in
      the developer's ``~/.arcane-mcp-audit.log``.  ``audit_entries()`` reads
      the test's file.
    * ``ARCANE_MCP_CONFIRM=token``: ``mcp.call_tool`` has no MCP session, so the
      default mode (``elicit``) would fall back to the token flow anyway and
      add a note to every proposal.  Tests of the other modes set the variable
      themselves (``tests/test_confirmation.py``).
    """
    from arcane_mcp import audit, safety

    monkeypatch.setenv(audit.ENV_VAR, str(tmp_path / "audit.log"))
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "token")
    audit.reset_audit_log()
    monkeypatch.setattr(safety, "_token_store", None)
    yield
    audit.reset_audit_log()


def audit_entries(event: str | None = None) -> list[dict[str, Any]]:
    """The audit entries the current test has written so far (optionally one event type), oldest first."""
    from arcane_mcp import audit

    entries = audit.get_audit_log().tail(audit.MAX_TAIL)
    return [entry for entry in entries if event is None or entry.get("event") == event]


@pytest.fixture(autouse=True)
def clear_resolution_cache() -> Any:
    """Project name -> id resolutions are cached for 60 s; no test may see another test's."""
    from arcane_mcp import resolve

    resolve.clear_cache()
    yield
    resolve.clear_cache()


@pytest.fixture(autouse=True)
def fake_time(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """No test really waits: ``workflows.sleep`` advances a fake monotonic clock and records the delays.

    ``update_project_images`` polls for up to ``ARCANE_MCP_UPDATE_TIMEOUT``
    (300 s); with the catch-all responses of the route guards it would never
    settle and sleep for real.
    """
    from arcane_mcp import workflows

    now = [0.0]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(workflows, "sleep", sleep)
    monkeypatch.setattr(workflows, "clock", lambda: now[0])
    return slept


#: A project ID for tests that address a project by UUID (no lookup request is sent).
PROJECT_ID = "6b1f0c1e-7a3d-4c55-9e0f-2a6f3b1c9d10"


def project_lookup(name: str, project_id: str = PROJECT_ID, **extra: Any) -> dict[str, Any]:
    """The answer Arcane gives to ``GET /projects?name=<name>`` for one existing project."""
    return {
        "success": True,
        "data": [{"id": project_id, "name": name, "status": "running", **extra}],
        "pagination": {"totalItems": 1, "hasNextPage": False},
    }


def build_full_server() -> FastMCP:
    """A FastMCP server with every ``arcane_mcp.tools`` module registered, like the real one.

    Modules are discovered, not listed, so a new tool module is covered by the
    guards without being named anywhere.  The response-budget middleware is
    installed as ``arcane_mcp.server`` does, so tools without
    ``@handle_api_errors`` are limited too.
    """
    import importlib
    import pkgutil

    import arcane_mcp.tools as tools_pkg
    from arcane_mcp.budget import install_response_budget

    server = FastMCP("all-tools")
    for info in sorted(pkgutil.iter_modules(tools_pkg.__path__), key=lambda m: m.name):
        module = importlib.import_module(f"{tools_pkg.__name__}.{info.name}")
        register = getattr(module, "register", None)
        if callable(register):
            register(server)
    install_response_budget(server)
    return server


@pytest.fixture
def full_mcp() -> FastMCP:
    """Every tool registered (``operations`` included); audit log and token store are per test (``isolated_safety_state``)."""
    return build_full_server()


@pytest.fixture
def mcp() -> FastMCP:
    """Return a FastMCP instance with every resource tool module registered."""
    mcp = FastMCP("test-arcane")
    for module in RESOURCE_MODULES:
        module.register(mcp)
    return mcp


#: The keys of a token-mode proposal that carries no ``extra`` (see ``safety.propose_operation``).
PROPOSAL_KEYS = {"status", "confirmation_token", "expires_in_seconds", "action", "target", "classification", "warning", "next_step"}


async def call_tool(mcp: FastMCP, tool_name: str, **kwargs: Any) -> Any:
    """Call a registered MCP tool by name and return the raw result."""
    result = await mcp.call_tool(tool_name, kwargs)
    # ToolResult.content is a list of TextContent with .text as JSON
    if result.content and hasattr(result.content[0], "text"):
        return json.loads(result.content[0].text)
    return result.content


async def call_tool_error(mcp: FastMCP, tool_name: str, **kwargs: Any) -> str:
    """Call a tool that must fail and return the text of its MCP error.

    A failed call raises ``fastmcp.exceptions.ToolError`` on the server object;
    over MCP that is ``CallToolResult(isError=True)`` with this text
    (``tests/test_errors.py`` checks the wire form once).  A tool that returns
    a result instead fails the test.
    """
    with pytest.raises(ToolError) as caught:
        await mcp.call_tool(tool_name, kwargs)
    return str(caught.value)


async def call_tool_any(mcp: FastMCP, tool_name: str, **kwargs: Any) -> tuple[Any, str | None]:
    """``(result, None)`` or ``(None, MCP error text)`` — for guards that drive every tool and accept either outcome."""
    try:
        return await call_tool(mcp, tool_name, **kwargs), None
    except ToolError as exc:
        return None, str(exc)


def register_operations(mcp: FastMCP) -> FastMCP:
    """Register the safety/confirmation tools on an existing FastMCP instance."""
    from arcane_mcp.tools import operations

    operations.register(mcp)
    return mcp


def parse_multipart(request: Any) -> dict[str, str]:
    """Parse a ``multipart/form-data`` request into ``{part_name: text}``.

    Deliberately dependency-free: the tests only need plain text parts.
    """
    content_type = request.headers["content-type"]
    assert content_type.startswith("multipart/form-data"), content_type
    boundary = content_type.split("boundary=")[1].strip('"').encode()
    parts: dict[str, str] = {}
    for chunk in request.content.split(b"--" + boundary):
        if b"\r\n\r\n" not in chunk:
            continue
        head, body = chunk.split(b"\r\n\r\n", 1)
        if b'name="' not in head:
            continue
        name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
        if body.endswith(b"\r\n"):
            body = body[:-2]
        parts[name] = body.decode()
    return parts
