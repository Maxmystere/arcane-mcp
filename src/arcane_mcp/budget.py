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
  and list fields shortened, largest first, and names them in
  ``"truncated_fields"``.

The size that is measured is the size of the JSON text FastMCP puts into the
tool result's text content block (``pydantic_core.to_json``, compact
separators, non-ASCII characters unescaped), counted in characters.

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
from typing import Any

import mcp.types as mt
import pydantic_core
from fastmcp import FastMCP
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult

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
_MAX_SHRINK_ROUNDS = 2000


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


def _candidates(node: Any, path: str, found: list[tuple[int, str, Any, Any]], parent: Any = None, key: Any = None) -> None:
    """Collect ``(size, path, parent, key)`` for every string/list that can still be shortened."""
    if isinstance(node, str):
        if len(node) > _MIN_STRING and parent is not None:
            found.append((len(node) + 2, path, parent, key))
    elif isinstance(node, dict):
        for child_key, child in node.items():
            if path == "" and child_key in _PROTECTED:
                continue
            _candidates(child, f"{path}.{child_key}" if path else str(child_key), found, node, child_key)
    elif isinstance(node, list):
        if len(node) >= 2 and parent is not None:
            found.append((_approx_size(node), path, parent, key))
        for index, child in enumerate(node):
            _candidates(child, f"{path}[{index}]", found, node, index)


#: Top-level keys the generic shrinker never touches (they are the notice itself).
_PROTECTED = frozenset({"hint", "truncated", "truncated_fields", "status_code"})


def _note_field(work: dict[str, Any], path: str) -> None:
    fields: list[str] = work.setdefault("truncated_fields", [])
    if path not in fields and len(fields) < _MAX_TRUNCATED_FIELDS:
        fields.append(path)


def _shrink_generic(work: dict[str, Any], budget: int) -> dict[str, Any]:
    """Shorten the largest string / list fields, largest first, until ``work`` fits.

    Deterministic: the same input and budget always give the same output (ties
    are broken by field path).  Returns ``work`` (modified in place); it may
    still be too large when nothing is left to shorten.
    """
    for _ in range(_MAX_SHRINK_ROUNDS):
        excess = serialized_size(work) - budget
        if excess <= 0:
            break
        found: list[tuple[int, str, Any, Any]] = []
        _candidates(work, "", found)
        if not found:
            break
        _, path, parent, key = min(found, key=lambda entry: (-entry[0], entry[1]))
        value = parent[key]
        _note_field(work, path)
        if isinstance(value, str):
            # Cutting N characters removes at least N serialised characters
            # (escapes only make the serialised form longer), so one cut is
            # enough when the string alone can absorb the excess.
            room = len(value) - excess - 48
            keep = room if room >= _KEEP_STRING else max(_KEEP_STRING, len(value) // 4)
            parent[key] = _shorten(value, min(keep, len(value) - 34))
        else:
            removed = 0
            keep_items = len(value)
            while keep_items > 1 and removed < excess:
                keep_items -= 1
                removed += _approx_size(value[keep_items]) + 1
            del value[keep_items:]
    return work


def _last_resort(work: dict[str, Any], budget: int) -> dict[str, Any]:
    """A result that always fits: the notice plus as much of the serialised text as there is room for."""
    out: dict[str, Any] = {}
    if "error" in work:
        out["error"] = _shorten(str(work["error"]), 120)
    if isinstance(work.get("status_code"), int):
        out["status_code"] = work["status_code"]
    out["truncated"] = True
    out["hint"] = f"Response exceeded {budget} chars and could not be shortened field by field; 'preview' is the start of it."
    text = serialize({key: value for key, value in work.items() if key not in ("truncated", "hint", "truncated_fields")})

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


def _fit_list(work: dict[str, Any], key: str, budget: int, hint: str | None) -> dict[str, Any]:
    """Drop items from the end of ``work[key]`` until the result fits."""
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
            else:
                message += " Narrow the request (filters or a lower limit) to see the rest."
        if hint:
            message += f" {hint}"
        out["hint"] = message
        out[key] = items[:count]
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
    # The item cannot be shortened enough (many small fields).  An empty list
    # that still says where the caller stands beats a preview of raw JSON.
    out = build(0)
    out["hint"] = (
        f"Response exceeded {budget} chars ({ENV_VAR}): the first of {fetched} items alone is larger than the budget, so none is shown. "
        "Use detail=False, or fetch that one item with its get/inspect tool."
    )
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


def fit_to_budget(result: Any, *, max_chars: int | None = None, hint: str | None = None) -> Any:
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
        work = _fit_list(work, list_key, budget, hint)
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


class ResponseBudgetMiddleware(Middleware):
    """Shorten every tool result that exceeds ``ARCANE_MCP_MAX_RESPONSE_CHARS``."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        result = await call_next(context)
        limited: ToolResult = limit_tool_result(result)
        return limited


def install_response_budget(server: FastMCP) -> None:
    """Add :class:`ResponseBudgetMiddleware` to ``server`` (once)."""
    if not any(isinstance(middleware, ResponseBudgetMiddleware) for middleware in server.middleware):
        server.add_middleware(ResponseBudgetMiddleware())
