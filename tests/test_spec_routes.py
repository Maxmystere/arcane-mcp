"""Route guard: every request a tool sends must exist in the Arcane v3.1.1 spec.

How it works
------------
Every tool module under ``arcane_mcp.tools`` is registered on a fresh FastMCP
server.  Each registered tool is then *really called* with dummy arguments
derived from its own input schema while ``pytest-httpx`` answers every request
with a catch-all response.  The outgoing requests are captured and compared to
``docs/arcane-openapi-v3.1.1.json`` (see :mod:`tests.spec_utils`):

* ``METHOD /path`` must match a spec path template segment-wise, and every
  ``{param}`` segment must carry a value the test supplied (so a hard-coded
  sub-route such as ``/containers/abc/start`` or ``/volumes/browse`` cannot
  hide behind a ``{param}`` wildcard);
* every query parameter must be declared for that operation, and respect its
  ``enum`` when the spec gives one;
* the top-level fields of a JSON (or multipart) body must be writable
  properties of the operation's request schema with the right JSON type, and
  the schema's required writable fields must be present.  Arcane's schemas are
  ``additionalProperties: false``: Huma answers 422 to an unknown field
  (``body-extra``) and silently ignores a ``readOnly`` one (``body-readonly``).

Tools that only hand back a ``confirmation_token`` are followed through
``confirm_operation`` so the route they *would* call is checked too.

Because arguments come from the input schema, the guard keeps working when
tool signatures change.  Three small tables below are the only per-tool
knowledge, and all three are strict (a stale entry fails the suite):

* :data:`ARG_OVERRIDES` — arguments whose dummy value must be specific;
* :data:`NO_REQUEST_TOOLS` — tools that legitimately send no request;
* :data:`KNOWN_DRIFT` — requests that are known *not* to match the spec.
  Every entry is a bug to fix; remove the entry in the same change.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP

from tests.conftest import build_full_server, call_tool_any, parse_multipart
from tests.spec_utils import ArcaneSpec, load_spec

# ── per-tool knowledge (keep small; all three tables are strict) ───────

#: Dummy values that cannot be derived from the schema alone.
ARG_OVERRIDES: dict[str, dict[str, Any]] = {
    # `project` is sent as the compose label filter, so it cannot be combined with `label`.
    "list_containers": {"label": None},
    # `since` must parse as a timestamp and only works with the newest-first order.
    "list_events": {"since": "2026-01-01T00:00:00Z", "sort": "timestamp", "order": "desc"},
    "get_environment_events": {"since": "2026-01-01T00:00:00Z", "sort": "timestamp", "order": "desc"},
    # Environment variables are NAME=value entries; anything else is refused before the request.
    "create_container": {"env": ["DUMMY_ENV=dummy-env"]},
    # The compose file is parsed before anything is proposed: it must be a compose file.
    "deploy_project": {"compose_content": "services:\n  app:\n    image: dummy-image\n"},
    "update_project": {"compose_content": "services:\n  app:\n    image: dummy-image\n"},
}

#: Tools that send no HTTP request at all, with the reason.
NO_REQUEST_TOOLS: dict[str, str] = {
    # Local safety/audit helpers — no Arcane call by design.
    "confirm_operation": "executes a stored operation; with an unknown token it sends nothing",
    "get_operation_status": "reads the in-memory token store",
    "read_audit_log": "reads the local audit log file",
}

#: Tools that read a file download on purpose, and how they keep it out of memory and out of the result.
FILE_DOWNLOADS: dict[str, str] = {
    "get_container_logs": "streamed through client.api_download into logs.LineTail, which keeps the last lines only",
}

#: Tools 1.x registered although they could only answer "not supported" (review finding 13).  Each took
#: schema space in every request and invited a call that could not work; README lists the capabilities instead.
#: The last three did send a request, one that could only fail: ``upload_image`` posted no body where
#: ``uploadId`` is required, and the two downloads read a whole archive into memory and then parsed it as JSON.
REMOVED_STUBS = (
    "exec_in_container",
    "get_container_stats",
    "trigger_webhook",
    "create_volume_directory",
    "upload_to_volume",
    "delete_volume_file",
    "upload_image",
    "get_image_export",
    "download_volume_backup",
)

#: ``{tool: {problem code: why it is drift}}`` — requests that do not match the
#: v3.1.1 spec today.  Problem codes are produced by :func:`check_request`.
KNOWN_DRIFT: dict[str, dict[str, str]] = {
    "search_images": {
        "query:query": "GET /agents/{id}/images/search reads 'term' (handler answers 400 'term is required' without it)",
    },
    "build_image": {
        "body-extra:tag": "BuildRequest has 'tags' (array), not 'tag'",
        "body-missing:contextDir": "BuildRequest requires 'contextDir'",
    },
    "tag_image": {
        "body-extra:repo": "ImageTagRequest field is 'repository'",
        "body-missing:repository": "ImageTagRequest requires 'repository'",
    },
    "pull_image": {
        "body-extra:repository": "ImagePullOptions field is 'imageName' (+ optional 'tag')",
        "body-missing:imageName": "ImagePullOptions requires 'imageName'",
    },
    "create_network": {
        "body-extra:driver": "Network create body is {name, options:{driver, ...}}; 'driver' is not a top-level field",
    },
}


# ── server + dummy arguments ───────────────────────────────────────────


def _tool_schemas() -> dict[str, dict[str, Any]]:
    """``{tool name: JSON input schema}`` for every registered tool."""

    async def collect() -> dict[str, dict[str, Any]]:
        return {tool.name: dict(tool.parameters) for tool in await build_full_server().list_tools()}

    return asyncio.run(collect())


TOOL_SCHEMAS = _tool_schemas()


def dummy_value(name: str, schema: dict[str, Any]) -> Any:
    """A schema-valid dummy value for parameter *name*.

    Strings become ``dummy-<name>`` so a value can be traced back to the
    parameter it came from when it shows up in a URL.
    """
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    for key in ("anyOf", "oneOf"):
        if key in schema:
            options = [s for s in schema[key] if s.get("type") != "null"]
            return dummy_value(name, options[0]) if options else None
    kind = schema.get("type")
    if kind == "boolean":
        # dry_run=True never reaches the API; everything else is switched on
        # so optional query flags show up in the captured request.
        return name != "dry_run"
    if kind == "integer":
        return 7
    if kind == "number":
        return 7.5
    if kind == "array":
        return [dummy_value(name, schema.get("items") or {"type": "string"})]
    if kind == "object":
        return {"dummy-key": "dummy-value"}
    return f"dummy-{name}"


def dummy_arguments(tool_name: str) -> dict[str, Any]:
    """Dummy arguments for *every* declared parameter of a tool."""
    properties: dict[str, dict[str, Any]] = TOOL_SCHEMAS[tool_name].get("properties", {})
    args = {name: dummy_value(name, schema) for name, schema in properties.items()}
    args.update(ARG_OVERRIDES.get(tool_name, {}))
    return args


def _flatten(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set().union(*(_flatten(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_flatten(v) for v in value)) if value else set()
    return {str(value)}


# ── request checks ─────────────────────────────────────────────────────


def _body_properties(schema: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
    """``(writable, read-only, required writable)`` property names of a body schema.

    Huma keeps ``readOnly`` next to a ``$ref``, so the flag is read before
    dereferencing.  Arcane uses one type per resource for reads and writes:
    read-only fields are accepted in a request but ignored, and are never
    required of the client.
    """
    properties: dict[str, dict[str, Any]] = schema.get("properties", {})
    read_only = {name for name, prop in properties.items() if prop.get("readOnly")}
    writable = set(properties) - read_only
    required = {name for name in schema.get("required", []) if name in writable}
    return writable, read_only, required


def _json_type_ok(spec: ArcaneSpec, value: Any, prop: dict[str, Any]) -> bool:
    """Shallow JSON-type check of one top-level body value against its schema."""
    declared = spec.resolve_ref(prop).get("type")
    if declared is None or value is None:
        return True
    allowed = set(declared) if isinstance(declared, list) else {declared}
    if isinstance(value, bool):
        actual = {"boolean"}
    elif isinstance(value, int):
        actual = {"integer", "number"}
    elif isinstance(value, float):
        actual = {"number"}
    elif isinstance(value, str):
        actual = {"string"}
    elif isinstance(value, list):
        actual = {"array"}
    else:
        actual = {"object"}
    return bool(actual & allowed)


def check_request(spec: ArcaneSpec, request: httpx.Request, supplied: set[str]) -> list[str]:
    """Return problem codes for one outgoing request (empty list = matches the spec)."""
    method, path = request.method, request.url.path
    match = spec.match(method, path)
    if match is None:
        return [f"route:{method} {path}"]

    problems: list[str] = []
    for param, value in match.path_params.items():
        if value not in supplied:
            problems.append(f"path-literal:{param}={value}")

    declared = spec.parameters(method, match.template, "query")
    sent = request.url.params
    for name in sent:
        if name not in declared:
            problems.append(f"query:{name}")
            continue
        enum = spec.query_param_enum(method, match.template, name)
        if enum is not None and sent[name] not in [str(e) for e in enum]:
            problems.append(f"query-enum:{name}={sent[name]}")
    for query_name, query_param in declared.items():
        if query_param.get("required") and query_name not in sent:
            problems.append(f"query-missing:{query_name}")

    # Huma declares no content for a streamed answer.  On a GET that is a file download (an image
    # archive, a backup, a log) or an event stream: nothing ``api_request`` can parse as JSON.
    if method == "GET" and not any("json" in kind for kind in spec.response_content_types(method, match.template)):
        problems.append("response-not-json")

    content_type = request.headers.get("content-type", "").split(";")[0].strip()
    body_spec = spec.resolve_ref(match.operation.get("requestBody") or {})
    if not request.content:
        if body_spec.get("required"):
            problems.append("body-required")
        return problems
    if not body_spec:
        problems.append("body-unexpected")
        return problems
    schema = spec.request_body_schema(method, match.template, content_type)
    if schema is None:
        problems.append(f"body-content-type:{content_type}")
        return problems

    fields: set[str]
    payload: dict[str, Any] = {}
    if content_type == "application/json":
        payload = json.loads(request.content)
        if not isinstance(payload, dict):
            return problems
        fields = set(payload)
    elif content_type == "multipart/form-data":
        fields = set(parse_multipart(request))
    else:
        return problems
    if "properties" not in schema:
        return problems
    writable, read_only, required = _body_properties(schema)
    problems.extend(f"body-readonly:{name}" for name in sorted(fields & read_only))
    problems.extend(f"body-extra:{name}" for name in sorted(fields - writable - read_only))
    problems.extend(f"body-missing:{name}" for name in sorted(required - fields))
    problems.extend(
        f"body-type:{name}"
        for name in sorted(fields & writable)
        if name in payload and not _json_type_ok(spec, payload[name], schema["properties"][name])
    )
    return problems


# ── fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
def spec() -> ArcaneSpec:
    return load_spec()


#: The ID the catch-all gives to any project looked up by name.
RESOLVED_PROJECT_ID = "0b8f4c1e-7a3d-4c55-9e0f-2a6f3b1c9d10"


def _catch_all(request: httpx.Request) -> httpx.Response:
    """Answer anything: an empty, last-page list envelope that is also a valid one-line stream.

    One exception: ``GET .../projects?name=<ref>`` — the lookup
    ``resolve_project`` sends for a project name — finds exactly one project,
    so tools that take ``project`` go on to the route they are really about
    (with :data:`RESOLVED_PROJECT_ID` in the path) instead of stopping at
    "no project matches".
    """
    if request.method == "GET" and request.url.path.endswith("/projects") and "name" in request.url.params:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": [{"id": RESOLVED_PROJECT_ID, "name": request.url.params["name"], "status": "running"}],
                "pagination": {"hasNextPage": False, "totalItems": 1},
            },
        )
    return httpx.Response(
        200,
        json={"success": True, "data": [], "pagination": {"hasNextPage": False, "totalItems": 0}},
    )


# ── the guard ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("tool_name", sorted(TOOL_SCHEMAS))
async def test_tool_routes_exist_in_spec(tool_name: str, full_mcp: FastMCP, httpx_mock: Any, spec: ArcaneSpec) -> None:
    """Drive one tool for real and compare every request it sends to the spec."""
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    args = dummy_arguments(tool_name)

    result, error = await call_tool_any(full_mcp, tool_name, **args)
    if isinstance(result, dict) and result.get("confirmation_token"):
        # Gated tool: the real request is only sent on confirmation.
        result, error = await call_tool_any(full_mcp, "confirm_operation", token=result["confirmation_token"])

    requests = httpx_mock.get_requests()
    if tool_name in NO_REQUEST_TOOLS:
        assert not requests, (
            f"{tool_name} is listed in NO_REQUEST_TOOLS but sent {[(r.method, r.url.path) for r in requests]}; remove the stale entry"
        )
        assert tool_name not in KNOWN_DRIFT
        return
    assert requests, f"{tool_name} sent no HTTP request ({error or result!r}); fix its dummy args or list it in NO_REQUEST_TOOLS"

    # The resolved project ID is a legitimate path value although no argument carries it.
    supplied = _flatten(args) | {RESOLVED_PROJECT_ID}
    problems: dict[str, str] = {}
    for request in requests:
        for code in check_request(spec, request, supplied):
            problems[code] = f"{request.method} {request.url.path}"

    if tool_name in FILE_DOWNLOADS:
        assert problems.pop("response-not-json", None), f"{tool_name} reads no file download; remove it from FILE_DOWNLOADS"
    expected = KNOWN_DRIFT.get(tool_name, {})
    unexpected = {code: where for code, where in problems.items() if code not in expected}
    fixed = sorted(set(expected) - set(problems))
    assert not unexpected, f"{tool_name} sends requests that do not match the Arcane v3.1.1 spec: {unexpected}"
    assert not fixed, f"{tool_name} no longer has drift {fixed}; remove the entries from KNOWN_DRIFT"


def test_tables_only_name_registered_tools() -> None:
    """A renamed/removed tool must not leave a dead entry behind."""
    for table_name, table in (
        ("ARG_OVERRIDES", ARG_OVERRIDES),
        ("NO_REQUEST_TOOLS", NO_REQUEST_TOOLS),
        ("FILE_DOWNLOADS", FILE_DOWNLOADS),
        ("KNOWN_DRIFT", KNOWN_DRIFT),
    ):
        stale = sorted(set(table) - set(TOOL_SCHEMAS))
        assert not stale, f"{table_name} names tools that are not registered: {stale}"


def test_every_tool_module_is_registered_by_the_server() -> None:
    """The guard's server and the real server expose the same tools."""
    from arcane_mcp.server import mcp as real_server

    real = {tool.name for tool in asyncio.run(real_server.list_tools())}
    assert real == set(TOOL_SCHEMAS)


# ── spec helper self-tests ─────────────────────────────────────────────


def test_spec_loads_v3_paths(spec: ArcaneSpec) -> None:
    assert len(spec.paths) > 300
    assert spec.has_route("GET", "/agents/{id}/projects")
    assert spec.has_route("GET", "/api/agents/0/projects")
    # v2 routes are gone in v3.
    assert not spec.has_route("GET", "/api/environments/0/projects")
    assert not spec.has_route("POST", "/api/agents/0/containers/abc/start")


def test_spec_match_is_method_aware(spec: ArcaneSpec) -> None:
    assert spec.has_route("DELETE", "/api/agents/0/volumes/data")
    assert not spec.has_route("PUT", "/api/agents/0/volumes/data")
    assert spec.methods("/agents/{id}/containers/{containerId}") == {"GET", "POST", "DELETE"}


def test_spec_match_prefers_literal_segments(spec: ArcaneSpec) -> None:
    counts = spec.match("GET", "/api/agents/0/volumes/counts")
    assert counts is not None
    assert counts.template == "/agents/{id}/volumes/counts"
    assert counts.path_params == {"id": "0"}

    volume = spec.match("GET", "/api/agents/0/volumes/my%20data")
    assert volume is not None
    assert volume.template == "/agents/{id}/volumes/{volumeName}"
    assert volume.path_params == {"id": "0", "volumeName": "my data"}


def test_spec_match_accepts_templates_with_other_param_names(spec: ArcaneSpec) -> None:
    found = spec.match("GET", "/agents/{env_id}/projects/{project_id}")
    assert found is not None
    assert found.template == "/agents/{id}/projects/{projectId}"


def test_spec_query_params(spec: ArcaneSpec) -> None:
    assert spec.accepts_query_param("GET", "/agents/{id}/projects", "search")
    assert spec.accepts_query_param("GET", "/api/agents/0/projects", "updates")
    assert not spec.accepts_query_param("GET", "/agents/{id}/containers", "all")
    assert spec.query_param_enum("POST", "/agents/{id}/containers/{containerId}", "action") == [
        "start",
        "stop",
        "restart",
        "kill",
        "pause",
        "unpause",
    ]
    with pytest.raises(KeyError):
        spec.query_params("GET", "/agents/{id}/nope")


def test_check_request_flags_drift(spec: ArcaneSpec) -> None:
    """The checker itself: unknown route, hidden literal, bad query, bad body."""
    base = "http://localhost:3552/api/agents/0"

    def codes(method: str, url: str, **kwargs: Any) -> list[str]:
        return check_request(spec, httpx.Request(method, url, **kwargs), {"0", "abc"})

    assert codes("GET", f"{base}/projects", params={"search": "x", "limit": 5}) == []
    assert codes("POST", f"{base}/containers/abc/start") == ["route:POST /api/agents/0/containers/abc/start"]
    assert codes("GET", f"{base}/volumes/browse") == ["path-literal:volumeName=browse"]
    assert codes("POST", f"{base}/containers/abc", params={"action": "explode"}) == ["query-enum:action=explode"]
    assert codes("POST", f"{base}/containers/abc") == ["query-missing:action"]
    assert codes("GET", f"{base}/containers", params={"all": "true"}) == ["query:all"]
    assert codes("POST", f"{base}/images/pull", json={"repository": "nginx"}) == [
        "body-extra:repository",
        "body-missing:imageName",
    ]
    assert codes("DELETE", f"{base}/images/abc", json={"force": True}) == ["body-unexpected"]
    # A body the operation requires, and an answer that is a file rather than JSON.
    assert codes("POST", f"{base}/images/upload") == ["body-required"]
    assert codes("GET", f"{base}/images/abc/export") == ["response-not-json"]
    assert codes("GET", f"{base}/volumes/backups/abc/download") == ["response-not-json"]
    assert codes("POST", f"{base}/projects/abc/deploy", params={"action": "pull"}) == []  # an action stream, read as NDJSON


def test_the_stub_tools_are_gone() -> None:
    """Review finding 13: a tool that can only fail is not registered and has no row in the classification table."""
    from arcane_mcp import safety

    for name in REMOVED_STUBS:
        assert name not in TOOL_SCHEMAS, f"{name} is registered again"
        assert name not in safety.TOOLS, f"{name} has a classification row but no tool"
        assert name not in NO_REQUEST_TOOLS
    # What is left without a request are the three local helpers: every other tool talks to Arcane.
    assert set(NO_REQUEST_TOOLS) == {"confirm_operation", "get_operation_status", "read_audit_log"}
