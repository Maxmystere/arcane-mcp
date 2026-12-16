"""Static guard: tool modules go through the shared request/path/proposal helpers.

The Phase 2 refactor removed ~127 hand-written ``try / raise_for_status /
except`` blocks and every f-string URL.  These checks read the tool modules'
source (no import side effects) so the old patterns cannot creep back in:

* no ``httpx`` / ``require_client`` / ``get_client`` in a tool module — only
  ``client.api_request`` talks to the HTTP client;
* no ``raise_for_status`` and no ``try`` block (``@tool(mcp)`` does it);
* every path handed to ``api_request`` / ``fetch_list`` / ``propose_operation``
  is built by ``agent_path`` / ``agent_collection_path`` / ``api_path``, and
  no argument of those builders is an f-string, a concatenation or a
  pre-joined ``"a/b"`` literal;
* a gated operation is only ever handed to ``safety.propose_operation``: no
  tool module touches the token store, the audit log or
  ``execute_operation`` (that would run an operation without confirmation);
* tools are registered with ``@tool(mcp)`` (``arcane_mcp.safety.tool``) and
  nothing else: it looks the function up in the classification table, sets
  the title and MCP annotations and applies ``handle_api_errors``.  A raw
  ``@mcp.tool()`` would register a tool without annotations — in every module,
  ``operations.py`` included.

``operations.py`` is the one documented exception to the other rules (see :data:`EXEMPT`).
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest
from fastmcp import FastMCP

from tests.conftest import RESOURCE_MODULES
from tests.test_spec_routes import TOOL_SCHEMAS

TOOLS_DIR = Path(__file__).resolve().parents[1] / "src" / "arcane_mcp" / "tools"

#: The local helper tools: ``confirm_operation`` / ``get_operation_status`` look
#: at the token store and ``read_audit_log`` at the audit log — the two things
#: no resource module may touch.  The registration rule applies to it as well.
EXEMPT = {"operations.py"}

ALL_MODULES = sorted(p for p in TOOLS_DIR.glob("*.py") if p.name != "__init__.py")
MODULES = [p for p in ALL_MODULES if p.name not in EXEMPT]
PATH_BUILDERS = {"agent_path", "agent_collection_path", "api_path"}
#: Helpers whose second positional argument is the request path ...
PATH_SECOND = {"api_request", "try_api_request"}
#: ... and whose first is.
PATH_FIRST = {"fetch_list", "fetch_events"}
HELPERS = (
    PATH_BUILDERS
    | PATH_SECOND
    | PATH_FIRST
    | {"propose_operation", "resolve_project", "lookup_project", "resolve_image_id", "resolve_container_id"}
)
FORBIDDEN_NAMES = {
    "httpx",
    "require_client",
    "get_client",
    "get_token_store",
    "TokenStore",
    "execute_operation",
    "confirm_proposed",
    "get_audit_log",
    "AuditLog",
    "parse_stream_response",
    "raise_for_status",
    "_build_headers",
    "env_path",
    "api_collection",
    "api_prefix",
}


def _called_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
    return None


def _is_builder_call(node: ast.AST) -> bool:
    return _called_name(node) in PATH_BUILDERS


def _registration_problems(tree: ast.AST) -> list[str]:
    """Tools must be registered with ``@tool(mcp)`` as their only decorator."""
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "tool" and isinstance(node.value, ast.Name) and node.value.id == "mcp":
            problems.append(f"line {node.lineno}: mcp.tool registers a tool without annotations (use @tool(mcp))")
        elif isinstance(node, (ast.Name, ast.alias)) and (node.id if isinstance(node, ast.Name) else node.name) == "handle_api_errors":
            problems.append(f"line {getattr(node, 'lineno', 0)}: handle_api_errors is applied by @tool(mcp); do not use it directly")
        elif isinstance(node, ast.AsyncFunctionDef):
            decorators = [ast.unparse(d) for d in node.decorator_list]
            if "tool(mcp)" in decorators and decorators != ["tool(mcp)"]:
                problems.append(f"tool {node.name}: @tool(mcp) must be the only decorator, got {decorators}")
    return problems


def _problems(source: str) -> list[str]:
    tree = ast.parse(source)
    problems: list[str] = []

    # Names bound to a builder result (``path = agent_path(...)``) count as built paths.
    built_names = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and _is_builder_call(node.value)
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    def is_built_path(node: ast.AST) -> bool:
        return _is_builder_call(node) or (isinstance(node, ast.Name) and node.id in built_names)

    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            problems.append(f"line {node.lineno}: try block (@tool(mcp) handles errors)")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            problems.append(f"line {node.lineno}: uses {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES:
            problems.append(f"line {node.lineno}: uses .{node.attr}")
        elif isinstance(node, ast.alias) and node.name.split(".")[0] in FORBIDDEN_NAMES:
            problems.append(f"imports {node.name}")
        elif isinstance(node, ast.Call):
            name = _called_name(node)
            if name in PATH_BUILDERS:
                for arg in node.args:
                    if isinstance(arg, (ast.JoinedStr, ast.BinOp)):
                        problems.append(f"line {node.lineno}: {name}() argument is built by interpolation/concatenation")
                    elif isinstance(arg, ast.Constant) and isinstance(arg.value, str) and "/" in arg.value:
                        problems.append(f"line {node.lineno}: {name}() argument {arg.value!r} is pre-joined")
            elif name in PATH_SECOND:
                if len(node.args) < 2 or not is_built_path(node.args[1]):
                    problems.append(f"line {node.lineno}: {name}() path does not come from a path builder")
            elif name in PATH_FIRST:
                if not node.args or not is_built_path(node.args[0]):
                    problems.append(f"line {node.lineno}: {name}() path does not come from a path builder")
            elif name == "propose_operation":
                endpoint = next((kw.value for kw in node.keywords if kw.arg == "endpoint"), None)
                executor = next((kw.value for kw in node.keywords if kw.arg == "executor"), None)
                if executor is not None:
                    # A named multi-step executor replaces the single stored request.
                    if endpoint is not None:
                        problems.append(f"line {node.lineno}: propose_operation() takes endpoint= or executor=, not both")
                elif endpoint is None or not is_built_path(endpoint):
                    problems.append(f"line {node.lineno}: propose_operation(endpoint=) does not come from a path builder")
    problems.extend(_registration_problems(tree))
    return problems


@pytest.mark.parametrize("module_path", MODULES, ids=lambda p: p.name)
def test_tool_module_uses_only_the_shared_helpers(module_path: Path) -> None:
    assert _problems(module_path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("module_path", ALL_MODULES, ids=lambda p: p.name)
def test_every_tool_is_registered_through_the_classification_table(module_path: Path) -> None:
    """No module — ``operations.py`` included — may register a tool that bypasses ``safety.TOOLS``."""
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    assert _registration_problems(tree) == []
    registered = [node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.decorator_list]
    assert registered, f"{module_path.name} registers no tool"


def test_all_tool_modules_are_checked() -> None:
    assert len(MODULES) == 13
    assert {p.name for p in TOOLS_DIR.glob("*.py")} - {p.name for p in MODULES} == EXEMPT | {"__init__.py"}


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ('async def f(c):\n    return await api_request("GET", f"/api/agents/0/containers/{c}")\n', "path builder"),
        ('async def f(c):\n    return await api_request("GET", agent_path("0", f"containers/{c}"))\n', "interpolation"),
        ('async def f():\n    return await api_request("GET", agent_path("0", "images/updates/check"))\n', "pre-joined"),
        ('async def f(c):\n    return await fetch_events("/api/events/agent/" + c, limit=5)\n', "path builder"),
        ('async def f(c):\n    return await propose_operation(action="a", target=c, endpoint="/api/x/" + c)\n', "path builder"),
        ('async def f(c):\n    return await fetch_list(f"/api/agents/0/projects/{c}")\n', "path builder"),
        ('async def f(c):\n    return await try_api_request("GET", "/api/agents/0/jobs")\n', "path builder"),
        ('async def f(c):\n    return await propose_operation(target=c, executor="x", endpoint=agent_path("0", c))\n', "not both"),
        ('@mcp.tool()\nasync def f(c):\n    return await fetch_list(agent_path("0", "projects"))\n', "without annotations"),
        ("@mcp.tool(title='x')\nasync def f(c):\n    return await resolve_project(c)\n", "without annotations"),
        ("@tool(mcp)\n@handle_api_errors\nasync def f(c):\n    return await resolve_project(c)\n", "only decorator"),
        ("from ..client import handle_api_errors\n", "applied by @tool(mcp)"),
        ("async def f(resp):\n    resp.raise_for_status()\n", "raise_for_status"),
        ("async def f():\n    try:\n        pass\n    except Exception:\n        pass\n", "try block"),
        ("async def f():\n    return get_token_store().create(action='a')\n", "get_token_store"),
        ("async def f(op):\n    return await execute_operation(op, mode='none')\n", "execute_operation"),
        ("async def f():\n    get_audit_log().write('x')\n", "get_audit_log"),
        ("import httpx\n", "httpx"),
    ],
)
def test_checker_flags_the_old_patterns(snippet: str, expected: str) -> None:
    """The guard itself: each pattern the refactor removed is reported."""
    problems = _problems(snippet)
    assert problems and any(expected in p for p in problems), problems


def test_checker_accepts_the_new_pattern() -> None:
    good = (
        "@tool(mcp)\n"
        "async def f(c, env_id='0'):\n"
        "    path = agent_path(env_id, 'containers', c)\n"
        "    await api_request('GET', path)\n"
        "    return await propose_operation(action='a', target=c, endpoint=agent_path(env_id, 'containers', c))\n"
    )
    assert _problems(good) == []
    listing = (
        "@tool(mcp)\n"
        "async def f(c, env_id='0'):\n"
        "    ref = await resolve_project(c, env_id)\n"
        "    await try_api_request('GET', agent_path(env_id, 'jobs'))\n"
        "    await fetch_list(agent_path(env_id, 'projects'), params={'search': c})\n"
        "    return await propose_operation(action='a', target=ref.id, executor='update_project_images', executor_args={})\n"
    )
    assert _problems(listing) == []


def test_conftest_fixture_registers_every_resource_tool() -> None:
    """The shared ``mcp`` fixture exposes every tool except the ``operations`` ones."""
    server = FastMCP("hygiene")
    for module in RESOURCE_MODULES:
        module.register(server)
    registered = {tool.name for tool in asyncio.run(server.list_tools())}
    operations_tools = {"confirm_operation", "read_audit_log", "get_operation_status"}
    assert registered == set(TOOL_SCHEMAS) - operations_tools
    assert operations_tools <= set(TOOL_SCHEMAS)
