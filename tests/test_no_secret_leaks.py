"""No secret reaches the model, a proposal or the audit log — checked on every tool.

Two sources of secrets, both planted here with recognisable values:

* **Arcane's answers.**  Every request is answered with a record generated from
  the v3.1.1 response schema (``tests/payloads.py``) in which every
  secret-looking field, every ``env`` list, every label map and every compose /
  ``.env`` / file text carries a planted credential.
* **Tool arguments.**  Every argument whose name looks like a credential
  (``password``, ``agent_token``, ``access_token`` ...) is a planted value, and
  compose content and container env arguments contain one.

Every registered tool is then driven with its default view (``reveal_secrets``
off, ``detail`` off and on) in ``token`` mode (proposal, then
``confirm_operation``) and in ``none`` mode, and three things are searched for
the planted values:

1. the audit log file, raw — nothing planted may ever be in it;
2. every proposal — it is shown to the model and, in ``elicit`` mode, to the user;
3. every result and MCP error text — except the tools in
   :data:`RETURNS_A_CREDENTIAL`, which exist to hand one out.

``reveal_secrets=True`` is the documented way to get the values; it is checked
separately: the values come back, and the disclosure is in the audit log
without them.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from arcane_mcp import audit, safety
from arcane_mcp.audit import is_secret_key
from tests import payloads
from tests.conftest import build_full_server
from tests.spec_utils import load_spec
from tests.test_confirmation import User
from tests.test_spec_routes import TOOL_SCHEMAS, _catch_all, dummy_arguments

#: Planted in Arcane's answers.
FIELD_SECRET = "s3cr3t-from-a-field-91f2"
ENV_SECRET = "s3cr3t-from-an-env-var-7c4e"
LABEL_SECRET = "s3cr3t-from-a-label-55d0"
FILE_SECRET = "s3cr3t-from-a-file-a8b3"
URL_SECRET = "s3cr3t-from-a-url-03ce"
#: Planted in tool arguments.
ARGUMENT_SECRET = "s3cr3t-from-an-argument-e61a"
COMPOSE_SECRET = "s3cr3t-from-compose-content-2f9d"
ANSWER_SECRETS = (FIELD_SECRET, ENV_SECRET, LABEL_SECRET, FILE_SECRET, URL_SECRET)
ALL_SECRETS = (*ANSWER_SECRETS, ARGUMENT_SECRET, COMPOSE_SECRET)

FILE_TEXT = f"services:\n  app:\n    image: nginx\n    environment:\n      - DB_PASSWORD={FILE_SECRET}\n      API_TOKEN: {FILE_SECRET}\n"
COMPOSE_ARGUMENT = f"services:\n  app:\n    image: nginx\n    environment:\n      - DB_PASSWORD={COMPOSE_SECRET}\n"
ENV_KEYS = {"env", "Env"}
LABEL_MAPS = {"labels", "Labels"}

#: Fields whose name looks secret but that identify an account; the registry tools return them on purpose.
IDENTIFIERS = {"awsAccessKeyId"}
#: Tools whose result legitimately carries a credential, with the reason.
RETURNS_A_CREDENTIAL = {
    "create_webhook": "Arcane returns a new webhook's token exactly once; the tool passes it on and says so",
}
TOKEN_TOOLS = {"confirm_operation", "get_operation_status"}
#: Arguments that are credentials although their name does not say so.
CREDENTIAL_ARGUMENTS = {"password", "agent_token", "access_token", "api_key", "token"}

pytestmark = [
    pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True),
]


def plant(value: Any, key: str | None = None) -> Any:
    """A copy of a generated answer with a credential in every place one can sit."""
    if isinstance(value, dict):
        out = {name: plant(child, name) for name, child in value.items()}
        if key in LABEL_MAPS:
            out["backup.restic.password"] = LABEL_SECRET
        return out
    if isinstance(value, list):
        if key in ENV_KEYS:
            return ["TZ=UTC", f"API_TOKEN={ENV_SECRET}", f"DATABASE_URL=postgres://app:{URL_SECRET}@db/app"]
        return [plant(child, key) for child in value]
    if isinstance(value, str):
        if key in audit.TEXT_KEYS:
            return FILE_TEXT
        if is_secret_key(key) and key not in IDENTIFIERS:
            return FIELD_SECRET
    return value


@cache
def _answer(method: str, template: str, is_list: bool) -> bytes | None:
    spec = load_spec()
    if is_list:
        return json.dumps(plant(payloads.records(spec, method, template, 2))).encode()
    answer = payloads.object_answer(spec, method, template)
    return None if answer is None else json.dumps(plant(answer)).encode()


def poisoned_arcane(request: httpx.Request) -> httpx.Response:
    """Answer every request the spec knows with a record full of planted credentials."""
    spec = load_spec()
    method, path = request.method, request.url.path
    if method == "GET" and path.endswith("/projects") and "name" in request.url.params:
        return _catch_all(request)  # resolve_project's lookup: one match, so project tools go on
    match = spec.match(method, path)
    if match is None:
        return _catch_all(request)
    is_list = method == "GET" and payloads.is_list_endpoint(spec, method, path)
    content = _answer(method, match.template, is_list)
    if content is None:
        return _catch_all(request)
    if is_list:
        return payloads.list_answer(json.loads(content), request)
    return httpx.Response(200, content=content, headers={"content-type": "application/json"})


def arguments(tool_name: str, *, detail: bool) -> dict[str, Any]:
    """Dummy arguments with a planted credential wherever a tool takes one; nothing is revealed, nothing is a dry run."""
    properties = TOOL_SCHEMAS[tool_name].get("properties", {})
    args = dummy_arguments(tool_name)
    for name, schema in properties.items():
        kinds = {schema.get("type"), *(option.get("type") for option in schema.get("anyOf", []))}
        if "string" in kinds and (name in CREDENTIAL_ARGUMENTS or is_secret_key(name)):
            args[name] = ARGUMENT_SECRET
        elif name == "compose_content":
            args[name] = COMPOSE_ARGUMENT
        elif name in ("env", "labels") and "string" in kinds:
            args[name] = f"API_TOKEN={ARGUMENT_SECRET}"
    for name, value in {"reveal_secrets": False, "dry_run": False, "detail": detail}.items():
        if name in properties:
            args[name] = value
    return args


async def text_of(server: FastMCP, tool_name: str, args: dict[str, Any]) -> str:
    """What the client receives for one call: the result text, or the MCP error text."""
    try:
        result = await server.call_tool(tool_name, args)
    except ToolError as exc:
        return str(exc)
    return "".join(getattr(block, "text", "") for block in result.content)


def audit_text(tmp_path: Path) -> str:
    return "".join(path.read_text() for path in sorted(tmp_path.glob("audit.log*")))


def found(text: str, secrets: tuple[str, ...] = ALL_SECRETS) -> list[str]:
    return [secret for secret in secrets if secret in text]


def test_the_planted_answers_really_carry_the_secrets() -> None:
    """The guard is only worth something if the tools are handed secrets: check the fixtures, not the tools."""
    container = json.loads(_answer("GET", "/agents/{id}/containers/{containerId}", False) or b"{}")
    assert found(json.dumps(container), ANSWER_SECRETS) == [ENV_SECRET, LABEL_SECRET, URL_SECRET]
    project = json.loads(_answer("GET", "/agents/{id}/projects/{projectId}", False) or b"{}")
    assert FILE_SECRET in json.dumps(project)
    registries = json.loads(_answer("GET", "/registries", True) or b"[]")
    assert FIELD_SECRET in json.dumps(registries)


#: Every tool with its default view, and the tools that have a ``detail`` switch once more with full records.
CASES = [
    pytest.param(name, detail, id=f"{name}-detail" if detail else name)
    for name in sorted(TOOL_SCHEMAS)
    for detail in ((False, True) if "detail" in TOOL_SCHEMAS[name].get("properties", {}) else (False,))
]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["token", "none"])
@pytest.mark.parametrize(("tool_name", "detail"), CASES)
async def test_no_tool_leaks_a_secret(
    tool_name: str, detail: bool, mode: str, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if mode == "none" and tool_name in TOKEN_TOOLS:
        pytest.skip("the token tools do not exist in none mode")
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    httpx_mock.add_callback(poisoned_arcane, is_reusable=True)
    server = build_full_server()

    first = await text_of(server, tool_name, arguments(tool_name, detail=detail))
    texts = [first]
    proposal = None
    if mode == "token" and '"confirmation_token"' in first:
        proposal = json.loads(first)
        texts.append(await text_of(server, "confirm_operation", {"token": proposal["confirmation_token"]}))

    assert found(audit_text(tmp_path)) == [], f"{tool_name}: the audit log holds a planted secret"
    if proposal is not None:
        assert found(first) == [], f"{tool_name}: the proposal holds a planted secret"
    # A credential passed as an argument never comes back, from any tool.
    assert found("".join(texts), (ARGUMENT_SECRET, COMPOSE_SECRET)) == [], f"{tool_name} echoes a credential argument"
    if tool_name not in RETURNS_A_CREDENTIAL:
        assert found("".join(texts)) == [], f"{tool_name} hands a planted secret to the model"


def test_the_exceptions_are_real_tools() -> None:
    assert set(RETURNS_A_CREDENTIAL) <= set(TOOL_SCHEMAS)


REVEALING = sorted(name for name, schema in TOOL_SCHEMAS.items() if "reveal_secrets" in schema.get("properties", {}))


def test_every_tool_that_can_reveal_is_a_read() -> None:
    assert len(REVEALING) >= 7
    assert all(safety.TOOLS[name].cls is safety.ToolClass.READ for name in REVEALING)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", REVEALING)
async def test_reveal_secrets_returns_the_values_and_is_audited_without_them(
    tool_name: str, httpx_mock: Any, tmp_path: Path, mcp: FastMCP
) -> None:
    httpx_mock.add_callback(poisoned_arcane, is_reusable=True)
    args = {**arguments(tool_name, detail=False), "reveal_secrets": True}

    text = await text_of(mcp, tool_name, args)

    assert found(text, ANSWER_SECRETS), f"{tool_name}(reveal_secrets=True) returned no secret: is the fixture right?"
    assert json.loads(text)["classification"] == "credential_sensitive"
    (entry,) = [json.loads(line) for line in audit_text(tmp_path).splitlines()]
    assert entry["event"] == "secrets_revealed" and entry["action"] == tool_name
    assert found(json.dumps(entry)) == []


@pytest.mark.asyncio
async def test_the_elicitation_text_holds_no_secret(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """What the user is asked is built from the same proposal; check it where most text goes into it (a compose update)."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    httpx_mock.add_callback(poisoned_arcane, is_reusable=True)
    user = User("decline")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        for tool_name in ("update_project", "deploy_project", "delete_registry", "redeploy_container", "create_environment"):
            if safety.TOOLS[tool_name].gated:
                await session.call_tool(tool_name, arguments(tool_name, detail=False), raise_on_error=False)
    assert len(user.messages) >= 4
    assert found("\n".join(user.messages)) == []
