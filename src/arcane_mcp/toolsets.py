"""Which tools a server registers: ``ARCANE_MCP_TOOLSET`` and the variables around it.

Every tool definition is sent to the model with every request, and a tool that
is not there cannot be called by mistake.  The selection is computed once at
startup from :data:`arcane_mcp.safety.TOOLS` — the same table that holds the
classification — and enforced at registration (``safety.serve_only``): a tool
outside it is not registered, so it is neither listed nor callable, whatever
the client's own configuration says.

Resolution order, each step on the result of the one before:

1. ``ARCANE_MCP_TOOLSET`` — ``core`` (default: the rows marked ``core``),
   ``readonly`` (every row of class ``read``), ``full`` (every row) or
   ``none`` (nothing: "exactly the tools I name in the include list");
2. ``ARCANE_MCP_TOOLS_INCLUDE`` adds — a comma-separated list of tool names
   and / or tags;
3. ``ARCANE_MCP_TOOLS_EXCLUDE`` removes — same syntax, and it always wins over
   the two steps before;
4. ``ARCANE_MCP_READ_ONLY=1`` removes every tool that is not of class
   ``read``, whatever the other three say.

A **tag** is a tool set (``core``, ``readonly``, ``full``), a class (``read``,
``write``, ``destructive``) or a group — the tool module (``containers``,
``projects``, ``volumes`` ...).

Everything fails closed (:class:`~arcane_mcp.safety.ConfigurationError`, the
server does not start): an unknown tool set, an unknown name in either list,
an unreadable ``ARCANE_MCP_READ_ONLY``, a selection without any tool, and a
selection that cannot work (a gated tool in ``token`` mode without
``confirm_operation``).  ``confirm_operation`` and ``get_operation_status``
do not exist with ``ARCANE_MCP_CONFIRM=none``; a tag never brings them in
then, and naming one of them in the include list is an error.
"""

from __future__ import annotations

import difflib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .safety import TOKEN_TOOLS, TOOLS, ConfigurationError, ConfirmMode, ToolClass, confirm_mode

TOOLSET_ENV_VAR = "ARCANE_MCP_TOOLSET"
INCLUDE_ENV_VAR = "ARCANE_MCP_TOOLS_INCLUDE"
EXCLUDE_ENV_VAR = "ARCANE_MCP_TOOLS_EXCLUDE"
READ_ONLY_ENV_VAR = "ARCANE_MCP_READ_ONLY"

_ON = frozenset({"1", "true", "yes", "on"})
_OFF = frozenset({"", "0", "false", "no", "off"})


class Toolset(StrEnum):
    CORE = "core"
    READONLY = "readonly"
    FULL = "full"
    NONE = "none"


def toolset_members(toolset: Toolset) -> frozenset[str]:
    """The tool names of one tool set, derived from the table (never from name patterns)."""
    if toolset is Toolset.CORE:
        return frozenset(name for name, spec in TOOLS.items() if spec.core)
    if toolset is Toolset.READONLY:
        return frozenset(name for name, spec in TOOLS.items() if spec.cls is ToolClass.READ)
    if toolset is Toolset.FULL:
        return frozenset(TOOLS)
    return frozenset()


def tags() -> dict[str, frozenset[str]]:
    """Every tag usable in the include / exclude lists, with its tools: tool sets, classes and groups."""
    result = {toolset.value: toolset_members(toolset) for toolset in Toolset if toolset is not Toolset.NONE}
    for cls in ToolClass:
        result[cls.value] = frozenset(name for name, spec in TOOLS.items() if spec.cls is cls)
    for group in dict.fromkeys(spec.group for spec in TOOLS.values()):
        result[group] = frozenset(name for name, spec in TOOLS.items() if spec.group == group)
    return result


@dataclass(frozen=True)
class Selection:
    """What one server registers, and the settings that led to it."""

    toolset: Toolset
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    read_only: bool
    names: frozenset[str]

    def describe(self) -> str:
        """One line for the startup log: the settings and how many of the table's tools they leave."""
        parts = [f"toolset={self.toolset.value}"]
        if self.include:
            parts.append(f"include={','.join(self.include)}")
        if self.exclude:
            parts.append(f"exclude={','.join(self.exclude)}")
        if self.read_only:
            parts.append("read-only")
        return f"{' '.join(parts)}: {len(self.names)} of {len(TOOLS)} tools"


def _entries(raw: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))


def _flag(variable: str, raw: str) -> bool:
    value = raw.strip().lower()
    if value in _ON:
        return True
    if value in _OFF:
        return False
    raise ConfigurationError(f"{variable}={raw!r} is not a switch; use 1 or 0.")


def _expand(variable: str, entries: tuple[str, ...], known_tags: Mapping[str, frozenset[str]]) -> tuple[frozenset[str], frozenset[str]]:
    """``(tools named one by one, tools brought in by a tag)``; an entry that is neither stops the server."""
    unknown = [entry for entry in entries if entry not in TOOLS and entry not in known_tags]
    if unknown:
        candidates = [*TOOLS, *known_tags]
        described = []
        for entry in unknown:
            close = difflib.get_close_matches(entry, candidates, n=1)
            described.append(f"{entry!r} (did you mean {close[0]!r}?)" if close else repr(entry))
        raise ConfigurationError(
            f"{variable} names {'an unknown tool or tag' if len(unknown) == 1 else 'unknown tools or tags'}: {', '.join(described)}. "
            f"Use tool names (docs/tool-classification.md) or tags: {', '.join(known_tags)}."
        )
    by_name = frozenset(entry for entry in entries if entry in TOOLS)
    by_tag = frozenset().union(*(known_tags[entry] for entry in entries if entry in known_tags))
    return by_name, by_tag


def resolve(environ: Mapping[str, str] | None = None, mode: ConfirmMode | None = None) -> Selection:
    """The selection the environment asks for; :class:`ConfigurationError` when it cannot be honoured exactly.

    ``environ`` defaults to the process environment and ``mode`` to
    :func:`~arcane_mcp.safety.confirm_mode`.
    """
    env = os.environ if environ is None else environ
    mode = confirm_mode() if mode is None else mode
    known_tags = tags()
    clash = sorted(set(known_tags) & set(TOOLS))
    if clash:  # pragma: no cover - a mistake in safety.TOOLS, caught by the first start
        raise ConfigurationError(f"Tool names that are also tags: {', '.join(clash)}.")

    raw_toolset = env.get(TOOLSET_ENV_VAR, "").strip().lower()
    try:
        toolset = Toolset(raw_toolset) if raw_toolset else Toolset.CORE
    except ValueError:
        allowed = ", ".join(item.value for item in Toolset)
        raise ConfigurationError(f"{TOOLSET_ENV_VAR}={raw_toolset!r} is not a tool set; use one of: {allowed}.") from None
    include = _entries(env.get(INCLUDE_ENV_VAR, ""))
    exclude = _entries(env.get(EXCLUDE_ENV_VAR, ""))
    read_only = _flag(READ_ONLY_ENV_VAR, env.get(READ_ONLY_ENV_VAR, ""))

    included_by_name, included_by_tag = _expand(INCLUDE_ENV_VAR, include, known_tags)
    excluded = frozenset().union(*_expand(EXCLUDE_ENV_VAR, exclude, known_tags))

    # Tools that do not exist in this confirmation mode: a tag never means them, a name asks for the impossible.
    absent = TOKEN_TOOLS if mode is ConfirmMode.NONE else frozenset()
    impossible = sorted(included_by_name & absent)
    if impossible:
        raise ConfigurationError(
            f"{INCLUDE_ENV_VAR} names {', '.join(impossible)}, which does not exist with ARCANE_MCP_CONFIRM=none "
            "(gated tools run at once; there is no token to confirm). Remove it from the list."
        )

    names = (toolset_members(toolset) | included_by_tag | included_by_name) - absent - excluded
    if read_only:
        names = frozenset(name for name in names if TOOLS[name].cls is ToolClass.READ)

    selection = Selection(toolset=toolset, include=include, exclude=exclude, read_only=read_only, names=frozenset(names))
    if not names:
        raise ConfigurationError(
            f"No tool is left to serve ({selection.describe()}). With {TOOLSET_ENV_VAR}=none, list the tools in {INCLUDE_ENV_VAR}."
        )
    gated = sorted(name for name in names if TOOLS[name].gated)
    if mode is ConfirmMode.TOKEN and gated and "confirm_operation" not in names:
        shown = ", ".join(gated[:5]) + (f" and {len(gated) - 5} more" if len(gated) > 5 else "")
        raise ConfigurationError(
            f"ARCANE_MCP_CONFIRM=token, but confirm_operation is not among the selected tools, so {shown} could never run. "
            f"Add confirm_operation to {INCLUDE_ENV_VAR}, exclude the tools that ask for confirmation, or use another confirmation mode."
        )
    return selection
