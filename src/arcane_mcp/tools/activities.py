"""Activity and event tools."""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_path, api_request, handle_api_errors
from ..events import fetch_events
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested, pick
from ..safety import propose_operation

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
    @mcp.tool()
    @handle_api_errors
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

    @mcp.tool()
    @handle_api_errors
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

    @mcp.tool()
    @handle_api_errors
    async def cancel_activity(activity_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Cancel a running background activity."""
        return await api_request(
            "POST",
            agent_path(env_id, "activities", activity_id),
            params={"action": "cancel"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def clear_activity_history(env_id: str = "0", agent_token: str | None = None, dry_run: bool = True) -> Any:
        """Clear activity history for an environment. Requires confirmation via confirmation_token."""
        if dry_run:
            return {
                "warning": "Dry-run: would clear activity history. Set dry_run=False and call confirm_operation(token=...) to proceed.",
                "target": env_id,
                "action": "clear_activity_history",
            }
        return await propose_operation(
            action="clear_activity_history",
            target=env_id,
            endpoint=agent_path(env_id, "activities", "history"),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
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

    @mcp.tool()
    @handle_api_errors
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

    @mcp.tool()
    @handle_api_errors
    async def delete_event(event_id: str, agent_token: str | None = None) -> Any:
        """Delete a system event. Requires confirmation via confirmation_token."""
        return await propose_operation(
            action="delete_event",
            target=event_id,
            endpoint=api_path("events", event_id),
            method="DELETE",
            env_id=None,
            agent_token=agent_token,
        )
