"""Event lists: compact items and the client-side ``since`` window.

Arcane v3.1.1 has no ``since`` / time-range parameter on any event endpoint
(``docs/api-notes.md`` §5.6).  "Events since T" is therefore done here: the
list is requested newest first (``sort=timestamp&order=desc``), read in pages,
and reading stops at the first event older than T.  Nothing older than T is
downloaded beyond the page that contains the boundary.

Also note the server's default order: without ``sort`` the event query is
ordered by ``id`` only (``backend/pkg/pagination/reflect.go``,
``PaginateAndSortDB``), which is not chronological.  :func:`fetch_events`
therefore always asks for ``sort=timestamp&order=desc`` unless the caller
names another sort column.

This lives outside ``tools/`` because parsing timestamps needs ``try`` blocks,
which tool modules do not contain (``tests/test_tool_module_hygiene.py``).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from .budget import fit_to_budget
from .client import ToolResultError
from .listing import MAX_LIMIT, PAGE_SIZE, clip, fetch_list, pick

EVENT_FILTERS_HINT = "Filters: severity, event_type, search, since."
#: Length the free-text fields of a compact event are cut to.
MESSAGE_LENGTH = 160
TITLE_LENGTH = 120
SINCE_SORT = "timestamp"
SINCE_ORDER = "desc"


def event_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact event: what happened, when, how bad, and to which resource."""
    out = pick(item, "id", "timestamp", "type", "severity", "resourceType", "resourceName")
    if "resourceName" not in out:
        out.update(pick(item, "resourceId"))
    out.update(pick(item, "environmentId"))
    if item.get("title"):
        out["title"] = clip(item["title"], TITLE_LENGTH)
    description = item.get("description")
    # Many events repeat the title as the description; say it once.
    if isinstance(description, str) and description and description != item.get("title"):
        out["description"] = clip(description, MESSAGE_LENGTH)
    return out


def parse_timestamp(value: Any) -> datetime | None:
    """An ISO 8601 / RFC 3339 timestamp as an aware datetime, or ``None`` if it is not one.

    A value without a UTC offset is taken as UTC.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def parse_since(value: str) -> datetime:
    """The ``since`` argument as an aware datetime; a clear error result if it is not a timestamp."""
    parsed = parse_timestamp(value)
    if parsed is None:
        raise ToolResultError(
            {
                "error": f"since must be an ISO 8601 timestamp, got {value!r}.",
                "hint": "Examples: 2026-12-14T08:00:00Z, 2026-12-14T09:00:00+01:00, 2026-12-14 (midnight UTC). No offset means UTC.",
            }
        )
    return parsed


async def fetch_events(
    path: str,
    *,
    search: str | None = None,
    severity: str | None = None,
    event_type: str | None = None,
    since: str | None = None,
    sort: str | None = None,
    order: str | None = None,
    limit: int,
    start: int = 0,
    detail: bool = False,
    agent_token: str | None = None,
) -> dict[str, Any]:
    """Fetch one window of an event collection (``/events`` or ``/events/agent/{id}``).

    Without ``sort`` the request is ``sort=timestamp`` and ``order`` defaults to
    ``desc`` (newest first).  With ``since`` only that order is possible, so any
    other ``sort`` / ``order`` is refused before a request is sent.
    """
    if sort is None:
        sort = SINCE_SORT
        order = order or SINCE_ORDER
    params = {"search": search, "severity": severity, "type": event_type, "sort": sort, "order": order}

    if since is None:
        return await fetch_list(
            path,
            params=params,
            limit=limit,
            start=start,
            compact=event_summary,
            detail=detail,
            include_total=True,
            filters_hint=EVENT_FILTERS_HINT,
            agent_token=agent_token,
        )

    cutoff = parse_since(since)
    if sort != SINCE_SORT or order != SINCE_ORDER:
        raise ToolResultError(
            {
                "error": "since needs the newest-first order: leave sort and order unset (or sort='timestamp', order='desc').",
                "hint": "since is applied by this server, which stops reading at the first event older than it.",
            }
        )

    wanted = min(limit, MAX_LIMIT) if limit >= 1 else limit  # fetch_list rejects limit < 1
    kept: list[Any] = []
    offset = start
    has_more = False
    while True:
        page = await fetch_list(
            path,
            params=params,
            limit=min(PAGE_SIZE, wanted - len(kept)),
            start=offset,
            detail=True,
            apply_budget=False,
            agent_token=agent_token,
        )
        rows = page["items"]
        reached_cutoff = False
        for row in rows:
            stamp = parse_timestamp(row.get("timestamp")) if isinstance(row, Mapping) else None
            if stamp is not None and stamp < cutoff:
                reached_cutoff = True
                break
            kept.append(row)  # an event without a readable timestamp is kept, not hidden
        offset += len(rows)
        has_more = bool(page["has_more"]) and not reached_cutoff
        if not has_more or len(kept) >= wanted:
            break

    items = kept if detail else [event_summary(row) if isinstance(row, dict) else row for row in kept]
    result: dict[str, Any] = {
        # Arcane's total counts every event matching the server-side filters,
        # not those since the cutoff, so it is not reported.
        "total": None,
        "returned": len(items),
        "start": start,
        "limit": wanted,
        "has_more": has_more,
    }
    if has_more:
        result["next_start"] = start + len(items)
    result["since"] = cutoff.isoformat()
    result["items"] = items
    fitted: dict[str, Any] = fit_to_budget(result, hint=EVENT_FILTERS_HINT)
    return fitted
