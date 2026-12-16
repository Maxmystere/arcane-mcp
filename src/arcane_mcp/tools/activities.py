"""Activity and event tools.

``DELETE .../activities/history`` deletes the *finished* activities of the
environment — status success, failed or cancelled — with their log messages;
queued and running ones stay (``DeleteHistory`` in
``backend/internal/activity/service.go:902-923``; for a remote environment the
manager's own records and the agent's are both cleared,
``handler.go:181-195``).  It answers ``{"deleted": <count>}``.  The dry run
counts the same statuses through the list endpoint.

``DELETE /api/events/{eventId}`` removes one event-log record; the API has no
route to read a single event, so there is nothing to preview.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_path, api_request
from ..events import fetch_events
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick
from ..safety import preview_wanted, propose_operation, tool

_ACTIVITY_FILTERS_HINT = "Filters: status, activity_type, resource_type, search."


def _activity_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact activity: what ran, on which resource, how it ended."""
    out = pick(item, "id", "type", "status", "resourceType", "resourceName")
    if "resourceName" not in out:
        out.update(pick(item, "resourceId"))
    out.update(pick(item, "startedAt", "endedAt"))
    if item.get("status") in ("queued", "running"):
        out.update(pick(item, "progress", "step"))
    # One message per item: the error of a failed activity says more than its last progress line.
    for field in ("error", "latestMessage"):
        text = item.get(field)
        if isinstance(text, str) and text:
            out[field] = clip(text, 200)
            break
    return out


#: Most messages ``GET /activities/{activityId}`` returns (``defaultActivityMessages`` in
#: ``backend/internal/activity/service.go``; a larger ``limit`` is lowered to it).
MAX_ACTIVITY_MESSAGES = 500
_MESSAGE_LENGTH = 200

#: The statuses ``DELETE .../activities/history`` deletes (``terminalActivityStatuses``).
FINISHED_STATUSES = ("success", "failed", "cancelled")


async def _finished_count(env_id: str, agent_token: str | None) -> int | None:
    """How many activities a history clear would delete right now (one GET); ``None`` when Arcane reports no total."""
    found = await fetch_list(
        agent_path(env_id, "activities"),
        params={"status": ",".join(FINISHED_STATUSES)},
        limit=1,
        detail=True,
        include_total=True,
        apply_budget=False,
        agent_token=agent_token,
    )
    total = found["total"]
    return total if isinstance(total, int) else None


def _activity_overview(item: dict[str, Any]) -> dict[str, Any]:
    """One activity for ``get_activity``: the list item plus duration, progress and both texts."""
    out = pick(item, "id", "type", "status", "resourceType", "resourceName", "resourceId", "startedAt", "endedAt", "durationMs")
    out.update(pick(item, "progress", "step"))
    if item.get("latestMessage"):
        out["latestMessage"] = clip(item["latestMessage"], 300)
    if item.get("error"):
        out["error"] = clip(item["error"], 1000)
    return out


def _message_line(message: Any) -> Any:
    """``"<time> <level> <text>"`` for one ``ActivityMessage``; long texts are cut."""
    if not isinstance(message, dict):
        return message
    parts = [str(message[key]) for key in ("createdAt", "level") if message.get(key)]
    parts.append(str(clip(message.get("message") or "", _MESSAGE_LENGTH)))
    return " ".join(parts)


# Event filters, shared by list_events and get_environment_events.
EventSearch = Annotated[str | None, Field(description="Substring of the title, description, resource or user name.")]
EventSeverity = Annotated[str | None, Field(description='info, warning, error or success; comma-separated, e.g. "error,warning".')]
EventType = Annotated[
    str | None,
    Field(description="Exact type (container.die, project.deploy, image.pull) or a category (container, project, image); comma-separated."),
]
EventSince = Annotated[
    str | None, Field(description="ISO 8601 time, e.g. 2026-12-14T08:00:00Z: only events at or after it. Needs the default order.")
]
EventSort = Annotated[
    str | None, Field(description="timestamp (default, newest first), type, severity, title, resourceType, resourceName or username.")
]


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def list_activities(
        env_id: str = "0",
        status: Annotated[
            str | None, Field(description='queued, running, success, failed or cancelled; comma-separated, e.g. "running,queued".')
        ] = None,
        activity_type: Annotated[
            str | None,
            Field(description="Exact type, e.g. project_redeploy, project_pull, image_pull, auto_update; comma-separated."),
        ] = None,
        resource_type: Annotated[str | None, Field(description="project, container, image, ...; comma-separated.")] = None,
        search: Annotated[str | None, Field(description="Substring of the type, resource name, last message or error.")] = None,
        sort: Annotated[
            str | None, Field(description="startedAt, endedAt, durationMs, status, type, resourceType or resourceName.")
        ] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List Arcane's long-running operations (pulls, deploys, auto-updates), in progress first, then newest.

        Compact items: id, type, status, resource, times, error or last message; get_activity returns one activity with its log.
        """
        return await fetch_list(
            agent_path(env_id, "activities"),
            params={
                "search": search,
                "status": status,
                "type": activity_type,
                "resourceType": resource_type,
                "sort": sort,
                "order": order,
            },
            limit=limit,
            start=start,
            compact=_activity_summary,
            detail=detail,
            include_total=True,
            filters_hint=_ACTIVITY_FILTERS_HINT,
            agent_token=agent_token,
        )

    @tool(mcp)
    async def get_activity(
        activity_id: str,
        env_id: str = "0",
        tail: Annotated[int, Field(description="How many of the latest log messages to return (max 500).")] = 50,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """Get one activity (status, resource, times, error) with its latest log messages, oldest first."""
        if isinstance(tail, bool) or not isinstance(tail, int) or tail < 1:
            raise ValueError(f"tail must be an integer >= 1, got {tail!r}.")
        tail = min(tail, MAX_ACTIVITY_MESSAGES)
        # Arcane returns the newest `limit` messages in chronological order.
        body = await api_request("GET", agent_path(env_id, "activities", activity_id), params={"limit": tail}, agent_token=agent_token)
        if detail:
            return body
        data = nested(body, "data")
        data = data if isinstance(data, dict) else {}
        activity = data.get("activity")
        messages = data.get("messages")
        messages = messages if isinstance(messages, list) else []
        result: dict[str, Any] = {"activity": _activity_overview(activity) if isinstance(activity, dict) else {}}
        result["messages_returned"] = len(messages)
        if len(messages) >= tail:
            result["note"] = (
                f"Only the latest {tail} messages are shown; pass a larger tail (max {MAX_ACTIVITY_MESSAGES}) for earlier ones."
            )
        result["messages"] = [_message_line(message) for message in messages]
        return result

    @tool(mcp)
    async def cancel_activity(activity_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Cancel a running background activity."""
        return await api_request(
            "POST",
            agent_path(env_id, "activities", activity_id),
            params={"action": "cancel"},
            agent_token=agent_token,
        )

    @tool(mcp)
    async def clear_activity_history(
        env_id: str = "0",
        agent_token: str | None = None,
        dry_run: Annotated[
            bool, Field(description="true: only count what would be deleted. false: delete (asks for confirmation).")
        ] = True,
    ) -> Any:
        """Delete the finished activities of an environment with their logs; by default a dry run that counts them.

        Queued and running activities stay.
        """
        endpoint = agent_path(env_id, "activities", "history")  # a bad env_id is refused before anything is fetched
        kept = "Queued and running activities stay."
        if dry_run:
            count = await _finished_count(env_id, agent_token)
            return {
                "dry_run": True,
                "action": "clear_activity_history",
                "target": env_id,
                "would_delete": "unknown" if count is None else count,
                "note": f"Finished activities ({', '.join(FINISHED_STATUSES)}) and their log messages would be deleted. {kept}",
                "next_step": "Nothing was deleted. Call again with dry_run=false to clear the history.",
            }
        warning = f"Deletes every finished activity of environment {env_id} with its log messages; this cannot be undone. {kept}"
        extra: dict[str, Any] = {}
        if preview_wanted():  # nobody reads a preview when the call executes at once
            count = await _finished_count(env_id, agent_token)
            if count is not None:
                warning += f" Right now that is {count} activities."
                extra = {"would_delete": count}
        return await propose_operation(
            action="clear_activity_history",
            target=env_id,
            endpoint=endpoint,
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
            warning=warning,
            extra=extra,
        )

    @tool(mcp)
    async def list_events(
        severity: EventSeverity = None,
        event_type: EventType = None,
        search: EventSearch = None,
        since: EventSince = None,
        sort: EventSort = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List Arcane's event log (container start/die, deploys, pulls, errors, logins) for all environments, newest first.

        Compact items: id, timestamp, type, severity, resource, title, description.
        """
        return await fetch_events(
            api_path("events"),
            search=search,
            severity=severity,
            event_type=event_type,
            since=since,
            sort=sort,
            order=order,
            limit=limit,
            start=start,
            detail=detail,
            agent_token=agent_token,
        )

    @tool(mcp)
    async def get_environment_events(
        environment_id: Annotated[str, Field(description='Environment id; "0" is the local host.')],
        severity: EventSeverity = None,
        event_type: EventType = None,
        search: EventSearch = None,
        since: EventSince = None,
        sort: EventSort = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the event log of one environment, newest first.

        Compact items: id, timestamp, type, severity, resource, title, description.
        """
        # v3 renamed the per-environment event route: /api/events/environment/{id}
        # became /api/events/agent/{environmentId}.
        return await fetch_events(
            api_path("events", "agent", environment_id),
            search=search,
            severity=severity,
            event_type=event_type,
            since=since,
            sort=sort,
            order=order,
            limit=limit,
            start=start,
            detail=detail,
            agent_token=agent_token,
        )

    @tool(mcp)
    async def delete_event(
        event_id: Annotated[str, Field(description="Event id from list_events.")],
        agent_token: str | None = None,
    ) -> Any:
        """Delete one record from Arcane's event log for good. Asks for confirmation."""
        return await propose_operation(
            action="delete_event",
            target=event_id,
            endpoint=api_path("events", event_id),
            method="DELETE",
            env_id=None,
            agent_token=agent_token,
            warning=f"Deletes event {clip(event_id, 80)} from Arcane's event log; the record cannot be restored.",
        )
