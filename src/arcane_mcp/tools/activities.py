"""Activity and event tools."""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP

from ..client import agent_path, api_path, api_request, handle_api_errors
from ..events import fetch_events
from ..listing import DEFAULT_LIMIT, clip, fetch_list, pick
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


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_activities(
        env_id: str = "0",
        search: str | None = None,
        status: str | None = None,
        activity_type: str | None = None,
        resource_type: str | None = None,
        sort: str | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List background activities (compact: id, type, status, resource, start/end time, error or last message).

        An activity is one long-running operation Arcane ran or is running:
        an image pull, a project deploy/redeploy, an auto-update, a prune.
        Use it to see what is in progress and whether a past operation failed;
        get_activity(id) returns one activity with its full log.

        Default order (no sort): queued/running first, then finished ones
        newest first.

        Filters (all optional, combined with AND, applied by Arcane):
        - status: queued, running, success, failed or cancelled;
          comma-separated for several. "running,queued" = what is in progress,
          "failed" = what went wrong.
        - activity_type: exact type, comma-separated for several, e.g.
          project_redeploy, project_pull, project_deploy, image_pull,
          auto_update, container_restart, system_prune, vulnerability_scan.
        - resource_type: project, container, image, ... (comma-separated).
        - search: substring of the type, resource name, last message or error.
          Use it to find the activities of one project or container by name.
        - sort / order: column (startedAt, endedAt, durationMs, status, type,
          resourceType, resourceName) and asc/desc.

        Paging: returns at most `limit` items (default 50) starting at `start`,
        with total, returned, has_more (and next_start when there is more).
        An item carries its error, or else its last progress message, cut to
        200 characters; detail=True returns the full records (metadata,
        startedBy, both texts untruncated).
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
    async def get_activity(activity_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get a specific background activity."""
        return await api_request("GET", agent_path(env_id, "activities", activity_id), agent_token=agent_token)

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
        search: str | None = None,
        severity: str | None = None,
        event_type: str | None = None,
        since: str | None = None,
        sort: str | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List Arcane's event log across all environments, newest first (compact: id, timestamp, type, severity, resource, title).

        Events are the audit trail: container start/stop/die, image pulls,
        project deploys and errors, prunes, auto-updates, logins. For the
        events of one environment use get_environment_events; for the progress
        and log of a running operation use list_activities.

        Filters (all optional, combined with AND):
        - severity: info, warning, error or success; comma-separated for
          several. "error,warning" = what went wrong.
        - event_type: an exact dotted type (container.die, project.deploy,
          image.pull, system.prune, user.login) or a category prefix without a
          dot (container, project, image, volume, system, user);
          comma-separated values are OR-ed.
        - search: substring of the title, description, resource name or user
          name. Use it to find the events of one container or project by name.
        - since: ISO 8601 timestamp (2026-12-14T08:00:00Z; no offset = UTC).
          Only events at or after it are returned. Arcane has no such filter:
          this server reads the list newest first and stops at the first older
          event, so it works only with the default order, and total is null.
        - sort / order: column (timestamp, type, severity, title, resourceType,
          resourceName, username) and asc/desc. Default: timestamp, desc.

        Paging: returns at most `limit` items (default 50) starting at `start`,
        with total, returned, has_more (and next_start when there is more).
        Descriptions are cut to 200 characters; detail=True returns the full
        records (metadata, user, untruncated description).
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
        environment_id: str,
        search: str | None = None,
        severity: str | None = None,
        event_type: str | None = None,
        since: str | None = None,
        sort: str | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List the event log of one environment, newest first (compact: id, timestamp, type, severity, resource, title).

        Same as list_events, limited to the environment `environment_id`
        ("0" is the local one; list_environments shows the ids).

        Filters (all optional, combined with AND):
        - severity: info, warning, error or success; comma-separated for
          several. "error,warning" = what went wrong.
        - event_type: an exact dotted type (container.die, project.deploy,
          image.pull) or a category prefix without a dot (container, project,
          image, volume, system, user); comma-separated values are OR-ed.
        - search: substring of the title, description, resource name or user
          name.
        - since: ISO 8601 timestamp (2026-12-14T08:00:00Z; no offset = UTC).
          Only events at or after it are returned. Applied by this server, not
          by Arcane: it reads newest first and stops at the first older event,
          so it works only with the default order, and total is null.
        - sort / order: column (timestamp, type, severity, title, resourceType,
          resourceName, username) and asc/desc. Default: timestamp, desc.

        Paging: returns at most `limit` items (default 50) starting at `start`,
        with total, returned, has_more (and next_start when there is more).
        detail=True returns the full records.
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
