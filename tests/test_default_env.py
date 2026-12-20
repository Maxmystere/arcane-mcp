"""``ARCANE_MCP_DEFAULT_ENV``: one variable, read in one place, is every tool's ``env_id`` default.

* ``client.read_default_env_id`` is the only reader; the value is held to the
  rules of a path segment and a bad one stops the import (= the server start).
* Every tool that has an optional ``env_id`` shows the configured value as its
  schema default and sends its requests there; an explicit ``env_id`` wins.
* The real entrypoint is started in a subprocess with the variable set, so the
  chain environment -> constant -> schema is checked on the server itself.
"""

from __future__ import annotations

import importlib
import json
import os
import pkgutil
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP

import arcane_mcp.tools as tools_pkg
from arcane_mcp import client, resolve, safety, workflows
from arcane_mcp.client import DEFAULT_ENV_VAR, DefaultEnvironmentError, read_default_env_id
from tests.conftest import PROJECT_ID, audit_entries, call_tool, call_tool_any, call_tool_error, project_listed, register_operations
from tests.test_path_traversal import PAYLOADS
from tests.test_spec_routes import TOOL_SCHEMAS, _catch_all, dummy_arguments

REMOTE = "3f2c9a70-1b1d-4a57-9d0c-5b7c0f6e2a11"
SRC = Path(client.__file__).parent

pytestmark = pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)


# ── the reader ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, "0"),
        ({DEFAULT_ENV_VAR: ""}, "0"),
        ({DEFAULT_ENV_VAR: "0"}, "0"),
        ({DEFAULT_ENV_VAR: REMOTE}, REMOTE),
        ({DEFAULT_ENV_VAR: "nas 1"}, "nas 1"),
    ],
)
def test_default_env_is_read_from_the_variable(environ: dict[str, str], expected: str) -> None:
    assert read_default_env_id(environ) == expected


def test_default_env_reads_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DEFAULT_ENV_VAR, REMOTE)
    assert read_default_env_id() == REMOTE
    assert client.DEFAULT_ENV_ID == "0"  # read once, at import (tests/__init__.py pins it)


@pytest.mark.parametrize("value", [*PAYLOADS, " ", " 0", "0\n", "x" * 1025])
def test_a_bad_default_env_is_refused(value: str) -> None:
    """The value is a path segment of every request: the rules of ``encode_segment`` apply to it."""
    with pytest.raises(DefaultEnvironmentError) as caught:
        read_default_env_id({DEFAULT_ENV_VAR: value})
    text = str(caught.value)
    assert text.startswith(f"{DEFAULT_ENV_VAR}=") and "not a valid environment ID" in text and "list_environments" in text
    assert len(text) < 400


def test_the_variable_is_read_in_one_place() -> None:
    """No module but ``client`` names the variable or looks at the environment for it."""
    readers = [path.name for path in SRC.rglob("*.py") if "ARCANE_MCP_DEFAULT_ENV" in path.read_text(encoding="utf-8")]
    assert readers == ["client.py"]
    calls = [
        path.name for path in SRC.rglob("*.py") for _ in re.findall(r"(?<!def )read_default_env_id\(", path.read_text(encoding="utf-8"))
    ]
    assert calls == ["client.py"]  # DEFAULT_ENV_ID = read_default_env_id()


def test_no_module_hard_codes_the_local_environment_as_a_default() -> None:
    offenders = [
        f"{path.relative_to(SRC)}:{number}"
        for path in SRC.rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if re.search(r"""env_id[^=\n]*=\s*["']0["']|get\(\s*["']env_id["']\s*,\s*["']""", line)
    ]
    assert offenders == []


# ── every tool follows it ──────────────────────────────────────────────


def _tool_modules() -> list[Any]:
    return [importlib.import_module(f"{tools_pkg.__name__}.{info.name}") for info in pkgutil.iter_modules(tools_pkg.__path__)]


@pytest.fixture
def remote_default_mcp(monkeypatch: pytest.MonkeyPatch) -> FastMCP:
    """Every tool module registered as it is when ``ARCANE_MCP_DEFAULT_ENV`` names a remote environment."""
    for module in (client, resolve, safety, workflows, *_tool_modules()):
        if hasattr(module, "DEFAULT_ENV_ID"):
            monkeypatch.setattr(module, "DEFAULT_ENV_ID", REMOTE)
    server = FastMCP("remote-default")
    for module in _tool_modules():
        if callable(getattr(module, "register", None)):
            module.register(server)
    return server


@pytest.mark.asyncio
async def test_every_optional_env_id_shows_the_configured_default(remote_default_mcp: FastMCP, mcp: FastMCP) -> None:
    configured = {tool.name: tool.parameters for tool in await remote_default_mcp.list_tools()}
    with_default = 0
    for name, schema in configured.items():
        env_id = schema["properties"].get("env_id")
        if env_id is None or "env_id" in schema.get("required", []):
            continue  # global routes; get_environment & co. take the id of the environment they are about
        assert env_id == {"default": REMOTE, "type": "string"}, name
        with_default += 1
    assert with_default > 100
    # ... and the usual server shows "0" on the same tools
    for tool in await mcp.list_tools():
        env_id = tool.parameters["properties"].get("env_id")
        if env_id is not None and "env_id" not in tool.parameters.get("required", []):
            assert env_id == {"default": "0", "type": "string"}, tool.name


@pytest.mark.asyncio
async def test_requests_go_to_the_default_environment(remote_default_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"success": True, "data": [], "pagination": {"totalItems": 0, "hasNextPage": False}})
    await call_tool(remote_default_mcp, "list_containers")
    await call_tool(remote_default_mcp, "start_container", container="web")
    await call_tool(remote_default_mcp, "list_containers", env_id="0")  # an explicit env_id still wins
    assert [request.url.path for request in httpx_mock.get_requests()] == [
        f"/api/agents/{REMOTE}/containers",
        f"/api/agents/{REMOTE}/containers/web",
        "/api/agents/0/containers",
    ]
    assert audit_entries("operation_result")[-1]["env_id"] == REMOTE


@pytest.mark.asyncio
async def test_gated_operations_and_executors_use_the_default_environment(remote_default_mcp: FastMCP, httpx_mock: Any) -> None:
    project_listed(httpx_mock, PROJECT_ID, "radarr", env_id=REMOTE, reusable=True)
    httpx_mock.add_response(method="POST", json={"success": True}, is_reusable=True)
    for tool_name in ("restart_project", "redeploy_project"):  # one plain request, one executor
        proposal = await call_tool(remote_default_mcp, tool_name, project=PROJECT_ID)
        await call_tool(remote_default_mcp, "confirm_operation", token=proposal["confirmation_token"])
    paths = {request.url.path for request in httpx_mock.get_requests()}
    assert paths == {
        f"/api/agents/{REMOTE}/projects",  # the UUID check (the project list, never the project record)
        f"/api/agents/{REMOTE}/projects/{PROJECT_ID}",
        f"/api/agents/{REMOTE}/projects/{PROJECT_ID}/deploy",
    }
    assert {entry["env_id"] for entry in audit_entries()} == {REMOTE}


@pytest.mark.asyncio
async def test_path_validation_still_applies_to_env_id(mcp: FastMCP, httpx_mock: Any) -> None:
    register_operations(mcp)
    for bad in ("..", "../0", "", "0/../1"):
        assert "Invalid path segment" in await call_tool_error(mcp, "list_containers", env_id=bad)
        assert "Invalid path segment" in await call_tool_error(mcp, "remove_volume", name="data", env_id=bad)
    assert httpx_mock.get_requests() == []


# ── the real entrypoint ────────────────────────────────────────────────

_LIST_DEFAULTS = (
    "import asyncio, json\n"
    "from arcane_mcp.server import mcp\n"
    "tools = asyncio.run(mcp.list_tools())\n"
    "print(json.dumps(sorted({t.parameters['properties']['env_id'].get('default', '<required>')"
    " for t in tools if 'env_id' in t.parameters['properties']})))\n"
)


def _start_server(value: str | None, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {key: item for key, item in os.environ.items() if key != DEFAULT_ENV_VAR}
    env.update(ARCANE_MCP_AUDIT_LOG="stderr", ARCANE_MCP_CONFIRM="none", ARCANE_MCP_TOOLSET="full")
    if value is not None:
        env[DEFAULT_ENV_VAR] = value
    # cwd without a .env file: load_dotenv() must not supply the variable
    return subprocess.run([sys.executable, "-c", _LIST_DEFAULTS], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)


def test_server_schema_shows_the_effective_default(tmp_path: Path) -> None:
    done = _start_server(REMOTE, tmp_path)
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == sorted(["<required>", REMOTE])
    done = _start_server(None, tmp_path)
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == sorted(["<required>", "0"])


def test_server_does_not_start_with_a_bad_default_env(tmp_path: Path) -> None:
    done = _start_server("../0", tmp_path)
    assert done.returncode != 0
    assert "DefaultEnvironmentError: ARCANE_MCP_DEFAULT_ENV='../0' is not a valid environment ID" in done.stderr
    assert done.stdout == ""


# ── an env_id that is accepted is an env_id that is sent ────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", sorted(name for name, schema in TOOL_SCHEMAS.items() if "env_id" in schema.get("properties", {})))
async def test_a_tool_that_takes_env_id_sends_it(tool_name: str, full_mcp: FastMCP, httpx_mock: Any) -> None:
    """The registry tools took an ``env_id`` nothing read: a model could believe it had acted on one environment's registries."""
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    arguments = dummy_arguments(tool_name)
    result, _ = await call_tool_any(full_mcp, tool_name, **arguments)
    if isinstance(result, dict) and result.get("confirmation_token"):
        await call_tool_any(full_mcp, "confirm_operation", token=result["confirmation_token"])
    paths = [request.url.path for request in httpx_mock.get_requests()]
    assert any(f"/{arguments['env_id']}" in path for path in paths), f"{tool_name} never sends its env_id (requests: {paths})"


def test_the_global_registry_tools_have_no_env_id() -> None:
    registry_tools = sorted(name for name in TOOL_SCHEMAS if "registr" in name)
    assert len(registry_tools) == 6
    assert all("env_id" not in TOOL_SCHEMAS[name].get("properties", {}) for name in registry_tools)
