"""Updater management tools."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import DEFAULT_ENV_ID, ToolFailure, agent_path, api_request, try_api_request
from ..listing import DEFAULT_LIMIT, MAX_LIMIT, Detail, Limit, Start, clip, fetch_list, nested, pick, short_id
from ..resolve import DISCOVERED_PREFIX, resolve_project
from ..safety import propose_operation, register_executor, report_progress, tool

#: ID of the scheduler job that runs the automatic updater
#: (``backend/internal/scheduler/auto_update_job.go``).
AUTO_UPDATE_JOB = "auto-update"

#: Resources listed per group in a dry-run summary.
MAX_DRY_RUN_ITEMS = 40

#: Resources listed per group in the report of a real run.
MAX_RUN_ITEMS = 20

#: Most ``targets`` of one scoped run.
MAX_TARGETS = 20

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


def _run_summary(result: dict[str, Any]) -> dict[str, Any]:
    """What a real run did, short: the counters, what was updated (old -> new image) and what failed or was left, and why.

    Arcane's ``UpdaterResult`` lists every resource it looked at with its
    image maps and details; ``success`` is left out of the JSON when false, so
    the verdict here is "nothing failed" (the ``failed`` counter and the items).
    """
    updated: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = []
    items = result.get("items")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        entry = pick(item, "resourceType", "resourceName")
        if item.get("resourceId"):
            entry["resourceId"] = short_id(item["resourceId"])
        status, reason = item.get("status"), item.get("error")
        if status == "failed":
            failed.append({**entry, "error": clip(reason or "failed", 200)})
        elif item.get("updateApplied") or status in ("updated", "restarted"):
            updated.append(
                {**entry, "status": status, "from": _main_image(item.get("oldImages")), "to": _main_image(item.get("newImages"))}
            )
        elif reason:
            left.append({**entry, "reason": clip(reason, 200)})
    failures = result.get("failed")
    out: dict[str, Any] = {"success": not failed and not (isinstance(failures, int) and failures > 0)}
    out.update(pick(result, "checked", "updated", "restarted", "skipped", "failed", "activityId", "duration"))
    for key, rows in (("updated_items", updated), ("failed_items", failed), ("not_updated", left)):
        if rows:
            out[key] = rows[:MAX_RUN_ITEMS]
            if len(rows) > MAX_RUN_ITEMS:
                out[f"{key}_omitted"] = len(rows) - MAX_RUN_ITEMS
    if "items" not in result:
        out["note"] = "Arcane's answer carried no updater report; check get_updater_history."
    return out


RUN_UPDATER = "run_updater"


async def _run_updater(args: dict[str, Any]) -> dict[str, Any]:
    """Executor of ``run_updater``: one POST, answered with :func:`_run_summary` instead of the whole ``UpdaterResult``."""
    await report_progress(
        "Running the updater" + (f" for {len(args['body']['resourceIds'])} {args['body']['type']}(s)" if args.get("body") else "")
    )
    body = await api_request(
        "POST",
        agent_path(args["env_id"], "updater", "run"),
        params=args.get("params"),
        json=args.get("body"),
    )
    return _run_summary(_unwrap(body))


register_executor(RUN_UPDATER, _run_updater)


async def _resource_ids(scope: str, targets: list[str], env_id: str) -> list[str]:
    """The ``resourceIds`` Arcane matches for ``type: scope`` (``updater/service.go`` scopedContainerIDs).

    * ``project``: a project ID, or ``compose:<name>`` for a compose project
      Arcane found but does not manage — the one way to update such a project.
      Names are resolved like in every project tool.
    * ``container``: the complete container ID (one inspect call per name or short ID).
    * ``image``: an image ID or reference, matched against each container's image as given.
    """
    ids: list[str] = []
    for wanted in dict.fromkeys(target.strip() for target in targets):  # each one once: a lookup per target
        if scope == "project":
            if wanted.startswith(DISCOVERED_PREFIX):
                if not wanted.removeprefix(DISCOVERED_PREFIX).strip():
                    raise ToolFailure(
                        f"{wanted!r} names no compose project.", hint="Nothing was sent. Use compose:<name> as list_projects shows it."
                    )
                ids.append(wanted)
            else:
                ids.append((await resolve_project(wanted, env_id, fresh=True)).id)
        elif scope == "container":
            found = nested(await api_request("GET", agent_path(env_id, "containers", wanted)), "data", "id")
            ids.append(found if isinstance(found, str) and found else wanted)
        else:
            if not wanted or any(char.isspace() for char in wanted):
                raise ToolFailure(f"{clip(wanted, 80)!r} is not an image reference.", hint="Nothing was sent.")
            ids.append(wanted)
    return list(dict.fromkeys(ids))


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def run_updater(
        env_id: str = DEFAULT_ENV_ID,
        dry_run: Annotated[
            bool, Field(description="true: only report what a run would update; nothing is pulled or recreated, no confirmation.")
        ] = False,
        include_excluded: Annotated[
            bool,
            Field(
                description="true: also update containers excluded from auto-update (opt-out label or settings); default leaves them alone."
            ),
        ] = False,
        scope: Annotated[
            Literal["project", "container", "image"] | None,
            Field(description="Limit the run to `targets` of this kind; omit to update everything pending."),
        ] = None,
        targets: Annotated[
            list[str] | None,
            Field(description='With scope: project names or UUIDs ("compose:<name>" if untracked), container names or IDs, or image refs.'),
        ] = None,
    ) -> Any:
        """Run Arcane's updater now: pull newer images and recreate the containers with a pending update; returns a short report.

        Asks for confirmation.
        """
        path = agent_path(env_id, "updater", "run")
        if (scope is None) != (not targets):
            raise ValueError("scope and targets belong together: give both to limit the run, or neither. Nothing was sent.")
        if targets and len(targets) > MAX_TARGETS:
            raise ValueError(f"At most {MAX_TARGETS} targets per run (got {len(targets)}). Nothing was sent.")
        # updater/handler.go RunUpdater: IgnoreSettingsExclusions = !automatic.  Without the
        # parameter a manual run also updates the containers the user excluded from updates.
        params = None if include_excluded else {"automatic": "true"}
        # UpdaterOptions {type, resourceIds}: with resourceIds Arcane updates only what they match
        # (updater/service.go applyScopedUpdates) and answers 400 when no container matches.
        scoped: dict[str, Any] = {}
        if scope is not None and targets:
            scoped = {"type": scope, "resourceIds": await _resource_ids(scope, targets, env_id)}
        if dry_run:
            body = await api_request("POST", path, params=params, json={"dryRun": True, **scoped})
            return _dry_run_summary(_unwrap(body))
        what = (
            f"the {scope}(s) {', '.join(clip(target, 60) for target in targets)}"
            if scope is not None and targets
            else f"environment {env_id}"
        )
        return await propose_operation(
            action="run_updater",
            target=clip(f"{scope}: {', '.join(scoped['resourceIds'])}", 200) if scoped else env_id,
            executor=RUN_UPDATER,
            executor_args={"env_id": env_id, "params": params, "body": scoped or None},
            env_id=env_id,
            warning=f"Runs the updater on {what}: every "
            + ("matching container" if scoped else "container")
            + " with a pending image update"
            + (", INCLUDING those excluded from auto-update," if include_excluded else "")
            + " is recreated on the newer image, one after the other. Use dry_run=true first to see which.",
            extra={"scope": scope, "targets": targets} if scoped else None,
        )

    @tool(mcp)
    async def get_updater_status(env_id: str = DEFAULT_ENV_ID) -> Any:
        """Get what the updater is updating right now, plus the auto-update schedule (cron, next and last run).

        `schedule` is null and `schedule_note` says why when the schedule cannot be read.
        """
        status = await api_request("GET", agent_path(env_id, "updater", "status"))
        result: dict[str, Any] = dict(status) if isinstance(status, dict) else {"data": status}

        schedules, schedules_error = await try_api_request("GET", agent_path(env_id, "jobs", "schedules"))
        jobs, jobs_error = await try_api_request("GET", agent_path(env_id, "jobs"))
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
        env_id: str = DEFAULT_ENV_ID,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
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
        )
