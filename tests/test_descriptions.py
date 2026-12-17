"""Every tool definition is read by the model on every request: descriptions are short, guidance sits on the parameter.

``tests/test_list_tools.py`` holds the list tools to this; here it is all of
them (brief Phase 5.6 / HERMES item 4):

* a description is one or two sentences, at most :data:`MAX_DESCRIPTION`
  characters, without markup or "NOTE:" paragraphs;
* every parameter except ``env_id`` has a description of at most
  :data:`MAX_PARAMETER_DESCRIPTION` characters (:data:`UNDESCRIBED`, the
  table of exceptions, is empty);
* the size of all definitions together has a ceiling per tool set
  (:data:`MAX_SCHEMA`), so growth is a decision.  ``NOTES.md`` records the
  measured values.
"""

from __future__ import annotations

import re

import pytest

from arcane_mcp import toolsets
from tests.conftest import build_full_server
from tests.hermes_report import HERMES_TOOLS, schema_sizes
from tests.test_list_tools import MAX_LIST_DESCRIPTION, MAX_PARAMETER_DESCRIPTION, build_tool_descriptions
from tests.test_spec_routes import TOOL_SCHEMAS

MAX_DESCRIPTION = MAX_LIST_DESCRIPTION
DESCRIPTIONS = build_tool_descriptions()

#: ``tool -> (parameters without a description, why)``.  Empty since Phase 6: every parameter is described.
UNDESCRIBED: dict[str, tuple[set[str], str]] = {}


def sentences(description: str) -> list[str]:
    """The sentences of a description: split after ``.`` / ``!`` / ``?`` followed by whitespace ("e.g." is no end)."""
    flat = " ".join(description.split()).replace("e.g.", "eg").replace("i.e.", "ie")
    return [part for part in re.split(r"(?<=[.!?])\s+", flat) if part]


def test_the_sentence_counter_counts() -> None:
    assert len(sentences("List things (compact: id, name). An item's id is for get_thing.")) == 2
    assert len(sentences("Remove a volume; its data is deleted.\n\nAsks for confirmation.")) == 2
    assert len(sentences("One. Two, e.g. this. Three!")) == 3
    assert len(sentences("Check v1.27 of nginx:1.27 at ghcr.io/org/app")) == 1


@pytest.mark.parametrize("tool_name", sorted(TOOL_SCHEMAS))
def test_description_is_one_or_two_short_sentences(tool_name: str) -> None:
    description = DESCRIPTIONS[tool_name]
    flat = " ".join(description.split())
    assert 15 <= len(flat) <= MAX_DESCRIPTION, f"{tool_name}: {len(flat)} chars"
    assert len(sentences(description)) <= 2, f"{tool_name}: {sentences(description)}"
    assert "``" not in description and "NOTE" not in description and "\n\n\n" not in description, tool_name
    assert not re.search(r"(?m)^\s*(Args|Parameters|Returns)\s*:?\s*$", description), f"{tool_name}: parameters are described in the schema"


@pytest.mark.parametrize("tool_name", sorted(TOOL_SCHEMAS))
def test_parameters_are_described_in_the_schema(tool_name: str) -> None:
    allowed, _ = UNDESCRIBED.get(tool_name, (set(), ""))
    missing = set()
    for name, schema in TOOL_SCHEMAS[tool_name].get("properties", {}).items():
        description = schema.get("description")
        if not description:
            if name != "env_id":  # the same on every tool; its default is the server's configured environment
                missing.add(name)
            continue
        assert len(description) <= MAX_PARAMETER_DESCRIPTION, f"{tool_name}.{name}: {len(description)} chars"
    assert missing == allowed, f"{tool_name}: undescribed {sorted(missing)}, expected {sorted(allowed)}"


def test_the_exceptions_are_real_tools_with_a_reason() -> None:
    assert set(UNDESCRIBED) <= set(TOOL_SCHEMAS)
    assert all(parameters and len(reason) > 20 for parameters, reason in UNDESCRIBED.values())


def test_env_id_carries_no_description_and_shows_its_default() -> None:
    """121 copies of a sentence would cost more than the model gains; the default is the one place it reads."""
    optional = [
        schema["properties"]["env_id"]
        for schema in TOOL_SCHEMAS.values()
        if "env_id" in schema.get("properties", {}) and "env_id" not in schema.get("required", [])
    ]
    assert len(optional) > 100 and all(env_id == {"default": "0", "type": "string"} for env_id in optional)


# ── total size per tool set ────────────────────────────────────────────


def tool_sets() -> dict[str, list[str]]:
    """The tool sets of ``ARCANE_MCP_TOOLSET`` (from the table, see ``tests/test_toolsets.py``) and the Hermes deployment's 30 tools."""
    sets = {
        toolset.value: toolsets.toolset_members(toolset)
        for toolset in (toolsets.Toolset.FULL, toolsets.Toolset.READONLY, toolsets.Toolset.CORE)
    }
    return {**{name: sorted(members) for name, members in sets.items()}, "hermes": sorted(HERMES_TOOLS)}


#: Ceiling per tool set: characters of compact JSON of ``{name, description, inputSchema}`` of all its tools.
#: Measured after Phase 5 (before: with ``agent_token`` on 120 tools) and again after Phase 6 part A (six stubs
#: removed, ``get_container_logs`` real) and in Phase 7 (``core`` as the table defines it: 26 tools): see NOTES.md.
MAX_SCHEMA = {"full": 69_000, "readonly": 40_000, "core": 20_500, "hermes": 24_500}


def test_total_schema_size_per_tool_set() -> None:
    sizes = schema_sizes(build_full_server())
    measured = {name: sum(sizes[tool] for tool in tools) for name, tools in tool_sets().items()}
    counts = {name: len(tools) for name, tools in tool_sets().items()}
    assert counts == {"full": 121, "readonly": 56, "core": 26, "hermes": 30}, counts
    assert measured["core"] < 0.3 * measured["full"], measured
    for name, total in measured.items():
        assert total <= MAX_SCHEMA[name], f"{name}: {total} chars (ceiling {MAX_SCHEMA[name]}); all: {measured}"
        assert total >= MAX_SCHEMA[name] * 0.9, f"{name}: {total} chars - lower the ceiling ({MAX_SCHEMA[name]}) to keep it meaningful"
