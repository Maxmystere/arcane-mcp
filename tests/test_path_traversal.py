"""Path traversal guard for every tool and every string argument (review finding 4).

``remove_volume("../containers/abc")`` used to send ``DELETE
/api/agents/0/containers/abc``: IDs were interpolated into the URL and httpx
removes dot segments.  The per-module tests pin individual tools; this guard
covers *all* of them, including tools added later, without naming any.

For each registered tool, each string argument in turn is replaced by a
traversal payload while the other arguments keep their dummy values.  Then
exactly one of two things must hold:

* the argument is part of the URL path — the call is refused with an
  ``Invalid path segment`` error, **no** request is sent and **no**
  confirmation token is issued; or
* the argument is not part of the path (query, body, local) — the requests go
  to exactly the same paths as the benign call.

Either way no request path ever contains a dot segment, raw or encoded — nor
one that appears only after trimming whitespace (`` ../containers/abc``), which
is what the Docker client behind Arcane does to an ID before joining it into
its own URL.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

import pytest
from fastmcp import FastMCP

from arcane_mcp import resolve
from arcane_mcp import safety as safety_mod
from tests.conftest import call_tool
from tests.test_spec_routes import ARG_OVERRIDES, TOOL_SCHEMAS, _catch_all, build_full_server, dummy_arguments

#: Literal, encoded-slash, fully encoded and backslash forms of the same attack,
#: then the forms that only become a dot segment once the Docker client has
#: trimmed the ID (``strings.TrimSpace``): whitespace or a control character
#: next to the dots, literal or percent-encoded.
PAYLOADS = [
    "../containers/abc",
    "x/../../containers/abc",
    "..%2Fcontainers%2Fabc",
    "%2e%2e%2fcontainers%2fabc",
    "..\\containers\\abc",
    " ../containers/abc",
    "\t..",
    "..\n",
    ".. ",
    "%20..%2Fcontainers%2Fabc",
]

#: Arguments that must be recognised as path segments (a rename has to update this
#: on purpose).  The guard itself needs no list — this only proves it is not vacuous.
KNOWN_PATH_ARGUMENTS = {
    ("remove_volume", "name"),
    ("remove_volume", "env_id"),
    ("remove_container", "container_id"),
    ("kill_container", "container_id"),
    ("remove_image", "image_id"),
    ("remove_network", "network_id"),
    ("remove_project", "project"),
    ("get_project", "project"),
    ("update_project_images", "project"),
    ("update_project_images", "env_id"),
    ("restore_volume_backup", "backup_id"),
    ("delete_volume_backup", "backup_id"),
    ("delete_webhook", "webhook_id"),
    ("delete_registry", "registry_id"),
    ("delete_event", "event_id"),
    ("remove_environment", "env_id"),
    ("unignore_vulnerability", "ignore_id"),
    ("get_environment_events", "environment_id"),
    ("cancel_activity", "activity_id"),
    ("prune_system", "env_id"),
    ("run_updater", "env_id"),
    ("list_ports", "env_id"),
}


def _is_enum(schema: dict[str, Any]) -> bool:
    """Does the parameter only accept fixed values (``Literal[...]``, also when optional)?"""
    return "enum" in schema or "const" in schema or any(_is_enum(option) for option in schema.get("anyOf", []))


def _string_arguments(tool_name: str) -> list[str]:
    """String arguments that accept free text.

    Left out: ``ARG_OVERRIDES`` ones and enum-typed filters (``updates``,
    ``order``) — FastMCP rejects any other value before the tool runs.
    """
    fixed = ARG_OVERRIDES.get(tool_name, {})
    properties: dict[str, dict[str, Any]] = TOOL_SCHEMAS[tool_name].get("properties", {})
    return [
        name
        for name, value in dummy_arguments(tool_name).items()
        if isinstance(value, str) and name not in fixed and not _is_enum(properties.get(name, {}))
    ]


def _has_dot_part(raw_path: bytes) -> bool:
    decoded = raw_path.decode("ascii")
    for _ in range(8):
        if any(part.strip() in (".", "..") for part in decoded.replace("\\", "/").split("/")):
            return True
        decoded, previous = unquote(decoded), decoded
        if decoded == previous:
            break
    return False


@pytest.fixture
def full_mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> FastMCP:
    monkeypatch.setenv("ARCANE_MCP_AUDIT_LOG", str(tmp_path / "audit.log"))
    monkeypatch.setattr(safety_mod, "_audit_log", None)
    monkeypatch.setattr(safety_mod, "_token_store", None)
    return build_full_server()


async def _drive(server: FastMCP, httpx_mock: Any, tool_name: str, args: dict[str, Any]) -> tuple[Any, list[bytes]]:
    """Call the tool (following a confirmation token) and return ``(result, request paths)``."""
    resolve.clear_cache()  # every call must send the same lookups, cached name -> id or not
    seen = len(httpx_mock.get_requests())
    result = await call_tool(server, tool_name, **args)
    if isinstance(result, dict) and result.get("confirmation_token"):
        await call_tool(server, "confirm_operation", token=result["confirmation_token"])
    return result, [request.url.raw_path.split(b"?")[0] for request in httpx_mock.get_requests()[seen:]]


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("tool_name", sorted(TOOL_SCHEMAS))
async def test_no_string_argument_can_move_a_request_to_another_route(tool_name: str, full_mcp: FastMCP, httpx_mock: Any) -> None:
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    benign = dummy_arguments(tool_name)
    _, benign_paths = await _drive(full_mcp, httpx_mock, tool_name, benign)

    for argument in _string_arguments(tool_name):
        for payload in PAYLOADS:
            where = f"{tool_name}({argument}={payload!r})"
            tokens_before = len(safety_mod.get_token_store())
            result, paths = await _drive(full_mcp, httpx_mock, tool_name, {**benign, argument: payload})
            assert not any(_has_dot_part(path) for path in paths), f"{where} sent {paths}"
            if paths == benign_paths and not (isinstance(result, dict) and "Invalid path segment" in str(result.get("error", ""))):
                continue  # not a path argument: same route as the benign call
            assert isinstance(result, dict) and set(result) == {"error"}, f"{where} -> {result!r}, requests {paths}"
            assert "Invalid path segment" in result["error"], where
            assert paths == [], f"{where} was refused but still sent {paths}"
            assert len(safety_mod.get_token_store()) == tokens_before, f"{where} was refused but issued a token"

    for known_tool, argument in KNOWN_PATH_ARGUMENTS:
        if known_tool == tool_name:
            result, paths = await _drive(full_mcp, httpx_mock, tool_name, {**benign, argument: PAYLOADS[0]})
            assert set(result) == {"error"} and paths == [], f"{tool_name}.{argument} is no longer treated as a path segment"


def test_known_path_arguments_exist() -> None:
    for tool_name, argument in KNOWN_PATH_ARGUMENTS:
        assert argument in TOOL_SCHEMAS[tool_name].get("properties", {}), (
            f"{tool_name} has no argument {argument!r}; update KNOWN_PATH_ARGUMENTS"
        )


@pytest.mark.parametrize(
    ("raw_path", "expected"),
    [
        (b"/api/agents/0/volumes/data", False),
        (b"/api/agents/0/images/library%2Fnginx", False),
        (b"/api/agents/0/volumes/..%2Fcontainers%2Fabc", True),
        (b"/api/agents/0/volumes/%252e%252e", True),
        (b"/api/agents/0/volumes/..%5Cx", True),
        (b"/api/agents/0/volumes/%20..%2Fcontainers%2Fabc", True),
        (b"/api/agents/0/volumes/..%0A", True),
        (b"/api/agents/0/volumes/a%20b", False),
    ],
)
def test_dot_part_detector(raw_path: bytes, expected: bool) -> None:
    assert _has_dot_part(raw_path) is expected
