"""Updater management tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, try_api_request
from ..listing import DEFAULT_LIMIT, MAX_LIMIT, Detail, Limit, Start, clip, fetch_list, pick, short_id
from ..safety import propose_operation

#: ID of the scheduler job that runs the automatic updater
#: (``backend/internal/scheduler/auto_update_job.go``).
AUTO_UPDATE_JOB = "auto-update"

#: Entries of oldImageVersions / newImageVersions kept in a compact history record.
MAX_VERSION_ENTRIES = 3

HISTORY_NOTE = (
    "Records name containers, not projects; a record id is not an activity id "
    '(the activities are list_activities(activity_type="auto_update")).'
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
        out["error"] = clip(record["error"], 200)
    if record.get("updateApplied"):
        for field in ("oldImageVersions", "newImageVersions"):
            versions = _first_entries(record.get(field))
            if versions:
                out[field] = versions
    return out


def _first_entries(value: Any, count: int = MAX_VERSION_ENTRIES) -> Any:
    """The first ``count`` entries of a version map (a project record lists one per service)."""
    if not isinstance(value, dict) or len(value) <= count:
        return value
    kept = dict(list(value.items())[:count])
    kept["..."] = f"{len(value) - count} more (detail=true shows all)"
    return kept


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
        """Get what the updater is updating right now, plus the auto-update schedule (cron, next and last run).

        `schedule` is null and `schedule_note` says why when the schedule cannot be read.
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
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List past auto-update records, newest first (compact: resource, status, updateApplied, times, error, old/new image versions).

        Records name containers, not projects; a record id is not an activity id.
        """
        return await fetch_list(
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
            extra={"note": HISTORY_NOTE},
            agent_token=agent_token,
        )
