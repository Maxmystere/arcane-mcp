"""The 30 tools one deployment registers by exact name: names, result sizes, schema size.

Context (the deployment's own notes): Hermes Agent v1.0.3 calls this server
with a small local model.  It filters tools on exact names, sends the full
schema of every enabled tool with every request, and replaces any result over
50,000 characters by a 1,500-character preview.  So:

* none of the 30 names may change (:func:`test_the_30_tool_names_are_registered`);
* the *default* call of each tool must stay inside the response budget — far
  below the 50,000-character limit — against a realistic amount of full-size
  data (:mod:`tests.hermes_report` holds the fixture sizes and prints the table
  recorded in ``NOTES.md``);
* the schemas must stay small (:func:`test_schema_size_of_the_30_tools`).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp import budget
from arcane_mcp.listing import DEFAULT_LIMIT
from tests.hermes_report import (
    ACTION_TOOLS,
    ACTIVITY_MESSAGES,
    CLIENT_SPILL_LIMIT,
    HERMES_TOOLS,
    READ_TOOLS,
    RECORDS,
    STREAM_LINES,
    MockArcane,
    measure_tool,
    schema_sizes,
)
from tests.test_list_tools import LIST_TOOLS, MAX_LIST_DESCRIPTION
from tests.test_spec_routes import TOOL_SCHEMAS

#: Upper bound for the 30 tool definitions together (characters of compact
#: JSON).  Measured: 23,669 (25,873 while every tool still took ``agent_token``).
#: It is sent with every request, so growth has to be a decision, not an accident.
MAX_TOTAL_SCHEMA = 24_500
#: No single definition may dominate: the largest is list_containers (10 filters).
MAX_TOOL_SCHEMA = 2_400

HERMES_LIST_TOOLS = sorted(set(HERMES_TOOLS) & set(LIST_TOOLS))


def test_the_30_tool_names_are_registered() -> None:
    """Renaming any of these silently removes the tool from that deployment."""
    assert len(READ_TOOLS) == 26 and len(ACTION_TOOLS) == 4 and len(set(HERMES_TOOLS)) == 30
    missing = sorted(set(HERMES_TOOLS) - set(TOOL_SCHEMAS))
    assert not missing, f"tools the deployment registers by name are gone: {missing}"


def test_which_of_the_30_are_list_tools() -> None:
    """Every collection among the 30 has the list contract (limit / start / detail, compact default)."""
    assert HERMES_LIST_TOOLS == [
        "get_image_vulnerabilities",
        "get_updater_history",
        "get_volume_sizes",
        "list_activities",
        "list_all_vulnerabilities",
        "list_containers",
        "list_events",
        "list_ignored_vulnerabilities",
        "list_images",
        "list_networks",
        "list_ports",
        "list_projects",
        "list_volumes",
    ]


@pytest.mark.parametrize(
    ("tool_name", "filters"),
    [
        ("list_containers", {"status", "project", "search", "updates", "label"}),
        ("list_images", {"search", "in_use", "updates"}),
        ("list_networks", {"search", "in_use"}),
        ("list_volumes", {"search", "in_use"}),
        ("list_ports", {"search"}),
        ("list_projects", {"search", "status", "updates", "name"}),
        ("list_all_vulnerabilities", {"severity", "image_name", "fix_available", "search"}),
        ("get_image_vulnerabilities", {"severity", "search"}),
        ("list_ignored_vulnerabilities", {"search"}),
        ("list_activities", {"status", "activity_type", "resource_type", "search"}),
        ("list_events", {"severity", "event_type", "since", "search"}),
    ],
)
def test_list_tools_have_the_filters_an_operator_needs(tool_name: str, filters: set[str]) -> None:
    """State/status and project for containers, severity for vulnerabilities, and what else the spec offers."""
    properties = TOOL_SCHEMAS[tool_name]["properties"]
    assert filters <= set(properties), sorted(filters - set(properties))
    for name in filters:
        assert properties[name].get("description"), f"{tool_name}.{name} has no description"


@pytest.fixture
def arcane(httpx_mock: Any) -> MockArcane:
    mock = MockArcane()
    httpx_mock.add_callback(mock, is_reusable=True)
    return mock


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
@pytest.mark.parametrize("tool_name", HERMES_TOOLS)
async def test_default_result_fits_the_budget_with_realistic_data(
    tool_name: str, full_mcp: FastMCP, arcane: MockArcane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worst-case default output: full-size records, long texts, and as many of them as a busy host has."""
    monkeypatch.setenv("ARCANE_MCP_CONFIRM", "none")  # the deployment's mode: the client approves, action tools run in one call
    measured, result = await measure_tool(full_mcp, arcane, tool_name)
    assert "error" not in result, result
    assert measured.after <= budget.DEFAULT_MAX_RESPONSE_CHARS, f"{tool_name}: {measured.after} chars"
    assert measured.after < CLIENT_SPILL_LIMIT / 2
    assert measured.after == len(json.dumps(result, separators=(",", ":"), ensure_ascii=False))

    if tool_name in LIST_TOOLS:
        assert measured.kind == "list"
        available = RECORDS[LIST_TOOLS[tool_name]]
        assert 1 <= result["returned"] == len(result["items"]) <= DEFAULT_LIMIT
        assert result["total"] in (available, None)
        if available > result["returned"]:
            # There is more than was returned: the result says so and where to continue.
            assert result["has_more"] is True
            assert result["next_start"] == result["returned"]
        if result.get("truncated"):
            omitted = DEFAULT_LIMIT - result["returned"]
            assert f"{omitted} omitted" in result["hint"] and f"start={result['returned']}" in result["hint"]
        # The old tool merged every page of full records: several times as much, usually far more.
        assert measured.before >= 5 * measured.after
    elif measured.kind == "stream":
        # A summary instead of the log: the count, and the last lines (each clipped).
        assert result["success"] is True and result["action"] == tool_name and result["project"]["name"] == "radarr"
        assert result["log_lines"] == STREAM_LINES and len(result["log_tail"]) == 5
        assert result["log_tail"][-1].startswith(f"{STREAM_LINES - 1:04d} ")
        assert measured.after < 1500 and measured.before > 50 * measured.after
    else:
        assert result.get("truncated") is not True, f"{tool_name} needed truncation: {result.get('hint')}"


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
async def test_get_activity_returns_the_newest_log_lines_of_a_long_activity(full_mcp: FastMCP, arcane: MockArcane) -> None:
    """700 KB of log messages in Arcane; the default call asks for the newest 50 and clips each line."""
    measured, result = await measure_tool(full_mcp, arcane, "get_activity")
    assert measured.before > 500_000
    assert measured.after < 15_000
    assert result["messages_returned"] == 50 < ACTIVITY_MESSAGES
    assert "larger tail" in result["note"]
    assert all(isinstance(line, str) and len(line) < 300 for line in result["messages"])
    assert result["activity"]["id"]


@pytest.mark.asyncio
@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
async def test_total_default_output_of_all_30_tools(full_mcp: FastMCP, arcane: MockArcane) -> None:
    """One call to each tool: the sum is what the client's per-turn cap (about 157,000 chars) is compared with."""
    total = 0
    for tool_name in HERMES_TOOLS:
        measured, _ = await measure_tool(full_mcp, arcane, tool_name)
        total += measured.after
    assert total <= 30 * budget.DEFAULT_MAX_RESPONSE_CHARS
    assert total < 300_000  # measured: about 218,000, against 16.2 million characters before


# ── schema size ────────────────────────────────────────────────────────


def test_schema_size_of_the_30_tools() -> None:
    from tests.conftest import build_full_server

    sizes = schema_sizes(build_full_server())
    ours = {name: sizes[name] for name in HERMES_TOOLS}
    assert sum(ours.values()) <= MAX_TOTAL_SCHEMA, f"{sum(ours.values())} chars: {sorted(ours.items(), key=lambda kv: -kv[1])[:5]}"
    assert max(ours.values()) <= MAX_TOOL_SCHEMA, max(ours.items(), key=lambda kv: kv[1])


def test_descriptions_of_the_30_tools_are_one_or_two_sentences() -> None:
    from tests.test_list_tools import build_tool_descriptions

    descriptions = build_tool_descriptions()
    for name in HERMES_TOOLS:
        description = " ".join(descriptions[name].split())
        assert 15 <= len(description) <= MAX_LIST_DESCRIPTION, f"{name}: {len(description)} chars"
        sentences = [part for part in description.replace("e.g.", "eg").split(". ") if part.strip()]
        assert len(sentences) <= 3, f"{name}: {description!r}"  # two sentences plus the compact-items line
