"""Every tool definition is read by the model on every request: descriptions are short, guidance sits on the parameter.

``tests/test_list_tools.py`` holds the list tools to this; here it is all of
them (brief Phase 5.6 / HERMES item 4):

* a description is one or two sentences, at most :data:`MAX_DESCRIPTION`
  characters, without markup or "NOTE:" paragraphs;
* every parameter except ``env_id`` has a description of at most
  :data:`MAX_PARAMETER_DESCRIPTION` characters — except the parameters in
  :data:`UNDESCRIBED`, which belong to tools Phase 6 removes or rewrites;
* the size of all definitions together has a ceiling per tool set
  (:data:`MAX_SCHEMA`), so growth is a decision.  ``NOTES.md`` records the
  measured values.
"""

from __future__ import annotations

import re

import pytest

from arcane_mcp import safety
from tests.conftest import build_full_server
from tests.hermes_report import HERMES_TOOLS, schema_sizes
from tests.test_list_tools import MAX_LIST_DESCRIPTION, MAX_PARAMETER_DESCRIPTION, build_tool_descriptions
from tests.test_spec_routes import TOOL_SCHEMAS

MAX_DESCRIPTION = MAX_LIST_DESCRIPTION
DESCRIPTIONS = build_tool_descriptions()

STUB = "stub that only fails; Phase 6 removes the tool"
REWORK = "the request is known drift (KNOWN_DRIFT); Phase 6 rewrites the tool and its arguments"
#: ``tool -> (parameters without a description, why)``.  Must shrink to nothing in Phase 6.
UNDESCRIBED: dict[str, tuple[set[str], str]] = {
    "create_volume_directory": ({"name", "path"}, STUB),
    "delete_volume_file": ({"name", "path"}, STUB),
    "upload_to_volume": ({"name", "path", "content"}, STUB),
    "exec_in_container": ({"command"}, STUB),
    "get_container_logs": ({"tail"}, STUB),
    "trigger_webhook": ({"token", "action"}, STUB),
    "build_image": ({"dockerfile_content", "tag"}, REWORK),
    "commit_container": ({"repo", "tag"}, REWORK),
    "create_container": ({"image", "name", "env", "labels"}, REWORK),
    "create_network": ({"name", "driver"}, REWORK),
    "pull_image": ({"repository", "tag"}, REWORK),
    "search_images": ({"query"}, REWORK),
    "tag_image": ({"source", "target"}, REWORK),
    "stop_container": ({"timeout"}, "the argument is not sent (review finding 9); Phase 6 sends or removes it"),
    "restart_container": ({"timeout"}, "the argument is not sent (review finding 9); Phase 6 sends or removes it"),
}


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

#: The ``core`` tool set as the brief's Phase 7 lists it (the ones that exist today).
CORE_TO_BE = (
    "find_project list_projects get_project projects_with_updates update_project_images redeploy_project restart_project "
    "project_down get_project_compose update_project list_containers inspect_container start_container stop_container "
    "restart_container get_container_logs list_images get_updater_status get_updater_history list_events list_activities "
    "get_activity read_audit_log confirm_operation"
).split()


def tool_sets() -> dict[str, list[str]]:
    return {
        "full": sorted(TOOL_SCHEMAS),
        "readonly": sorted(name for name in TOOL_SCHEMAS if safety.TOOLS[name].cls is safety.ToolClass.READ),
        "core": sorted(name for name in CORE_TO_BE if name in TOOL_SCHEMAS),
        "hermes": sorted(HERMES_TOOLS),
    }


#: Ceiling per tool set: characters of compact JSON of ``{name, description, inputSchema}`` of all its tools.
#: Measured after Phase 5 (before: with ``agent_token`` on 120 tools): see NOTES.md.
MAX_SCHEMA = {"full": 71_000, "readonly": 40_000, "core": 19_000, "hermes": 24_500}


def test_total_schema_size_per_tool_set() -> None:
    sizes = schema_sizes(build_full_server())
    measured = {name: sum(sizes[tool] for tool in tools) for name, tools in tool_sets().items()}
    counts = {name: len(tools) for name, tools in tool_sets().items()}
    assert counts == {"full": 129, "readonly": 59, "core": 24, "hermes": 30}, counts
    for name, total in measured.items():
        assert total <= MAX_SCHEMA[name], f"{name}: {total} chars (ceiling {MAX_SCHEMA[name]}); all: {measured}"
        assert total >= MAX_SCHEMA[name] * 0.9, f"{name}: {total} chars - lower the ceiling ({MAX_SCHEMA[name]}) to keep it meaningful"
