"""Updater management tools."""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_request, try_api_request
from ..listing import DEFAULT_LIMIT, MAX_LIMIT, Detail, Limit, Start, clip, fetch_list, pick, short_id
from ..safety import propose_operation, tool

#: ID of the scheduler job that runs the automatic updater
#: (``backend/internal/scheduler/auto_update_job.go``).
AUTO_UPDATE_JOB = "auto-update"

#: Resources listed per group in a dry-run summary.
MAX_DRY_RUN_ITEMS = 40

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


def _main_image(images: Any) -> Any:
    """``{"main": ref}`` -> ``ref`` (``resultFromModule`` in updater/service.go writes exactly that map)."""
    if isinstance(images, dict):
        return images.get("main") or next(iter(images.values()), None)
    return None


def _dry_run_summary(result: dict[str, Any]) -> dict[str, Any]:
    """What a dry run of the updater found: the resources a real run would update, and why others are left alone.

    With ``dryRun`` the engine (``kit.getarcane.app/updater`` v0.12.4) reports
    every planned resource with status ``skipped`` and its old / new image
    instead of pulling and recreating; a resource it would not touch is
    ``skipped`` *with a reason* in ``error``.
    """
    would: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    items = result.get("items")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        entry = pick(item, "resourceType", "resourceName")
        if item.get("resourceId"):
            entry["resourceId"] = short_id(item["resourceId"])
        old, new = _main_image(item.get("oldImages")), _main_image(item.get("newImages"))
        reason = item.get("error")
        if item.get("status") == "failed":
            failed.append({**entry, "error": clip(reason or "failed", 200)})
        elif not reason and new and (item.get("updateAvailable") is True or item.get("resourceType") == "image"):
            would.append({**entry, "from": old, "to": new})
        else:
            left.append({**entry, "reason": clip(reason or item.get("status") or "no update", 200)})
    out: dict[str, Any] = {
        "dry_run": True,
        "would_update_count": len(would),
        "would_update": would[:MAX_DRY_RUN_ITEMS],
        "not_updated_count": len(left),
        "not_updated": left[:MAX_DRY_RUN_ITEMS],
    }
    if failed:
        out["failed"] = failed[:MAX_DRY_RUN_ITEMS]
    out.update(pick(result, "checked", "activityId", "duration"))
    out["note"] = (
        "Preview only: nothing was pulled or recreated. Arcane still records it (an auto_update activity and "
        "'skipped' rows in the updater history). Call run_updater without dry_run to apply."
    )
    return out


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def run_updater(
        env_id: str = "0",
        dry_run: Annotated[
            bool, Field(description="true: only report what a run would update; nothing is pulled or recreated, no confirmation.")
        ] = False,
        include_excluded: Annotated[
            bool,
            Field(
                description="true: also update containers excluded from auto-update (opt-out label or settings); default leaves them alone."
            ),
        ] = False,
        agent_token: str | None = None,
    ) -> Any:
        """Run Arcane's updater now: pull newer images and recreate every container with a pending update. Asks for confirmation.

        dry_run=true returns the list of what would be updated instead.
        """
        path = agent_path(env_id, "updater", "run")
        # updater/handler.go RunUpdater: IgnoreSettingsExclusions = !automatic.  Without the
        # parameter a manual run also updates the containers the user excluded from updates.
        params = None if include_excluded else {"automatic": "true"}
        if dry_run:
            body = await api_request("POST", path, params=params, json={"dryRun": True}, agent_token=agent_token)
            return _dry_run_summary(_unwrap(body))
        return await propose_operation(
            action="run_updater",
            target=env_id,
            endpoint=path,
            method="POST",
            params=params,
            env_id=env_id,
            agent_token=agent_token,
            warning=f"Runs the updater on environment {env_id}: every container with a pending image update"
            + (", INCLUDING those excluded from auto-update," if include_excluded else "")
            + " is recreated on the newer image, one after the other. Use dry_run=true first to see which.",
        )

    @tool(mcp)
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
            notes.append(f"Could not read the job schedules: {clip(schedules_error.message, 200)}")
        if jobs_error is None:
            job = _find_job(_unwrap(jobs).get("jobs"), AUTO_UPDATE_JOB)
            if job is None:
                notes.append(f"The scheduler lists no '{AUTO_UPDATE_JOB}' job.")
            else:
                schedule["job"] = _job_summary(job)
                schedule.setdefault("cron", job.get("schedule"))
        else:
            notes.append(f"Could not read the scheduler jobs: {clip(jobs_error.message, 200)}")

        result["schedule"] = schedule or None
        if not schedule:
            notes.insert(0, "The auto-update schedule is not available.")
        else:
            notes.append("The job only applies updates when the environment settings autoUpdate and pollingEnabled are on.")
        result["schedule_note"] = " ".join(notes)
        return result

    @tool(mcp)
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
