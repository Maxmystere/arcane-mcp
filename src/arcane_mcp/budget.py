"""Response size budget: no tool result may flood the agent's context.

An MCP client hands a tool result to the model as text.  Arcane happily returns
86 KB project lists, 700 KB activity lists and build logs of any length; a
client that receives one either spills it to a file the agent cannot read or
burns the context window on it.  :func:`fit_to_budget` shortens a result until
its serialised form fits ``ARCANE_MCP_MAX_RESPONSE_CHARS`` (default 20000
characters; ``0`` disables the budget) and says so in the result:

* list results (``items``, or the legacy ``data`` envelope key) lose items from
  the end: ``"truncated": true``, ``"returned"`` and a ``"hint"`` naming
  ``limit`` / ``start`` / filters;
* stream results (``logs``) keep the first and last lines; ``"logs_dropped"``
  says how many lines went missing in between;
* error results keep ``error`` and ``status_code`` and shorten ``detail``;
* anything else (inspect output, compose content, ...) has its largest string
  and list fields shortened, largest first; if that is not enough, dicts and
  lists lose trailing entries (``"...": "N more keys omitted"``).  The fields
  are named in ``"truncated_fields"``;
* ``confirmation_token`` is never touched: a proposal
  that lost its token could not be confirmed.

The size that is measured is the size of the JSON text FastMCP puts into the
tool result's text content block (``pydantic_core.to_json``, compact
separators, non-ASCII characters unescaped), counted in characters.  The budget
is **per representation**: FastMCP also sends a dict result as
``structuredContent`` (same data, same size), so a client that forwards both
the text block and the structured content to its model hands over up to twice
the budget.  The MCP specification asks servers to send both for backwards
compatibility, so neither is dropped here.

It is applied in two places so that every tool is covered:

* :func:`arcane_mcp.client.handle_api_errors` — every tool that talks to
  Arcane carries that decorator;
* :class:`ResponseBudgetMiddleware`, installed on the server by
  :func:`install_response_budget` — covers tools without the decorator
  (``confirm_operation``, ``read_audit_log``, ...).

Applying it twice is harmless: a result that already fits is returned as is.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Literal

import mcp.types as mt
import pydantic_core
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from pydantic import ValidationError as PydanticValidationError

logger = logging.getLogger(__name__)

ENV_VAR = "ARCANE_MCP_MAX_RESPONSE_CHARS"
DEFAULT_MAX_RESPONSE_CHARS = 20000
#: Budgets between 1 and this value are raised to it: below it there is no room
#: for the truncation notice itself, so "it fits" could not be guaranteed.
MIN_BUDGET = 400

#: Keys that hold "the list" of a list result, in order of preference.
#: ``items`` is what :func:`arcane_mcp.listing.fetch_list` returns; ``data`` is
#: Arcane's own envelope key, still returned by tools that pass a list through.
LIST_KEYS = ("items", "data")

_MAX_LOG_LINE = 500
_MIN_STRING = 64
_KEEP_STRING = 32
_MAX_TRUNCATED_FIELDS = 10
#: Strings above this length are shortened before any dict entry is dropped.
_LONG_STRING = 256
#: A child container below this size counts as part of its parent's own weight.
_SMALL_CONTAINER = 400
_MAX_SHRINK_ROUNDS = 40
#: Characters reserved for the marker a trimmed dict / list keeps.
_MARKER_ROOM = 48


def _effective(value: int) -> int:
    if value <= 0:
        return 0
    return max(value, MIN_BUDGET)


def max_response_chars() -> int:
    """The configured budget in characters; ``0`` means "no budget"."""
    raw = os.environ.get(ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_MAX_RESPONSE_CHARS
    try:
        return _effective(int(raw))
    except ValueError:
        logger.warning("%s=%r is not an integer; using the default %d", ENV_VAR, raw, DEFAULT_MAX_RESPONSE_CHARS)
        return DEFAULT_MAX_RESPONSE_CHARS


def serialize(value: Any) -> str:
    """The JSON text FastMCP sends for ``value`` (same serializer, same separators)."""
    return pydantic_core.to_json(value, fallback=str).decode()


def serialized_size(value: Any) -> int:
    """Length in characters of :func:`serialize`'s output."""
    return len(serialize(value))


# ── helpers ────────────────────────────────────────────────────────────


def _largest_fitting(low: int, high: int, fits: Any) -> int:
    """Largest ``n`` in ``[low, high]`` with ``fits(n)``, or ``low - 1`` if none.

    Assumes ``fits`` is monotone (true up to some point, false after); callers
    whose size is only *nearly* monotone re-check the answer.
    """
    best = low - 1
    while low <= high:
        mid = (low + high) // 2
        if fits(mid):
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return best


#: The marker :func:`_shorten` leaves where text is missing.
_CUT_MARKER = re.compile(r"\[\d+ chars truncated\]")


def is_cut(text: str) -> bool:
    """Whether ``text`` holds the marker of :func:`_shorten`: a copy with its middle missing."""
    return _CUT_MARKER.search(text) is not None


def _shorten(text: str, keep: int) -> str:
    """Keep the head (two thirds) and tail (one third) of ``text``, ``keep`` characters in all."""
    keep = max(keep, 0)
    if keep >= len(text):
        return text
    head = (keep * 2 + 2) // 3
    tail = keep - head
    dropped = len(text) - keep
    return f"{text[:head]}...[{dropped} chars truncated]...{text[len(text) - tail :] if tail else ''}"


def _approx_size(node: Any) -> int:
    if isinstance(node, str):
        return len(node) + 2
    if isinstance(node, dict):
        return 2 + sum(len(str(key)) + 4 + _approx_size(value) for key, value in node.items())
    if isinstance(node, list):
        return 2 + sum(_approx_size(value) + 1 for value in node)
    return len(str(node))


def _candidates(
    node: Any, path: str, found: list[tuple[int, str, Any, Any]], min_string: int, state: _ShrinkState, parent: Any = None, key: Any = None
) -> None:
    """Collect ``(size, path, parent, key)`` for every string that can still be shortened.

    A string qualifies when it is longer than ``min_string`` and has not been
    cut to :data:`_KEEP_STRING` yet.
    """
    if isinstance(node, str):
        if parent is None:
            return
        kept = state.kept(parent, key)
        if (kept is None and len(node) > min_string) or (kept is not None and kept > _KEEP_STRING):
            found.append((len(node) + 2, path, parent, key))
    elif isinstance(node, dict):
        for child_key, child in node.items():
            if path == "" and child_key in _PROTECTED:
                continue
            _candidates(child, f"{path}.{child_key}" if path else str(child_key), found, min_string, state, node, child_key)
    elif isinstance(node, list):
        for index, child in enumerate(node):
            _candidates(child, f"{path}[{index}]", found, min_string, state, node, index)


#: Top-level keys the generic shrinker never shortens: the notice itself, and
#: what a caller needs to act on the result (a proposal without its
#: ``confirmation_token`` cannot be confirmed).
_PROTECTED = frozenset({"hint", "truncated", "truncated_fields", "status_code", "confirmation_token"})
#: Keys that are never dropped from a dict at any depth: what identifies the thing.
_KEEP_KEYS = frozenset({"id", "name", "status", "state", "error", "success"})
#: Top-level keys that are never *dropped* (they may still be shortened).
_ROOT_KEEP = (
    _PROTECTED
    | _KEEP_KEYS
    | {"total", "returned", "start", "limit", "has_more", "next_start", "action", "target", "classification", "executed", "next_step"}
)
#: Keys :func:`_last_resort` carries over when they are present, most important first.
_IDENTITY_KEYS = ("status", "confirmation_token", "action", "target", "id", "name", "classification")
#: Marker key left in a dict whose trailing entries were dropped.
OMITTED_KEY = "..."
_ROOT_PATH = "(top level)"


class _ShrinkState:
    """What one :func:`_shrink_generic` run remembers about the cuts it made."""

    def __init__(self) -> None:
        # (id(parent), key) -> (original text, characters of it that are kept)
        self._strings: dict[tuple[int, Any], tuple[str, int]] = {}
        # id(container) -> entries dropped so far
        self._dropped: dict[int, int] = {}

    def kept(self, parent: Any, key: Any) -> int | None:
        entry = self._strings.get((id(parent), key))
        return entry[1] if entry else None

    def cut_string(self, parent: Any, key: Any, keep: int) -> int:
        """Cut ``parent[key]`` down to ``keep`` characters *of its original text*; returns characters saved.

        Always cutting the original keeps the marker honest: it states how much
        of the original is missing, however many rounds it took to get there.
        """
        value: str = parent[key]
        original, _ = self._strings.get((id(parent), key), (value, len(value)))
        shortened = _shorten(original, keep)
        if len(shortened) >= len(value):
            return 0
        parent[key] = shortened
        self._strings[(id(parent), key)] = (original, keep)
        return len(value) - len(shortened)

    def dropped(self, container: Any, count: int) -> int:
        total = self._dropped.get(id(container), 0) + count
        self._dropped[id(container)] = total
        return total


def _note_cost(work: dict[str, Any], path: str) -> int:
    """Characters that naming ``path`` in ``truncated_fields`` will add to the result (an upper bound)."""
    fields = work.get("truncated_fields")
    if fields is None:
        return len(path) + 26
    return len(path) + 4 if path not in fields and len(fields) < _MAX_TRUNCATED_FIELDS else 0


def _note_field(work: dict[str, Any], path: str) -> None:
    fields: list[str] = work.setdefault("truncated_fields", [])
    if path not in fields and len(fields) < _MAX_TRUNCATED_FIELDS:
        fields.append(path)


def _under(path: str, trimmed: list[str]) -> bool:
    """Is ``path`` inside one of the containers trimmed earlier in this round?"""
    return any(parent == "" or path.startswith((f"{parent}.", f"{parent}[")) for parent in trimmed)


def _contains(path: str, trimmed: list[str]) -> bool:
    """Was a container inside ``path`` trimmed earlier in this round?  (Its size is stale then: next round.)"""
    return any(path == "" or child.startswith((f"{path}.", f"{path}[")) for child in trimmed)


def _shorten_round(work: dict[str, Any], excess: int, min_string: int, state: _ShrinkState) -> bool:
    """One pass over the strings that can be shortened, largest first, until ``excess`` is covered."""
    found: list[tuple[int, str, Any, Any]] = []
    _candidates(work, "", found, min_string, state)
    found.sort(key=lambda entry: (-entry[0], entry[1]))
    remaining = excess
    progressed = False
    for _, path, parent, key in found:
        if remaining <= 0:
            break
        cost = _note_cost(work, path)
        kept = state.kept(parent, key)
        length = len(parent[key]) if kept is None else kept
        # Cutting N characters removes at least N serialised characters
        # (escapes only make the serialised form longer), so one cut is
        # enough when the string alone can absorb the excess, the marker
        # (at most 36 characters) and its truncated_fields entry.
        room = length - remaining - cost - 36
        keep = room if room >= _KEEP_STRING else max(_KEEP_STRING, length // 4)
        saved = state.cut_string(parent, key, max(_KEEP_STRING, min(keep, length - 34)))
        if saved > 0:
            progressed = True
            _note_field(work, path)
            remaining += cost - saved
    return progressed


def _containers(node: Any, path: str, found: list[tuple[int, str, Any]]) -> int:
    """Collect ``(own weight, path, container)`` for every dict / list; returns ``node``'s approximate size.

    A container's *own weight* is the size of the entries that may be dropped
    from it, without its large child containers (which are candidates
    themselves), so the dict with 250 labels is cut rather than the record
    around it.
    """
    if isinstance(node, dict):
        total, own = 2, 0
        keep = _droppable_exceptions(path)
        for key, child in node.items():
            size = len(str(key)) + 4 + _containers(child, f"{path}.{key}" if path else str(key), found)
            total += size
            if key not in keep and not (isinstance(child, dict | list) and size >= _SMALL_CONTAINER):
                own += size
        found.append((own, path, node))
        return total
    if isinstance(node, list):
        total, own = 2, 0
        for index, child in enumerate(node):
            size = 1 + _containers(child, f"{path}[{index}]", found)
            total += size
            if not (isinstance(child, dict | list) and size >= _SMALL_CONTAINER):
                own += size
        found.append((own, path, node))
        return total
    return _approx_size(node)


def _droppable_exceptions(path: str) -> frozenset[str]:
    """Keys that are never dropped from the dict at ``path``."""
    return (_ROOT_KEEP if path == "" else _KEEP_KEYS) | {OMITTED_KEY}


def _drop_entries(container: Any, path: str, remaining: int, state: _ShrinkState) -> int:
    """Drop trailing entries of ``container`` until ``remaining`` characters are saved; returns the saving."""
    saved = 0
    count = 0
    remaining += _MARKER_ROOM  # the marker this leaves behind
    if isinstance(container, dict):
        keep = _droppable_exceptions(path)
        for key in reversed([key for key in container if key not in keep]):
            if saved >= remaining:
                break
            saved += len(str(key)) + 4 + _approx_size(container.pop(key))
            count += 1
        if count:
            marker = f"{state.dropped(container, count)} more keys omitted"
            saved -= 0 if OMITTED_KEY in container else len(marker) + len(OMITTED_KEY) + 6
            container[OMITTED_KEY] = marker
        return saved
    had_marker = bool(state.dropped(container, 0))
    if had_marker:
        container.pop()
    while container and saved < remaining:
        saved += _approx_size(container.pop()) + 1
        count += 1
    if count or had_marker:
        marker = f"... [{state.dropped(container, count)} more items omitted]"
        saved -= 0 if had_marker else len(marker) + 3
        container.append(marker)
    return saved


def _drop_round(work: dict[str, Any], excess: int, state: _ShrinkState, *, top_level: bool = False) -> bool:
    """One pass over the dicts / lists, heaviest first, dropping trailing entries until ``excess`` is covered.

    The top-level dict is left alone unless ``top_level`` — then it is the only
    one cut: losing a whole top-level key is the last thing to try.
    """
    found: list[tuple[int, str, Any]] = []
    _containers(work, "", found)
    found = [entry for entry in found if (entry[1] == "") == top_level]
    found.sort(key=lambda entry: (-entry[0], entry[1]))
    remaining = excess
    trimmed: list[str] = []
    progressed = False
    for own, path, container in found:
        if remaining <= 0 or own <= (0 if top_level else _MIN_STRING):
            break
        if _under(path, trimmed) or _contains(path, trimmed) or path == "truncated_fields":
            continue
        cost = _note_cost(work, path or _ROOT_PATH)
        saved = _drop_entries(container, path, remaining + cost, state)
        if saved > 0:
            progressed = True
            trimmed.append(path)
            _note_field(work, path or _ROOT_PATH)
            remaining += cost - saved
    return progressed


def _shrink_generic(work: dict[str, Any], budget: int) -> dict[str, Any]:
    """Shorten ``work`` in place until it fits; it may still be too large when nothing is left to cut.

    Four stages, each cutting the largest candidates first and stopping as
    soon as the result fits:

    1. long strings (over :data:`_LONG_STRING` characters: compose files,
       logs) keep their head and tail;
    2. dicts and lists lose trailing entries (a marker says how many) — what
       an inspect result with hundreds of labels and env vars needs; ``id`` /
       ``name`` / ``status`` and the like are never dropped;
    3. the remaining strings over :data:`_MIN_STRING` characters are shortened;
    4. whole top-level keys are dropped, last first.

    Deterministic: the same input and budget always give the same output (ties
    are broken by field path).  Each round handles every candidate it needs
    with one serialisation, so the work is O(size), not O(rounds x size).
    """
    state = _ShrinkState()
    stages: tuple[Any, ...] = (
        lambda excess: _shorten_round(work, excess, _LONG_STRING, state),
        lambda excess: _drop_round(work, excess, state),
        lambda excess: _shorten_round(work, excess, _MIN_STRING, state),
        lambda excess: _drop_round(work, excess, state, top_level=True),
    )
    for stage in stages:
        for _ in range(_MAX_SHRINK_ROUNDS):
            excess = serialized_size(work) - budget
            if excess <= 0:
                return work
            if not stage(excess):
                break
    return work


def _last_resort(work: dict[str, Any], budget: int) -> dict[str, Any]:
    """A result that always fits: the notice, what identifies the result, and as much of the serialised text as there is room for."""
    out: dict[str, Any] = {}
    if "error" in work:
        out["error"] = _shorten(str(work["error"]), 120)
    if isinstance(work.get("status_code"), int):
        out["status_code"] = work["status_code"]
    out["truncated"] = True
    out["hint"] = f"Response exceeded {budget} chars and could not be shortened field by field; 'preview' is the start of it."
    for key in _IDENTITY_KEYS:
        value = work.get(key)
        if isinstance(value, str | int) and not isinstance(value, bool) and len(str(value)) <= 80:
            if serialized_size({**out, key: value}) > budget:
                break
            out[key] = value
    shown = ("truncated", "hint", "truncated_fields", *out)
    text = serialize({key: value for key, value in work.items() if key not in shown})

    def fits(length: int) -> bool:
        return serialized_size({**out, "preview": text[:length]}) <= budget

    length = _largest_fitting(0, len(text), fits)
    if length > 0:
        out["preview"] = text[:length]
    return out


def _fit_error(work: dict[str, Any], budget: int) -> dict[str, Any]:
    """Keep ``error`` / ``status_code``; shorten ``detail`` to what fits."""
    detail = work.get("detail")
    if detail is None:
        return work
    text = detail if isinstance(detail, str) else serialize(detail)
    work["hint"] = f"Error detail shortened to fit {budget} chars ({ENV_VAR})."

    def build(keep: int) -> dict[str, Any]:
        return {**work, "detail": _shorten(text, keep)}

    keep = _largest_fitting(0, len(text), lambda n: serialized_size(build(n)) <= budget)
    return build(max(keep, 0))


def _fit_list(work: dict[str, Any], key: str, budget: int, hint: str | None, keep: str = "head") -> dict[str, Any]:
    """Drop items from the end of ``work[key]`` (``keep="tail"``: from the start) until the result fits."""
    items: list[Any] = work[key]
    fetched = len(items)
    start = work.get("start")

    def build(count: int) -> dict[str, Any]:
        out = {name: value for name, value in work.items() if name != key}
        out["returned"] = count
        message = f"Response exceeded {budget} chars ({ENV_VAR}): {count} of {fetched} items shown, {fetched - count} omitted."
        if count < fetched:
            if "has_more" in out:
                out["has_more"] = True
            if isinstance(start, int):
                out["next_start"] = start + count
                message += f" Continue with start={start + count}, or narrow the request with filters."
            elif keep == "tail":
                message = message[:-1] + " (the oldest); the newest are shown."
            else:
                message += " Narrow the request (filters or a lower limit) to see the rest."
        if hint:
            message += f" {hint}"
        out["hint"] = message
        out[key] = items[fetched - count :] if keep == "tail" else items[:count]
        return out

    count = _largest_fitting(0, fetched, lambda n: serialized_size(build(n)) <= budget)
    if count >= 1 or fetched == 0:
        return build(max(count, 0))
    # Not even one item fits (a detail record with a whole compose file in it):
    # keep the first item and shorten its largest fields.
    out = build(1)
    out["hint"] += " The first item alone exceeds the budget, so its largest fields were shortened; use detail=False or fetch one item."
    out = _shrink_generic(out, budget)
    if serialized_size(out) <= budget:
        return out
    # The item cannot be shortened enough.  An empty list that still says
    # where the caller stands beats a preview of raw JSON; next_start skips
    # the item, so following it never returns the same empty page again.
    out = build(0)
    out["hint"] = (
        f"Response exceeded {budget} chars ({ENV_VAR}): the first of {fetched} items alone is larger than the budget, so it is not shown. "
        "Use detail=False, or fetch that one item with its get/inspect tool."
    )
    if isinstance(start, int):
        out["next_start"] = start + 1
        out["hint"] += f" start={start + 1} continues after it."
    if hint:
        out["hint"] += f" {hint}"
    return out


def _fit_logs(work: dict[str, Any], budget: int) -> dict[str, Any]:
    """Keep the head and the tail of ``logs``; report how many lines were dropped."""
    logs: list[Any] = [
        _shorten(line, _MAX_LOG_LINE) if isinstance(line, str) and len(line) > _MAX_LOG_LINE + 40 else line for line in work["logs"]
    ]
    total = len(logs)

    def build(kept: int) -> dict[str, Any]:
        head = (kept + 1) // 2
        tail = kept // 2
        dropped = total - kept
        out = {name: value for name, value in work.items() if name != "logs"}
        if dropped:
            out["logs_dropped"] = dropped
            out["hint"] = (
                f"Response exceeded {budget} chars ({ENV_VAR}): kept the first {head} and last {tail} of {total} log lines. "
                "The activity log has the full output (get_activity with the activityId, when present)."
            )
            out["logs"] = [*logs[:head], f"... [{dropped} log lines dropped] ...", *logs[total - tail : total]]
        else:
            out["hint"] = f"Response exceeded {budget} chars ({ENV_VAR}): log lines longer than {_MAX_LOG_LINE} chars were shortened."
            out["logs"] = logs
        return out

    kept = _largest_fitting(0, total, lambda n: serialized_size(build(n)) <= budget)
    return build(max(kept, 0))


# ── public entry point ─────────────────────────────────────────────────


def fit_to_budget(result: Any, *, max_chars: int | None = None, hint: str | None = None, keep: Literal["head", "tail"] = "head") -> Any:
    """Return ``result`` if it fits the budget, else a shortened copy that does.

    Parameters
    ----------
    result:
        Any tool result (JSON-serialisable data).  It is never modified.
    max_chars:
        Budget in characters; ``None`` reads ``ARCANE_MCP_MAX_RESPONSE_CHARS``.
        ``0`` (or negative) disables the budget; 1..:data:`MIN_BUDGET` is
        raised to :data:`MIN_BUDGET`.
    hint:
        Extra sentence appended to the hint of a truncated *list* result — the
        place for a list tool to name its filters ("Filters: search, status.").
    keep:
        Which end of a *list* result survives: ``"head"`` (default) drops items
        from the end, ``"tail"`` from the start — for lists whose newest
        entries come last (the audit log).

    A shortened result is always a dict with ``"truncated": true`` and a
    ``"hint"``; a top-level list becomes ``{"items": [...]}`` and any other
    non-dict value ``{"result": ...}``.  The serialised size of the returned
    value is at most the (effective) budget.
    """
    budget = max_response_chars() if max_chars is None else _effective(max_chars)
    if budget == 0:
        return result
    try:
        if serialized_size(result) <= budget:
            return result
        data = pydantic_core.to_jsonable_python(result, fallback=str)
    except Exception:  # not serialisable at all: FastMCP reports that better than we can
        return result

    work: dict[str, Any]
    if isinstance(data, dict):
        work = {str(key): value for key, value in data.items()}
    elif isinstance(data, list):
        work = {"items": data}
    else:
        work = {"result": data}
    work["truncated"] = True

    list_key = next((key for key in LIST_KEYS if isinstance(work.get(key), list)), None)
    if list_key is not None:
        work = _fit_list(work, list_key, budget, hint, keep)
    if isinstance(work.get("logs"), list) and serialized_size(work) > budget:
        work = _fit_logs(work, budget)
    if "error" in work and serialized_size(work) > budget:
        work = _fit_error(work, budget)

    if serialized_size(work) > budget:
        work.setdefault(
            "hint",
            f"Response exceeded {budget} chars ({ENV_VAR}): the largest fields were shortened (see truncated_fields). "
            "Ask for a narrower view if you need the full content.",
        )
        work = _shrink_generic(work, budget)
    if serialized_size(work) > budget:
        work = _last_resort(work, budget)
    return work


def fit_error_text(text: str, limit: int | None = None) -> str:
    """Bound the text of an MCP error: at most ``limit`` characters and at most the response budget.

    An error is text only, so it cannot carry a ``truncated`` flag; the cut is
    marked inside the text (head and tail are kept).
    """
    budget = max_response_chars()
    bound = min(value for value in (limit, budget if budget > 0 else None, len(text)) if value is not None)
    if len(text) <= bound:
        return text
    marker_room = len(f"...[{len(text)} chars truncated]...")
    return _shorten(text, max(bound - marker_room, 0))[:bound]


# ── FastMCP middleware (covers tools without @handle_api_errors) ───────


def limit_tool_result(result: Any) -> Any:
    """Apply the budget to a finished FastMCP ``ToolResult`` (single JSON text block)."""
    budget = max_response_chars()
    if budget == 0 or not isinstance(result, ToolResult):
        return result
    if len(result.content) != 1 or not isinstance(result.content[0], mt.TextContent):
        return result
    text = result.content[0].text
    if len(text) <= budget:
        return result
    payload: Any
    try:
        payload = json.loads(text)
    except ValueError:
        payload = text
    fitted = fit_to_budget(payload, max_chars=budget)
    logger.info("Tool result of %d chars shortened to fit %d", len(text), budget)
    return ToolResult(
        content=[mt.TextContent(type="text", text=serialize(fitted))],
        structured_content=fitted if result.structured_content is not None and isinstance(fitted, dict) else None,
        meta=result.meta,
    )


#: Most argument errors one error text spells out.
_MAX_ARGUMENT_ERRORS = 5
_ARGUMENT_HINT = "Nothing was sent. Check the tool's parameters and call again with corrected arguments."


def argument_errors(errors: Any) -> list[str]:
    """``["name: Missing required argument", ...]`` from pydantic's error list — locations and messages, never the input.

    Pydantic attaches the offending ``input`` to every error; for a missing
    or unknown argument that is the *whole* argument dict, passwords included.
    """
    lines: list[str] = []
    for error in errors if isinstance(errors, (list, tuple)) else []:
        if not isinstance(error, dict):
            continue
        where = ".".join(str(part) for part in error.get("loc") or ()) or "arguments"
        lines.append(f"{where}: {str(error.get('msg') or error.get('type') or 'invalid')[:160]}")
    return lines


class _NoArgumentValues(logging.Filter):
    """Keep argument values out of FastMCP's "Invalid arguments for tool" warning.

    FastMCP 3.3.1 (``server/server.py``) logs ``e.errors()`` of a failed
    argument validation, and each error carries the input it was raised for.
    The record is rewritten to locations and messages before any handler
    formats it; nothing else is touched.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (
            isinstance(record.msg, str)
            and record.msg.startswith("Invalid arguments for tool")
            and isinstance(args, tuple)
            and len(args) == 2
        ):
            record.args = (args[0], argument_errors(args[1]))
        return True


class ResponseBudgetMiddleware(Middleware):
    """Bound what leaves the server for a tool call: the result, the error text, and what an argument error says.

    * a result above ``ARCANE_MCP_MAX_RESPONSE_CHARS`` is shortened;
    * the text of an MCP error is bounded too;
    * arguments that do not fit the tool's schema never reach the tool
      function (and so not ``@tool(mcp)`` either): pydantic's error becomes
      the same kind of short MCP error — ``"<tool> failed: invalid arguments:
      <where>: <what>. Hint: ..."`` — without the values that were passed.
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            result = await call_next(context)
        except PydanticValidationError as exc:
            lines = argument_errors(exc.errors(include_url=False, include_input=False, include_context=False))
            shown = "; ".join(lines[:_MAX_ARGUMENT_ERRORS]) or "the arguments do not fit the tool's parameters"
            more = f" (+{len(lines) - _MAX_ARGUMENT_ERRORS} more)" if len(lines) > _MAX_ARGUMENT_ERRORS else ""
            text = f"{context.message.name} failed: invalid arguments: {shown}{more}. Hint: {_ARGUMENT_HINT}"
            raise ToolError(fit_error_text(text)) from None  # ``from None``: the cause holds the input values
        except ToolError as exc:
            # An MCP error is text; it must not exceed the budget either.
            text = str(exc)
            fitted = fit_error_text(text)
            if fitted == text:
                raise
            raise ToolError(fitted) from exc
        limited: ToolResult = limit_tool_result(result)
        return limited


def install_response_budget(server: FastMCP) -> None:
    """Add :class:`ResponseBudgetMiddleware` to ``server`` (once)."""
    if not any(isinstance(middleware, ResponseBudgetMiddleware) for middleware in server.middleware):
        server.add_middleware(ResponseBudgetMiddleware())
    fastmcp_log = logging.getLogger("fastmcp.server.server")
    if not any(isinstance(existing, _NoArgumentValues) for existing in fastmcp_log.filters):
        fastmcp_log.addFilter(_NoArgumentValues())
