"""Shared machinery for list tools: bounded paging, one result shape, compact items.

Every list tool calls :func:`fetch_list` and returns its result unchanged::

    {
        "total": 37,          # filtered total, or None when the API does not say
        "returned": 37,       # len(items)
        "start": 0,           # offset of the first item
        "limit": 50,          # what the caller asked for
        "has_more": False,    # True -> call again with start=next_start, or narrow
        "next_start": 50,     # only when has_more
        "items": [...],       # compact items unless detail=True
    }

Why not hand Arcane's envelope through: the old tools merged *every* page of
full records (``list_projects`` 86 KB, ``list_activities`` 700 KB).  A list tool
now fetches only as many items as were asked for, projects each onto the few
fields an agent needs to pick one and act on it, and always says whether there
is more.

API quirks handled here (``docs/api-notes.md`` §2.1):

* paging is offset based (``start`` / ``limit``); pages are at most 100 items
  because Arcane clamps ``limit`` to 100 for its in-memory filters (projects
  ``updates`` / ``label``);
* endpoints with ``includeTotal`` (events, activities, volume backups) report
  ``totalItems = -1`` unless asked — pass ``include_total=True``; without a
  usable total, ``total`` is ``None`` and ``has_more`` comes from
  ``hasNextPage``;
* endpoints that are not paginated at all (webhooks, updater history) —
  pass ``paginated=False`` and the window is cut client-side.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import Field

from .audit import mask_secrets
from .budget import fit_to_budget
from .client import api_request

#: Largest page requested from Arcane.
PAGE_SIZE = 100
#: Default for every list tool's ``limit`` argument.
DEFAULT_LIMIT = 50
#: Upper bound for ``limit``; larger values are clamped (the response budget
#: would cut the result long before this anyway).
MAX_LIMIT = 1000
#: Length of a shortened Docker ID (what ``docker ps`` shows).
SHORT_ID_LENGTH = 12

Projector = Callable[[dict[str, Any]], dict[str, Any]]

# ── parameter types shared by every list tool ──────────────────────────
#
# The description of a tool and of each parameter is sent to the model with
# every request (a small local model reads all of it every turn), so the tool
# docstring stays at one or two sentences and the per-parameter guidance lives
# here, in the JSON schema's ``description`` (FastMCP 3.3.1 copies a pydantic
# ``Field(description=...)`` there; ``tests/test_list_tools.py`` checks it).
# No ``ge=`` / ``le=`` constraints: an out-of-range value must come back as an
# ``{"error": ...}`` result, not as a validation exception.

Limit = Annotated[int, Field(description="Max items to return.")]
Start = Annotated[int, Field(description="Offset of the first item; page with next_start.")]
Detail = Annotated[bool, Field(description="true: full records instead of compact items (much larger).")]
Order = Annotated[Literal["asc", "desc"] | None, Field(description="Sort direction.")]


# ── compact projection helpers ─────────────────────────────────────────


def short_id(value: Any, length: int = SHORT_ID_LENGTH) -> Any:
    """Shorten a Docker container/image ID to its first 12 hex characters.

    ``sha256:4f9a...`` -> ``4f9a...`` (12 chars): the algorithm prefix is
    dropped because a truncated ``sha256:<prefix>`` is not a valid reference,
    while a bare hex prefix is what the Docker daemon resolves.  Arcane passes
    container and image IDs straight to the Docker client
    (``ContainerInspect`` / ``ImageInspect`` / ``ImageRemove`` with the path
    value; ``backend/internal/container/service.go``, ``image/service.go``), so
    a unique prefix works for follow-up calls exactly as it does for
    ``docker inspect``.

    Only for Docker IDs.  **Never** shorten Arcane's own IDs (project,
    activity, event, webhook, registry UUIDs): those are looked up by exact
    match in Arcane's database.  Anything that is not a long hex ID is
    returned unchanged (volume names, UUIDs, ``None``).
    """
    if not isinstance(value, str):
        return value
    digest = value.removeprefix("sha256:")
    if len(digest) > length and all(char in "0123456789abcdef" for char in digest.lower()):
        return digest[:length]
    return value


def clip(value: Any, length: int = 200) -> Any:
    """Cut a long message to ``length`` characters (plus ``...``); other values pass through."""
    if isinstance(value, str) and len(value) > length:
        return value[:length] + "..."
    return value


def pick(item: Mapping[str, Any], *fields: str) -> dict[str, Any]:
    """Copy the named fields that are present and not ``None``/empty-string.

    Missing keys are skipped, never an error: a compact projector must
    tolerate records from other Arcane versions.
    """
    out: dict[str, Any] = {}
    for field in fields:
        value = item.get(field)
        if value is not None and value != "":
            out[field] = value
    return out


def pick_docker(item: Mapping[str, Any], *fields: str) -> dict[str, Any]:
    """:func:`pick` for a Docker record: its ``id`` first, shortened (:func:`short_id`), then ``fields``."""
    out = pick(item, "id", *fields)
    if "id" in out:
        out["id"] = short_id(out["id"])
    return out


def nested(item: Any, *path: str) -> Any:
    """``item[path[0]][path[1]]...`` or ``None`` as soon as a level is missing or not a dict."""
    current = item
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def data_record(body: Any) -> dict[str, Any]:
    """The object inside Arcane's ``{success, data}`` envelope (or the body itself); ``{}`` for anything else."""
    record = body.get("data", body) if isinstance(body, dict) else None
    return record if isinstance(record, dict) else {}


def data_rows(body: Any) -> list[Any]:
    """The list inside Arcane's envelope (or the body itself); ``[]`` for anything else."""
    rows = body.get("data") if isinstance(body, Mapping) else body
    return list(rows) if isinstance(rows, list) else []


def labels_to_dict(labels: str | Mapping[str, str] | None) -> dict[str, str] | None:
    """The ``{key: value}`` map Arcane's create bodies expect, from a map or from ``"a=1,b=2"``.

    ``None`` when there is nothing to send.  A pair without ``=`` is a label
    with an empty value (Docker allows that); a pair without a key is refused.
    """
    if not labels:
        return None
    if isinstance(labels, str):
        pairs = [pair.partition("=")[::2] for pair in labels.split(",") if pair.strip()]
    else:
        pairs = [(str(key), str(value)) for key, value in labels.items()]
    parsed: dict[str, str] = {}
    for key, value in pairs:
        if not key.strip():
            raise ValueError(f'Label without a name: "={clip(value, 40)}". Write labels as key=value.')
        parsed[key.strip()] = value.strip() if isinstance(labels, str) else value
    return parsed or None


def split_command(command: str) -> list[str]:
    """``'sh -c "echo hi"'`` -> ``["sh", "-c", "echo hi"]``: Arcane takes a command as a list of arguments."""
    try:
        return shlex.split(command)
    except ValueError as exc:  # an unbalanced quote
        raise ValueError(f"command cannot be split into arguments ({exc}); nothing was sent. Close every quote.") from exc


def clean_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Drop ``None`` values; turn booleans into ``"true"`` / ``"false"``.

    A filter the caller did not set must not reach the query string, and
    Arcane's string-typed boolean filters (``inUse``, ``standalone``) want the
    lower-case words.
    """
    out: dict[str, Any] = {}
    for name, value in (params or {}).items():
        if value is None:
            continue
        out[name] = ("true" if value else "false") if isinstance(value, bool) else value
    return out


# ── the list helper ────────────────────────────────────────────────────


async def fetch_list(
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    limit: int = DEFAULT_LIMIT,
    start: int = 0,
    compact: Projector | None = None,
    detail: bool = False,
    include_total: bool = False,
    paginated: bool = True,
    total_exact: bool = True,
    extra_keys: Sequence[str] = (),
    extra: Mapping[str, Any] | None = None,
    filters_hint: str | None = None,
    apply_budget: bool = True,
) -> dict[str, Any]:
    """Fetch up to ``limit`` items of a collection, starting at offset ``start``.

    Parameters
    ----------
    path:
        Collection path from ``agent_path()`` / ``api_path()``.
    params:
        Server-side filters, **API names** (``{"search": search, "inUse":
        in_use}``).  ``None`` values are not sent.  Do not put ``start`` /
        ``limit`` / ``includeTotal`` here.
    limit, start:
        The tool's ``limit`` (max items to return, ``1..MAX_LIMIT``) and
        ``start`` (offset) arguments, passed through.
    compact:
        Projector ``full record -> compact dict`` used unless ``detail``.  It
        must tolerate missing keys (use :func:`pick` / :func:`nested`).
    detail:
        The tool's ``detail`` argument: ``True`` returns the records as Arcane
        sent them (``@tool(mcp)`` replaces secret-looking values in whatever
        a tool returns).
    include_total:
        Send ``includeTotal=true`` with the first page — only for endpoints
        whose spec has that parameter (events, activities, volume backups);
        without it they report ``totalItems = -1``.
    paginated:
        ``False`` for endpoints that return the whole list and take no
        ``start`` (webhooks, updater history): one request with ``params``
        as given, window cut client-side.
    total_exact:
        Only with ``paginated=False``: ``False`` when ``params`` capped the
        list server-side (updater history ``limit``), so its length is not the
        total; ``total`` is then ``None``.
    extra_keys:
        Envelope keys to copy into the result when present (``"counts"``,
        ``"warnings"``).
    extra:
        Keys of your own to put into the result before ``items`` (a ``note``,
        the scan status of an image) — so they are part of what the budget
        measures and the truncation hint still names the filters.
    filters_hint:
        Sentence appended to the hint when the response budget cuts the list,
        naming the tool's filters: ``"Filters: search, status, updates."``
    apply_budget:
        ``False`` only when the caller post-processes the items itself (a
        client-side filter over full records) — the tool's final result is
        still limited by ``@handle_api_errors``.

    Returns the dict described in the module docstring, already passed through
    :func:`arcane_mcp.budget.fit_to_budget` (which may add ``truncated`` /
    ``hint`` and lower ``returned``).

    Raises ``ValueError`` for ``limit < 1`` or ``start < 0`` and whatever
    :func:`arcane_mcp.client.api_request` raises; ``@handle_api_errors`` turns
    both into an ``{"error": ...}`` result.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be an integer >= 1, got {limit!r}.")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise ValueError(f"start must be an integer >= 0, got {start!r}.")
    limit = min(limit, MAX_LIMIT)
    query = clean_params(params)

    items: list[Any] = []
    total: int | None = None
    has_more = False
    extras: dict[str, Any] = {}

    if not paginated:
        body = await api_request("GET", path, params=query or None)
        rows = data_rows(body)
        items = rows[start : start + limit]
        total = len(rows) if total_exact else None
        has_more = len(rows) > start + limit
        extras = {key: body[key] for key in extra_keys if isinstance(body, Mapping) and key in body}
    else:
        offset = start
        first = True
        while len(items) < limit:
            page_query: dict[str, Any] = {**query, "start": offset, "limit": min(PAGE_SIZE, limit - len(items))}
            if include_total and first:
                page_query["includeTotal"] = "true"
            body = await api_request("GET", path, params=page_query)
            rows = data_rows(body)
            pagination = body.get("pagination") if isinstance(body, Mapping) else None
            pagination = pagination if isinstance(pagination, Mapping) else {}
            if first:
                extras = {key: body[key] for key in extra_keys if isinstance(body, Mapping) and key in body}
                first = False
            reported = pagination.get("totalItems")
            if total is None and isinstance(reported, int) and not isinstance(reported, bool) and reported >= 0:
                total = reported
            room = limit - len(items)
            items.extend(rows[:room])
            offset += len(rows)
            next_page = pagination.get("hasNextPage")
            if len(rows) > room:
                has_more = True  # the server ignored `limit`; there is more than we kept
            elif isinstance(next_page, bool):
                has_more = next_page
            elif total is not None:
                has_more = offset < total
            else:
                has_more = False
            if not rows:
                has_more = False  # an empty page ends the list whatever the envelope claims
            if not has_more:
                break

    if not detail and compact is not None:
        items = [compact(item) if isinstance(item, dict) else item for item in items]
    elif detail:
        # Full records: mask here, before the budget is applied, so that the page that was cut to
        # fit still fits (``@tool(mcp)`` masks every result anyway, but after the list was sized).
        items, _ = mask_secrets(items)

    result: dict[str, Any] = {
        "total": total,
        "returned": len(items),
        "start": start,
        "limit": limit,
        "has_more": has_more,
    }
    if has_more:
        result["next_start"] = start + len(items)
    result.update(extras)
    result.update(extra or {})
    result["items"] = items
    if not apply_budget:
        return result
    fitted: dict[str, Any] = fit_to_budget(result, hint=filters_hint)
    return fitted
