"""The Markdown of ``docs/tool-classification.md``, generated from ``arcane_mcp.safety.TOOLS``.

Regenerate the file with ``uv run python -m tests.classification_doc > docs/tool-classification.md``.
"""

from __future__ import annotations

import sys

from arcane_mcp.safety import TOOLS, ToolClass, annotations_for

_CLASSIFICATION_HEAD = """# Tool classification

Generated from `arcane_mcp.safety.TOOLS`, the one table that decides each tool's title, its MCP
annotations, whether it asks for confirmation and which tool sets it is in. Do not edit: `tests/test_classification.py`
fails when this file and the table differ. Regenerate with

    uv run python -m tests.classification_doc > docs/tool-classification.md

* **read** — changes nothing on the Arcane side: only `GET` / `HEAD` requests, or a local helper.
  `readOnlyHint` is true for these tools and for no other.
* **write** — changes state without deleting anything (start, stop, create, pull, settings).
* **destructive** — removes or replaces something the API cannot bring back (containers, volumes,
  images, records, a running deployment). `destructiveHint` is true.

`openWorldHint` is false for every tool: the server only talks to the configured Arcane instance.

"Asks" means the tool goes through `propose_operation`. What happens then depends on
`ARCANE_MCP_CONFIRM`: `elicit` (default) asks the user through MCP elicitation and runs on an
explicit yes; `token` returns a `confirmation_token` for `confirm_operation` — a second look for
the agent, not approval by a person; `none` runs at once, for clients that ask their user before
every tool call. Every destructive tool asks, and so do the few writes that hit many containers at
once or store a compose file. With `ARCANE_MCP_CONFIRM_WRITES=1` (only with `elicit`) every
other write asks the user the same way before it runs. A tool with a `dry_run` argument only
reports while that is true (the default). Every change is written to the audit log in every mode.

"Group" is the tool's module and "core" marks the default tool set. `ARCANE_MCP_TOOLSET` selects
`core` (default), `readonly` (every tool of class read), `full` (every row) or `none`;
`ARCANE_MCP_TOOLS_INCLUDE` then adds and `ARCANE_MCP_TOOLS_EXCLUDE` removes tool names, groups,
classes or tool sets, and `ARCANE_MCP_READ_ONLY=1` leaves only class read. A tool that is not
selected is not registered.
"""


def classification_document() -> str:
    """:data:`TOOLS` as the Markdown document ``docs/tool-classification.md`` (a test keeps the file in step)."""
    counts = {cls: sum(1 for spec in TOOLS.values() if spec.cls is cls) for cls in ToolClass}
    summary = ", ".join(f"{count} {cls.value}" for cls, count in counts.items())
    lines = [
        _CLASSIFICATION_HEAD,
        f"{len(TOOLS)} tools: {summary}; {sum(1 for spec in TOOLS.values() if spec.gated)} ask for confirmation; "
        f"{sum(1 for spec in TOOLS.values() if spec.core)} are in `core`.",
        "",
        "| tool | title | group | class | core | asks | readOnlyHint | destructiveHint | idempotentHint |",
        "|---|---|---|---|:-:|:-:|:-:|:-:|:-:|",
    ]
    for name, spec in TOOLS.items():
        hints = annotations_for(spec)
        flags = (spec.core, spec.gated, hints.readOnlyHint, hints.destructiveHint, hints.idempotentHint)
        cells = " | ".join("yes" if flag else "no" for flag in flags)
        lines.append(f"| `{name}` | {spec.title} | {spec.group} | {spec.cls.value} | {cells} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.stdout.buffer.write(classification_document().encode())  # UTF-8 and "\n" on every platform
