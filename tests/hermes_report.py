"""Measured result sizes of the 30 tools one deployment (Hermes Agent, small local model) registers.

That client replaces any tool result over 50,000 characters by a 1,500-character
preview and sends every enabled tool's schema with every request.  This module
drives each of the 30 tools with its *default* arguments against a mocked
Arcane that holds a realistic amount of full-size records (300 containers, 500
images, 2,000 vulnerabilities, about 700 KB of activities, an activity with
500 long log messages, a 300-line deploy stream, ...) and reports

* ``before`` — the characters the 1.0 tool handed to the client for the same
  data (every page merged, full records / the raw answer);
* ``after`` — the characters of today's default result.

``tests/test_hermes_tools.py`` asserts on these numbers; the table in
``NOTES.md`` ("Phase 3 — measured result sizes") is this module's output::

    uv run python -m tests.hermes_report

Records are generated from the v3.1.1 response schemas (:mod:`tests.payloads`):
every optional field is present and free-text fields are 400 characters long,
so messages are always clipped to their maximum — this is close to the worst
case for a default call, not a typical one.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from dataclasses import dataclass, replace
from typing import Any

import httpx
from fastmcp import FastMCP

from tests import payloads
from tests.spec_utils import ArcaneSpec, load_spec

#: The 26 read tools registered with ``trust: full``.
READ_TOOLS = (
    "list_containers",
    "get_container_counts",
    "list_images",
    "get_image_counts",
    "list_networks",
    "get_network_counts",
    "list_ports",
    "list_volumes",
    "get_volume_counts",
    "get_volume_sizes",
    "list_projects",
    "get_project_counts",
    "get_docker_info",
    "check_image_update",
    "get_image_update_summary",
    "get_updater_status",
    "get_updater_history",
    "get_image_vulnerabilities",
    "get_vulnerability_summary",
    "get_vulnerability_summary_all",
    "list_all_vulnerabilities",
    "list_ignored_vulnerabilities",
    "get_scanner_status",
    "list_activities",
    "get_activity",
    "list_events",
)
#: The 4 action tools registered with ``trust: untrusted`` (human approval per call).
ACTION_TOOLS = ("restart_container", "start_container", "pull_project_images", "redeploy_project")
HERMES_TOOLS = (*READ_TOOLS, *ACTION_TOOLS)

#: The client's hard limit: a larger result becomes a 1,500-character preview.
CLIENT_SPILL_LIMIT = 50_000

FULL_IMAGE_ID = "sha256:" + "4f9a" * 16
PROJECT_ID = "0b8f4c1e-7a3d-4c55-9e0f-2a6f3b1c9d10"
ACTIVITY_ID = "0000002a-7a3d-4c55-9e0f-2a6f3b1c9d10"

#: Arguments a tool cannot be called without.
ARGUMENTS: dict[str, dict[str, Any]] = {
    "check_image_update": {"reference": "ghcr.io/example-org/media-stack/radarr:latest"},
    "get_image_vulnerabilities": {"image_id": FULL_IMAGE_ID},
    "get_vulnerability_summary": {"image_id": FULL_IMAGE_ID},
    "get_activity": {"activity_id": ACTIVITY_ID},
    "restart_container": {"container": "radarr"},
    "start_container": {"container": "radarr"},
    "pull_project_images": {"project": "radarr"},
    "redeploy_project": {"project": "radarr"},
}

#: How many records the mocked Arcane holds per list route.
RECORDS: dict[str, int] = {
    "/agents/{id}/containers": 300,
    "/agents/{id}/images": 500,
    "/agents/{id}/networks": 120,
    "/agents/{id}/ports": 600,
    "/agents/{id}/volumes": 300,
    "/agents/{id}/volumes/sizes": 300,
    "/agents/{id}/projects": 40,
    "/agents/{id}/updater/history": 200,
    "/agents/{id}/images/{imageId}/vulnerabilities/list": 2000,
    "/agents/{id}/vulnerabilities/all": 2000,
    "/agents/{id}/vulnerabilities/ignored": 200,
    "/agents/{id}/activities": 300,  # about 700 KB of full records
    "/events": 300,
}
#: An activity with the 500 messages Arcane returns at most, each a long log line.
ACTIVITY_MESSAGES = 500
ACTIVITY_SCALE = replace(payloads.REALISTIC, top_arrays=ACTIVITY_MESSAGES, text=1400, leaves=10_000)
STREAM_LINES = 300
STREAM_LINE_LENGTH = 400


@dataclass(frozen=True)
class Measurement:
    tool: str
    kind: str  # "list" | "object" | "stream"
    before: int
    after: int
    note: str


class MockArcane:
    """Answers every request of the 30 tools from generated data and remembers what it served."""

    def __init__(self, spec: ArcaneSpec | None = None) -> None:
        self.spec = spec or load_spec()
        self._rows: dict[str, list[Any]] = {}
        #: Characters of the complete answer behind each request: all rows of a
        #: list, the whole object, every line of a stream.
        self.served: list[tuple[str, int]] = []

    def rows(self, template: str) -> list[Any]:
        if template not in self._rows:
            self._rows[template] = payloads.records(self.spec, "GET", template, RECORDS.get(template, 100))
        return self._rows[template]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if method == "GET" and path.endswith("/projects") and "name" in request.url.params:
            # resolve_project's lookup: the project exists under the name asked for.
            row = {"id": PROJECT_ID, "name": request.url.params["name"], "status": "running"}
            return httpx.Response(200, json={"success": True, "data": [row], "pagination": {"totalItems": 1, "hasNextPage": False}})
        match = self.spec.match(method, path)
        assert match is not None, f"{method} {path} is not in the spec"
        if method == "POST" and match.template.endswith("/deploy"):
            body = payloads.stream_body(STREAM_LINES, STREAM_LINE_LENGTH)
            self.served.append(("stream", len(body)))
            return httpx.Response(200, content=body)
        if method == "GET" and payloads.is_list_endpoint(self.spec, method, path):
            rows = self.rows(match.template)
            self.served.append(("list", payloads.size({"success": True, "data": rows, "pagination": {}})))
            return payloads.list_answer(rows, request)
        if match.template.endswith("/activities/{activityId}"):
            answer = payloads.object_answer(self.spec, method, path, ACTIVITY_SCALE)
            self.served.append(("object", payloads.size(answer)))  # 1.0 sent no limit: Arcane's default is all 500
            # Arcane returns the newest `limit` messages, oldest first (ActivityService.GetActivityDetail).
            messages = answer["data"]["messages"]
            answer["data"]["messages"] = messages[-int(request.url.params.get("limit", len(messages))) :]
            return httpx.Response(200, json=answer)
        answer = payloads.object_answer(self.spec, method, path)
        if answer is None:
            answer = {"success": True}
        self.served.append(("object", payloads.size(answer)))
        return httpx.Response(200, json=answer)


async def result_text(server: FastMCP, tool_name: str, arguments: dict[str, Any]) -> str:
    """The text block an MCP client receives for one call."""
    result = await server.call_tool(tool_name, arguments)
    assert result.content and hasattr(result.content[0], "text"), f"{tool_name} returned no text content"
    return str(result.content[0].text)


async def measure_tool(server: FastMCP, arcane: MockArcane, tool_name: str) -> tuple[Measurement, Any]:
    """Call one tool with its default arguments; ``(measurement, parsed result)``."""
    arcane.served.clear()
    text = await result_text(server, tool_name, ARGUMENTS.get(tool_name, {}))
    result = json.loads(text)
    kinds = [kind for kind, _ in arcane.served]
    kind = "stream" if "stream" in kinds else ("list" if "list" in kinds else "object")
    # What 1.0 returned: the complete answer of the tool's main request (its first of that kind).
    before = next((size for served_kind, size in arcane.served if served_kind == kind), 0)
    note = ""
    if isinstance(result, dict):
        if isinstance(result.get("items"), list):
            total = result.get("total")
            note = f"{result['returned']} of {total if total is not None else 'unknown total'} items"
            if result.get("truncated"):
                note += ", cut by the budget (has_more, next_start)"
        elif "log_tail" in result:
            note = f"summary: the last {len(result['log_tail'])} of {result['log_lines']} log lines, each clipped"
        elif "messages_returned" in result:
            note = f"latest {result['messages_returned']} of {ACTIVITY_MESSAGES} log messages"
        elif result.get("truncated"):
            note = "largest fields shortened"
    return Measurement(tool_name, kind, before, len(text), note), result


async def measure(server: FastMCP, arcane: MockArcane) -> list[Measurement]:
    return [(await measure_tool(server, arcane, tool_name))[0] for tool_name in HERMES_TOOLS]


def schema_sizes(server: FastMCP) -> dict[str, int]:
    """Characters of each tool's definition (name, description, input schema) as compact JSON."""

    async def collect() -> dict[str, int]:
        sizes: dict[str, int] = {}
        for tool in await server.list_tools():
            definition = {"name": tool.name, "description": tool.description, "inputSchema": tool.parameters}
            sizes[tool.name] = len(json.dumps(definition, separators=(",", ":"), ensure_ascii=False))
        return sizes

    return asyncio.run(collect())


def annotation_values(server: FastMCP) -> dict[str, tuple[str, bool, bool, bool, bool]]:
    """``{tool: (class, readOnlyHint, destructiveHint, idempotentHint, openWorldHint)}`` as a client is told."""
    from arcane_mcp.safety import TOOLS

    async def collect() -> dict[str, tuple[str, bool, bool, bool, bool]]:
        values: dict[str, tuple[str, bool, bool, bool, bool]] = {}
        for tool in await server.list_tools():
            hints = tool.annotations
            assert hints is not None, f"{tool.name} has no annotations"
            values[tool.name] = (
                TOOLS[tool.name].cls.value,
                bool(hints.readOnlyHint),
                bool(hints.destructiveHint),
                bool(hints.idempotentHint),
                bool(hints.openWorldHint),
            )
        return values

    return asyncio.run(collect())


def render(
    measurements: list[Measurement], schemas: dict[str, int], annotations: dict[str, tuple[str, bool, bool, bool, bool]] | None = None
) -> str:
    """The Markdown table for ``NOTES.md``; with ``annotations`` it also has the four MCP hints of each tool."""

    def hints(tool: str) -> str:
        if annotations is None:
            return ""
        cls, *flags = annotations[tool]
        return f" {cls} | " + " | ".join("yes" if flag else "no" for flag in flags) + " |"

    lines = [
        "| tool |"
        + (" class | readOnly | destructive | idempotent | openWorld |" if annotations is not None else "")
        + " answer | 1.0 result (chars) | default result now (chars) | what the default result holds | schema (chars) |",
        "|---|" + ("---|:-:|:-:|:-:|:-:|" if annotations is not None else "") + "---|---:|---:|---|---:|",
    ]
    for row in measurements:
        lines.append(
            f"| `{row.tool}` |{hints(row.tool)} {row.kind} | {row.before:,} | {row.after:,} | {row.note} | {schemas[row.tool]:,} |"
        )
    lines.append(
        f"| **30 tools** |{' | | | | |' if annotations is not None else ''} | {sum(r.before for r in measurements):,} | "
        f"{sum(r.after for r in measurements):,} | "
        f"largest: {max(r.after for r in measurements):,} | {sum(schemas[r.tool] for r in measurements):,} |"
    )
    return "\n".join(lines)


def main() -> None:
    """Print the table (run outside pytest: the mocked Arcane is an ``httpx.MockTransport``)."""
    os.environ.setdefault("ARCANE_BASE_URL", "http://localhost:3552")
    os.environ.setdefault("ARCANE_API_KEY", "report-key")
    os.environ.pop("ARCANE_MCP_MAX_RESPONSE_CHARS", None)
    os.environ["ARCANE_MCP_CONFIRM"] = "none"  # the deployment's mode: gated action tools run in one call
    # The action tools are audited: keep the report's entries out of the developer's real audit log.
    os.environ["ARCANE_MCP_AUDIT_LOG"] = os.path.join(tempfile.mkdtemp(prefix="arcane-mcp-report-"), "audit.log")

    from arcane_mcp import client
    from tests.conftest import build_full_server

    arcane = MockArcane()
    client._client = httpx.AsyncClient(base_url="http://localhost:3552", transport=httpx.MockTransport(arcane))
    server = build_full_server()
    print(render(asyncio.run(measure(server, arcane)), schema_sizes(server), annotation_values(server)))


if __name__ == "__main__":
    main()
