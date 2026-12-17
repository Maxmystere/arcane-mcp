"""Credentials come from the server's configuration, never from the model (brief Phase 5, HERMES item 4).

* **Schemas.**  No tool has a parameter whose name looks like a credential,
  except the entries of :data:`ALLOWED` — each with the reason it has to be
  there.  The check runs on the schemas of both tool sets (with and without
  the token tools).
* **Headers.**  ``X-Api-Key`` is set once, on the HTTP client, from
  ``ARCANE_API_KEY``.  No function below the tools takes a header or a
  credential, and when every tool is driven with a marker in each string
  argument, no request carries anything but the configured key: the header
  names are a fixed set and no header value contains a marker.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp.exceptions import ToolError

from arcane_mcp import client, events, listing, previews, resolve, safety, workflows
from arcane_mcp.audit import is_secret_key
from tests.conftest import build_full_server
from tests.test_spec_routes import TOOL_SCHEMAS, _catch_all, dummy_arguments

pytestmark = pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)

SRC = Path(client.__file__).parent

#: Names the audit log's list (:func:`is_secret_key`) does not cover but that would still be a credential argument.
_MORE_CREDENTIAL_NAMES = re.compile(r"(?i)passw|passphrase|pwd|bearer|api_?key|access_?key|login|cert|private|signature|session|otp|pin\b")

REVEAL = "a boolean switch, not a secret: asks for unmasked values and is written to the audit log (secrets_revealed)"
#: ``(tool, parameter)`` -> why a credential-looking parameter exists.  Nothing else may.
ALLOWED: dict[tuple[str, str], str] = {
    ("create_registry", "password"): "the only way to store a registry login in Arcane; write-only: redacted in proposals, "
    "confirmation texts, errors and the audit log, never returned (tests/test_tools/test_registry_safety.py)",
    ("update_registry", "password"): "as create_registry.password; the change is gated because it overwrites the stored login",
    ("confirm_operation", "token"): "the confirmation token this server issued in the proposal (120 s, one use); "
    "identifies a stored operation, is no Arcane credential and is never written to the audit log",
    ("get_operation_status", "token"): "as confirm_operation.token",
    ("trigger_webhook", "token"): "a stub that sends nothing and does not echo the value (Arcane v3 triggers webhooks on a "
    "token-authenticated route this server does not call); Phase 6 removes the stub and this entry with it",
    **{
        (tool_name, "reveal_secrets"): REVEAL
        for tool_name in (
            "inspect_container",
            "inspect_image",
            "get_project",
            "get_project_compose",
            "get_project_file",
            "get_project_runtime",
            "read_volume_file",
        )
    },
}


def looks_like_a_credential(name: str) -> bool:
    return is_secret_key(name) or _MORE_CREDENTIAL_NAMES.search(name) is not None


def test_the_name_check_recognises_credential_parameters() -> None:
    """The guard is only worth something if it knows the names a credential argument would have."""
    for name in ("agent_token", "access_token", "accessToken", "api_key", "apiKey", "password", "registry_password", "secret"):
        assert looks_like_a_credential(name), name
    for name in ("authorization", "auth", "bearer", "credentials", "cookie", "private_key", "aws_secret_access_key", "passphrase"):
        assert looks_like_a_credential(name), name
    for name in ("env_id", "container", "project", "name", "url", "username", "search", "limit", "detail", "tail", "registry_id"):
        assert not looks_like_a_credential(name), name


def test_no_tool_takes_a_credential_except_the_allowed_ones() -> None:
    found = {
        (tool_name, parameter)
        for tool_name, schema in TOOL_SCHEMAS.items()
        for parameter in schema.get("properties", {})
        if looks_like_a_credential(parameter)
    }
    unexpected = sorted(found - set(ALLOWED))
    assert not unexpected, f"credential-looking tool parameters without an entry (and a reason) in ALLOWED: {unexpected}"
    stale = sorted(set(ALLOWED) - found)
    assert not stale, f"ALLOWED names parameters that no longer exist: {stale}"
    assert all(len(reason) > 20 for reason in ALLOWED.values())


def test_agent_token_is_gone_from_every_schema_and_description() -> None:
    for tool_name, schema in TOOL_SCHEMAS.items():
        assert "agent_token" not in schema.get("properties", {}), tool_name
        assert "agent_token" not in str(schema) and "Agent-Token" not in str(schema), tool_name


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["token", "none"])
async def test_both_tool_sets_are_covered(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """``TOOL_SCHEMAS`` is built in token mode; ``none`` mode only removes tools, it adds no parameter."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    for tool in await build_full_server().list_tools():
        assert tool.parameters == TOOL_SCHEMAS[tool.name], tool.name
        for parameter in tool.parameters.get("properties", {}):
            assert not looks_like_a_credential(parameter) or (tool.name, parameter) in ALLOWED


def test_allowed_boolean_switches_are_booleans() -> None:
    for (tool_name, parameter), reason in ALLOWED.items():
        if reason is REVEAL:
            assert TOOL_SCHEMAS[tool_name]["properties"][parameter]["type"] == "boolean"


# ── headers ────────────────────────────────────────────────────────────

REQUEST_FUNCTIONS = [
    client.api_request,
    client.try_api_request,
    listing.fetch_list,
    events.fetch_events,
    previews.scan,
    resolve.resolve_project,
    resolve.lookup_project,
    resolve.resolve_image_id,
    safety.propose_operation,
    safety.execute_operation,
    workflows.run_redeploy_project,
    workflows.run_update_project_images,
]


@pytest.mark.parametrize(
    "function", REQUEST_FUNCTIONS, ids=lambda function: f"{function.__module__.rsplit('.', 1)[-1]}.{function.__name__}"
)
def test_no_request_function_takes_a_header_or_a_credential(function: Any) -> None:
    for name in inspect.signature(function).parameters:
        if (name == "kwargs" and function is client.try_api_request) or name == "extra_keys":
            continue  # forwarded to api_request (checked above); result keys of a list envelope, not credentials
        assert name != "headers" and not looks_like_a_credential(name), name
    assert "agent_token" not in {field for field in getattr(safety.Operation, "__dataclass_fields__", {})}


def test_the_api_key_is_attached_in_one_place() -> None:
    """Statically: one ``headers=`` in the package (the client factory), one mention of each credential variable."""
    header_keywords: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                header_keywords += [f"{path.name}:{node.lineno}" for keyword in node.keywords if keyword.arg == "headers"]
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "headers":
                header_keywords.append(f"{path.name}:{node.lineno} (item)")
    assert len(header_keywords) == 1 and header_keywords[0].startswith("client.py:"), header_keywords

    source = {path.name: path.read_text(encoding="utf-8") for path in SRC.rglob("*.py")}
    assert [name for name, text in source.items() if "X-Api-Key" in text.replace('"X-Api-Key",', "")] == ["client.py"]
    assert [name for name, text in source.items() if 'environ.get("ARCANE_API_KEY")' in text] == ["client.py"]
    assert not [name for name, text in source.items() if "X-Arcane-Agent-Token" in text or "AGENT_TOKEN" in text]


MARKER = "hdr-marker-7f3a"
#: Everything httpx sends on its own plus the one configured credential.
EXPECTED_HEADERS = {"host", "accept", "accept-encoding", "connection", "user-agent", "x-api-key", "content-length", "content-type"}


def _marked_arguments(tool_name: str) -> dict[str, Any]:
    """Dummy arguments in which every free-text string carries the marker (IDs and enums stay as they are)."""
    args = dummy_arguments(tool_name)
    for name, schema in TOOL_SCHEMAS[tool_name].get("properties", {}).items():
        kinds = {schema.get("type"), *(option.get("type") for option in schema.get("anyOf", []))}
        if "string" in kinds and isinstance(args.get(name), str) and "enum" not in schema and name != "compose_content":
            args[name] = f"{args[name]}-{MARKER}" if looks_like_a_credential(name) or name in ("env_id", "username", "url") else args[name]
    if "dry_run" in args:
        args["dry_run"] = False
    return args


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["none", "token"])
async def test_every_request_carries_the_configured_key_and_nothing_from_the_arguments(
    mode: str, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _catch_all(request)

    httpx_mock.add_callback(record, is_reusable=True)
    server = build_full_server()
    driven = 0
    for tool_name in sorted(tool.name for tool in await server.list_tools()):
        if tool_name in ("confirm_operation", "get_operation_status"):
            continue
        try:
            result = await server.call_tool(tool_name, _marked_arguments(tool_name))
        except ToolError:
            continue
        driven += 1
        text = "".join(getattr(block, "text", "") for block in result.content)
        token = re.search(r'"confirmation_token":\s*"([^"]+)"', text)
        if token is not None:
            try:
                await server.call_tool("confirm_operation", {"token": token.group(1)})
            except ToolError:
                pass
    assert driven > 100 and len(seen) > 120
    assert any(MARKER in str(request.url) or MARKER.encode() in request.content for request in seen)  # the markers were really sent
    for request in seen:
        where = f"{request.method} {request.url.path}"
        assert request.headers["x-api-key"] == "test-key-abc123", where
        assert set(request.headers) <= EXPECTED_HEADERS, f"{where}: {sorted(set(request.headers) - EXPECTED_HEADERS)}"
        assert MARKER not in " ".join(request.headers.values()), where
        assert "test-key-abc123" not in str(request.url) and b"test-key-abc123" not in request.content, where
