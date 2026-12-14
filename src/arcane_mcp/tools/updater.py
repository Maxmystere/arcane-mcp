"""Updater management tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, try_api_request
from ..listing import DEFAULT_LIMIT, MAX_LIMIT, clip, fetch_list, pick, short_id
from ..safety import propose_operation

#: ID of the scheduler job that runs the automatic updater
#: (``backend/internal/scheduler/auto_update_job.go``).
AUTO_UPDATE_JOB = "auto-update"

HISTORY_NOTE = (
    "Records identify a container or project by resourceType/resourceId/resourceName; container records have no project "
    'field, and a record id is not an activity id (see list_activities(type="auto_update")).'
)


def _unwrap(body: Any) -> dict[str, Any]:
    """``body["data"]`` when Arcane wrapped the object in its envelope, else ``body``."""
    if not isinstance(body, dict):
        return {}
    inner = body.get("data")
    return inner if isinstance(inner, dict) else body


def _find_job(jobs: Any, job_id: str) -> dict[str, Any] | None:
    """The job with this ``id`` in a ``JobStatus`` list (searching ``children`` too)."""
    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, dict):
            continue
        if job.get("id") == job_id:
            return job
        found = _find_job(job.get("children"), job_id)
        if found is not None:
            return found
    return None


def _job_summary(job: dict[str, Any]) -> dict[str, Any]:
    out = pick(job, "id", "enabled", "schedule", "nextRun", "lastSuccess")
    if job.get("lastError"):
        out["lastError"] = clip(job["lastError"], 300)
    last_run = job.get("lastRun")
    if isinstance(last_run, dict):
        out["lastRun"] = pick(last_run, "status", "trigger", "startedAt", "finishedAt")
    return out


def _history_summary(record: dict[str, Any]) -> dict[str, Any]:
    """Compact ``AutoUpdateRecord``: what was updated, when, and how it went."""
    out = pick(record, "id", "resourceType", "resourceName")
    if record.get("resourceId"):
        # Container IDs are Docker IDs (prefix works); project IDs are UUIDs and stay whole.
        out["resourceId"] = short_id(record["resourceId"])
    out.update(pick(record, "status", "updateAvailable", "updateApplied", "startTime", "endTime"))
    if record.get("error"):
        out["error"] = clip(record["error"], 300)
    if record.get("updateApplied"):
        out.update(pick(record, "oldImageVersions", "newImageVersions"))
    return out


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def run_updater(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Run the updater to apply pending container updates. Requires confirmation via confirmation_token."""
        return await propose_operation(
            action="run_updater",
            target=env_id,
            endpoint=agent_path(env_id, "updater", "run"),
            method="POST",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_updater_status(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the updater status: what is updating right now, plus the auto-update schedule.

        The status itself (updatingContainers, updatingProjects, containerIds,
        projectIds) says what is being updated at this moment. `schedule` adds
        when the automatic updater runs: `cron` (the autoUpdateInterval
        setting) and, from the scheduler, the auto-update job's `enabled`,
        `nextRun`, `lastRun`, `lastSuccess`, `lastError`. If the schedule
        cannot be read, `schedule` is null and `schedule_note` says why.
        """
        status = await api_request("GET", agent_path(env_id, "updater", "status"), agent_token=agent_token)
        result: dict[str, Any] = dict(status) if isinstance(status, dict) else {"data": status}

        schedules, schedules_error = await try_api_request("GET", agent_path(env_id, "jobs", "schedules"), agent_token=agent_token)
        jobs, jobs_error = await try_api_request("GET", agent_path(env_id, "jobs"), agent_token=agent_token)
        schedule: dict[str, Any] = {}
        notes: list[str] = []
        if schedules_error is None:
            cron = _unwrap(schedules).get("autoUpdateInterval")
            if cron:
                schedule["cron"] = cron
        else:
            notes.append(f"Could not read the job schedules: {clip(schedules_error.get('error'), 200)}")
        if jobs_error is None:
            job = _find_job(_unwrap(jobs).get("jobs"), AUTO_UPDATE_JOB)
            if job is None:
                notes.append(f"The scheduler lists no '{AUTO_UPDATE_JOB}' job.")
            else:
                schedule["job"] = _job_summary(job)
                schedule.setdefault("cron", job.get("schedule"))
        else:
            notes.append(f"Could not read the scheduler jobs: {clip(jobs_error.get('error'), 200)}")

        result["schedule"] = schedule or None
        if not schedule:
            notes.insert(0, "The auto-update schedule is not available.")
        else:
            notes.append("The job only applies updates when the environment settings autoUpdate and pollingEnabled are on.")
        result["schedule_note"] = " ".join(notes)
        return result

    @mcp.tool()
    @handle_api_errors
    async def get_updater_history(
        env_id: str = "0",
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """Get past auto-update records, newest first (compact by default).

        Each record is about one container or project: resourceType,
        resourceName, resourceId, status, updateApplied, start/end time, error,
        and the old/new image versions when an update was applied.

        Records carry container IDs/names but NO project field: to learn which
        project a container belongs to, use inspect_container (composeInfo) or
        list_containers. A record's id is not an activity id; the matching
        activities are list_activities(type="auto_update").

        limit: max records (default 50); start: offset; detail=True returns
        the full records.
        """
        result = await fetch_list(
            agent_path(env_id, "updater", "history"),
            # The endpoint is not paginated: it only takes `limit`.  One extra
            # record tells us whether there are more.
            params={"limit": max(start, 0) + min(max(limit, 1), MAX_LIMIT) + 1},
            limit=limit,
            start=start,
            compact=_history_summary,
            detail=detail,
            paginated=False,
            total_exact=False,
            filters_hint="Lower `limit` or page with `start`.",
            agent_token=agent_token,
        )
        result["note"] = HISTORY_NOTE
        return result
