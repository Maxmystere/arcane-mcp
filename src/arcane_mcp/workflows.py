"""Multi-step operations that run after one confirmation.

A gated tool normally hands ``safety.propose_operation`` a single HTTP request
that is sent once the operation is approved (how depends on
``ARCANE_MCP_CONFIRM``).  A workflow is several requests with decisions in
between; it is registered with :func:`arcane_mcp.safety.register_executor`
under a name, and the operation stores ``executor=<name>, executor_args={...}``
instead of a request.  Importing this module registers the executors.

``redeploy_project`` is one request, but an executor all the same: the answer
is an action log of any length, and what the caller needs is a short, honest
summary (:func:`action_summary`) — including the one thing the log hides, see
the next paragraph.

``update_project_images`` — why three steps when ``redeploy`` already pulls:
Arcane's ``RedeployProject`` pulls the project's images first but **swallows a
pull failure** (``backend/internal/project/service.go:1919-1926`` logs
``WARNING: failed to pull project images; deploying with local images`` and
carries on), so a redeploy alone would report success while running the old
images.  The explicit ``deploy?action=pull`` step returns the joined pull
errors as a failed stream, which lets the workflow stop *before* anything is
recreated.  After the redeploy the project is polled until it has settled
(:func:`_settled`), within ``ARCANE_MCP_UPDATE_TIMEOUT`` seconds.

What "settled" means, from the Arcane v3.1.1 source:

* ``status`` is ``running`` only when *every* service container runs
  (``project/children/listing/service.go`` ``ProjectStatus``); a project with
  a one-shot service (init / migration job) is ``partially running`` for
  good.  Such a project counts as settled when it was ``partially running``
  before the update and the same services are not running afterwards.
* A successful pull clears ``hasUpdate`` for **digest** updates
  (``image/service.go:589`` -> ``imageupdate.MarkImageRefUpToDateAfterPull``,
  which only touches records with ``update_type = digest``).  An update of
  type ``tag`` (a newer tag exists; the compose file still names the old one)
  is not applied by pull + redeploy at all — that is what
  ``POST /projects/{id}?action=updateservices`` does — so the workflow does
  not wait for those to clear; it reports them as ``remaining_updates``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from .client import DEFAULT_ENV_ID, STREAM_INCOMPLETE, ToolFailure, agent_path, api_request, try_api_request
from .listing import clip, nested, short_id
from .safety import register_executor, report_progress

logger = logging.getLogger(__name__)

UPDATE_PROJECT_IMAGES = "update_project_images"
REDEPLOY_PROJECT = "redeploy_project"
PROJECT_UP = "project_up"

DEFAULT_UPDATE_TIMEOUT = 300.0
DEFAULT_POLL_INTERVAL = 5.0
#: Upper bound for ``ARCANE_MCP_UPDATE_TIMEOUT``: one tool call never waits longer than an hour.
MAX_UPDATE_TIMEOUT = 3600.0
#: Bounds for ``ARCANE_MCP_UPDATE_POLL_INTERVAL``: never a busy loop against Arcane.
MIN_POLL_INTERVAL = 1.0
MAX_POLL_INTERVAL = 60.0
_LOG_TAIL_LINES = 8
_LOG_LINE_CHARS = 200
#: Log lines kept in the short result of a single streamed action (pull / build / redeploy).
_ACTION_TAIL_LINES = 5
_ACTION_LINE_CHARS = 160
#: The line RedeployProject writes when its own pull failed and it went on with local images.
_PULL_WARNING = "failed to pull project images"

#: Replaced in tests so that polling does not really wait.
sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
clock: Callable[[], float] = time.monotonic


def _env_seconds(name: str, default: float, low: float, high: float) -> float:
    """A number of seconds from the environment, clamped to ``[low, high]``; ``default`` when unset or not a finite number >= 0."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        logger.warning("%s=%r is not a finite number >= 0; using %s", name, raw, default)
        return default
    return min(max(value, low), high)


def update_timeout() -> float:
    """Seconds to wait for a redeployed project to settle (``ARCANE_MCP_UPDATE_TIMEOUT``, default 300, at most 3600)."""
    return _env_seconds("ARCANE_MCP_UPDATE_TIMEOUT", DEFAULT_UPDATE_TIMEOUT, 0.0, MAX_UPDATE_TIMEOUT)


def poll_interval() -> float:
    """Seconds between polls (``ARCANE_MCP_UPDATE_POLL_INTERVAL``, default 5, clamped to 1..60)."""
    return _env_seconds("ARCANE_MCP_UPDATE_POLL_INTERVAL", DEFAULT_POLL_INTERVAL, MIN_POLL_INTERVAL, MAX_POLL_INTERVAL)


def _data(body: Any) -> dict[str, Any]:
    """Unwrap Arcane's ``{"success": ..., "data": {...}}`` envelope."""
    if isinstance(body, Mapping):
        inner = body.get("data")
        return dict(inner) if isinstance(inner, Mapping) else dict(body)
    return {}


def _short_digest(value: Any) -> Any:
    """``sha256:<64 hex>`` -> ``sha256:<12 hex>`` — enough to see that it changed."""
    if isinstance(value, str) and value.startswith("sha256:") and len(value) > 19:
        return value[:19]
    return value


def service_images(runtime: Mapping[str, Any], updates: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Per-service image state from ``GET .../runtime`` and ``GET .../updates``.

    ``{service: {image, containerId, status, digest, version, latestDigest,
    latestVersion, hasUpdate, updateType}}`` — keys are present only when Arcane provided
    the value.  ``digest`` / ``version`` are the *running* image's
    (``updateInfo.serviceUpdates[svc].updateInfo.currentDigest`` /
    ``currentVersion``); they exist only for images Arcane has checked.
    """
    services: dict[str, dict[str, Any]] = {}
    rows = runtime.get("runtimeServices")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping) or not row.get("name"):
            continue
        entry = services.setdefault(str(row["name"]), {})
        for key, value in (("image", row.get("image")), ("containerId", short_id(row.get("containerId"))), ("status", row.get("status"))):
            if value:
                entry[key] = value
    per_service = nested(updates, "updateInfo", "serviceUpdates")
    for name, info in per_service.items() if isinstance(per_service, Mapping) else []:
        if not isinstance(info, Mapping):
            continue
        entry = services.setdefault(str(name), {})
        if info.get("imageRef") and "image" not in entry:
            entry["image"] = info["imageRef"]
        update = info.get("updateInfo")
        if not isinstance(update, Mapping):
            continue
        for key, source in (
            ("digest", "currentDigest"),
            ("version", "currentVersion"),
            ("latestDigest", "latestDigest"),
            ("latestVersion", "latestVersion"),
        ):
            if update.get(source):
                entry[key] = _short_digest(update[source])
        if isinstance(update.get("hasUpdate"), bool):
            entry["hasUpdate"] = update["hasUpdate"]
        if update.get("hasUpdate") is True and update.get("updateType"):
            entry["updateType"] = update["updateType"]
    return services


def tag_updates(services: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The pending updates of type ``tag``: a newer tag exists, which pull + redeploy does not switch to.

    ``[{service, image, latestVersion}]``.  Arcane's ``updateType`` is
    ``digest`` (same tag, new image — a pull applies it), ``tag``, ``local`` or
    ``not_pulled`` (``backend/internal/imageupdate/model.go:65-68``).
    """
    out: list[dict[str, Any]] = []
    for name in sorted(services):
        info = services[name]
        if info.get("hasUpdate") is True and info.get("updateType") == "tag":
            entry = {"service": name, "updateType": "tag"}
            entry.update({key: info[key] for key in ("image", "latestVersion") if key in info})
            out.append(entry)
    return out


def _only_tag_updates_pending(services: Mapping[str, Mapping[str, Any]]) -> bool:
    pending = [info for info in services.values() if info.get("hasUpdate") is True]
    return bool(pending) and all(info.get("updateType") == "tag" for info in pending)


def _not_running(services: Mapping[str, Mapping[str, Any]]) -> set[str] | None:
    """Names of the services whose container is not running; ``None`` when a service has no known status."""
    if not services or any("status" not in info for info in services.values()):
        return None
    return {name for name, info in services.items() if str(info["status"]).strip().lower() not in ("running", "up")}


def _settled(before: Mapping[str, Any], after: Mapping[str, Any]) -> tuple[bool, str | None]:
    """``(has the redeployed project settled?, note for the summary)``.

    Settled means: the status is ``running`` — or ``partially running`` exactly
    as before the update (same services not running: one-shot jobs) — and no
    update is pending that a pull could have applied.  An unreadable update
    state does not block; the summary then says ``update_pending: "unknown"``.
    """
    services = after.get("services") or {}
    if after.get("update_pending") is True and not _only_tag_updates_pending(services):
        return False, None
    status = after.get("status")
    if status == "running":
        return True, None
    if status == "partially running" and before.get("status") == "partially running":
        idle_before, idle_after = _not_running(before.get("services") or {}), _not_running(services)
        if idle_before and idle_after == idle_before:
            return True, (
                "The project is 'partially running', as it was before the update: "
                f"the same services are not running ({', '.join(sorted(idle_after))}), e.g. one-shot jobs."
            )
    return False, None


async def _snapshot(project_id: str, env_id: str) -> tuple[dict[str, Any], list[str]]:
    """``({"status", "update_pending", "services"}, [problems])`` — best effort, never raises."""
    problems: list[str] = []
    runtime_body, error = await try_api_request("GET", agent_path(env_id, "projects", project_id, "runtime"))
    if error is not None:
        problems.append(f"could not read project runtime: {clip(error.message, 200)}")
    updates_body, error = await try_api_request("GET", agent_path(env_id, "projects", project_id, "updates"))
    if error is not None:
        problems.append(f"could not read project update info: {clip(error.message, 200)}")
    runtime, updates = _data(runtime_body), _data(updates_body)
    has_update = nested(updates, "updateInfo", "hasUpdate")
    return (
        {
            "status": updates.get("status") or runtime.get("status"),
            "update_pending": has_update if isinstance(has_update, bool) else None,
            "name": updates.get("name") or runtime.get("name"),
            "services": service_images(runtime, updates),
        },
        problems,
    )


def _stream_step(body: Any, error: ToolFailure | None) -> dict[str, Any]:
    """Summarise one streamed action (pull / redeploy): success, activity, trimmed log tail.

    ``api_request(stream=True)`` raises for a stream that reported an error or
    was cut off; that failure carries the parsed stream (``error.result``), so
    the summary keeps its log tail.  A failure without one is an HTTP or
    transport error: the step never produced a stream.
    """
    if error is not None and error.result is None:
        step: dict[str, Any] = {"success": False, "error": clip(error.message, 300)}
        if error.status_code is not None:
            step["status_code"] = error.status_code
        return step
    result = (error.result if error is not None else body) or {}
    if not isinstance(result, Mapping):
        result = {}
    logs = [line for line in result.get("logs") or [] if isinstance(line, str) and line.strip()]
    # Arcane ends a stream with {"done": true} or {"error": ...}.  Anything
    # else (cut connection, empty body, a proxy's HTML page with status 200)
    # is an unknown outcome, never a success.
    incomplete = result.get("incomplete") is True or (result.get("done") is not True and not result.get("error"))
    step = {"success": bool(result.get("success")) and result.get("done") is True}
    if result.get("activityId"):
        step["activityId"] = result["activityId"]
    if incomplete:
        step["incomplete"] = True
        step["error"] = STREAM_INCOMPLETE
    elif result.get("error"):
        step["error"] = clip(str(result["error"]), 300)
    elif not step["success"]:
        step["error"] = "the stream ended without reporting success"
    step["log_lines"] = len(logs)
    step["log_tail"] = [clip(line, _LOG_LINE_CHARS) for line in logs[-_LOG_TAIL_LINES:]]
    warnings = [clip(line, 300) for line in logs if _PULL_WARNING in line or line.lstrip().upper().startswith("WARNING")]
    if warnings:
        step["warnings"] = warnings[:5]
    return step


def stream_summary(action: str, result: Any, **subject: Any) -> dict[str, Any]:
    """The short result of one streamed action that Arcane reported as done.

    ``{"success": true, "action", **subject, "activityId", "log_lines",
    "log_tail": [last lines], "warnings"}`` — a few hundred characters instead
    of a whole pull / build log (the complete log is the activity's:
    ``get_activity(activityId)``).  ``subject`` says what was acted on
    (``image="nginx:1.27"``, ``project={...}``).

    ``api_request(stream=True)`` raises for a stream that failed or was cut
    off, so this only sees what it accepted as a success; anything else is
    raised here as a :class:`ToolFailure` rather than summarised as a result.
    """
    if not isinstance(result, Mapping) or not result.get("success"):
        error = result.get("error") if isinstance(result, Mapping) else None
        raise ToolFailure(
            f"{action}: {clip(str(error), 300) if error else 'the action did not report success'}",
            result=result if isinstance(result, Mapping) else None,
        )
    logs = [line for line in result.get("logs") or [] if isinstance(line, str) and line.strip()]
    summary: dict[str, Any] = {"success": True, "action": action, **subject}
    if result.get("activityId"):
        summary["activityId"] = result["activityId"]
    summary["log_lines"] = len(logs)
    summary["log_tail"] = [clip(line, _ACTION_LINE_CHARS) for line in logs[-_ACTION_TAIL_LINES:]]
    warnings = [clip(line, _ACTION_LINE_CHARS) for line in logs if _PULL_WARNING in line or line.lstrip().upper().startswith("WARNING")]
    if warnings:
        summary["warnings"] = warnings[:3]
    return summary


def action_summary(action: str, project_id: str, project_name: str | None, result: Any) -> dict[str, Any]:
    """:func:`stream_summary` of a project action: ``"project": {id, name}`` says which project.

    A redeploy whose own image pull failed additionally says
    ``"images_pulled": false`` with a ``note``: Arcane deploys with the local
    images then and still ends the stream with ``done``
    (``project/service.go`` RedeployProject).
    """
    summary = stream_summary(action, result, project={"id": project_id, "name": project_name})
    if any(isinstance(line, str) and _PULL_WARNING in line for line in result.get("logs") or []):
        summary["images_pulled"] = False
        summary["note"] = (
            "Arcane could not pull the images and redeployed with the images already on the host, "
            "so the project may not be on the newest images. pull_project_images shows the pull error."
        )
    return summary


async def _run_deploy(executor: str, action: str, options: dict[str, Any], doing: str, args: dict[str, Any]) -> dict[str, Any]:
    """One ``POST .../projects/{id}/deploy?action=<action>`` and its :func:`action_summary`.

    ``args``: ``project_id`` (UUID, already resolved), ``project_name``
    (display only), ``env_id``.  One request, sent once; a failed or cut-off
    stream raises (an MCP error with the last log lines).
    """
    project_id = str(args["project_id"])
    env_id = str(args.get("env_id", DEFAULT_ENV_ID))
    name = args.get("project_name")
    await report_progress(f"{doing} {name or project_id}")
    result = await api_request(
        "POST",
        agent_path(env_id, "projects", project_id, "deploy"),
        params={"action": action},
        json=options,
        stream=True,
    )
    return action_summary(executor, project_id, name, result)


async def run_redeploy_project(args: dict[str, Any]) -> dict[str, Any]:
    """Redeploy one project (pull, build, recreate) and return :func:`action_summary`.

    ``build: true``: a redeploy that skips the build would serve a stale image
    for services built from source, which is what the upstream GitOps sync
    avoids too.
    """
    return await _run_deploy(REDEPLOY_PROJECT, "redeploy", {"build": True}, "Redeploying", args)


async def run_project_up(args: dict[str, Any]) -> dict[str, Any]:
    """Bring one project up (``compose up``) and return :func:`action_summary`.

    ``?action=up`` is ``ProjectService.DeployProject`` (``project/service.go``):
    the deploy a redeploy runs after its pull, without the pull.  The empty
    ``ProjectDeployOptions`` leave Arcane's defaults in place — images are
    pulled or built only when missing (the project's or the server's pull
    policy), containers that diverged from the compose file are recreated
    (``pkg/projects/cmds.go``: ``RecreateDiverged``), nothing is forced and
    volumes are kept.
    """
    return await _run_deploy(PROJECT_UP, "up", {}, "Starting", args)


def _service_changes(before: Mapping[str, dict[str, Any]], after: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for name in sorted({*before, *after}):
        old, new = before.get(name, {}), after.get(name, {})
        entry: dict[str, Any] = {"service": name}
        image = new.get("image") or old.get("image")
        if image:
            entry["image"] = image
        compared = ("image", "containerId", "digest", "version")
        entry["before"] = {key: old[key] for key in compared if key in old}
        entry["after"] = {key: new[key] for key in (*compared, "status", "hasUpdate") if key in new}
        entry["recreated"] = bool(old.get("containerId") and new.get("containerId") and old["containerId"] != new["containerId"])
        entry["image_changed"] = any(key in old and key in new and old[key] != new[key] for key in ("image", "digest", "version"))
        changes.append(entry)
    return changes


def _unique(messages: list[str]) -> list[str]:
    """``messages`` without repeats, order kept (the same failed read is reported once, not once per poll)."""
    return list(dict.fromkeys(messages))


async def run_update_project_images(args: dict[str, Any]) -> dict[str, Any]:
    """Pull a project's images, redeploy it, and wait until it has settled.

    ``args``: ``project_id`` (UUID, already resolved), ``env_id``,
    ``project_name`` (display only), ``wait`` (default true).

    Always returns a summary dict — a failed step is reported, not raised:

    * ``success`` — pull and redeploy succeeded and, when waiting, the project
      settled in time;
    * ``verified`` — the end state was confirmed: waited, settled, and the
      update state was readable.  ``wait=False`` is never verified;
    * ``stage`` — where it ended: ``"pull"`` / ``"redeploy"`` (that step
      failed), ``"wait"`` (timed out) or ``"done"``;
    * ``pull`` / ``redeploy`` — per step: success, activityId, error, the last
      log lines, warnings; ``incomplete`` when the stream was cut off;
    * ``services`` — per service: image, container and digest/version before
      and after, ``recreated``, ``image_changed``;
    * ``final_status``, ``update_pending`` (true / false / ``"unknown"``),
      ``remaining_updates`` (tag updates a pull cannot apply), ``timed_out``,
      ``waited_seconds``, ``note``, ``errors``.

    A pull failure stops before the redeploy: nothing has been recreated.
    Progress is reported per stage and per poll (:func:`safety.report_progress`).
    """
    project_id = str(args["project_id"])
    env_id = str(args.get("env_id", DEFAULT_ENV_ID))
    wait = bool(args.get("wait", True))
    deploy_path = agent_path(env_id, "projects", project_id, "deploy")
    errors: list[str] = []
    notes: list[str] = []

    summary: dict[str, Any] = {
        "action": UPDATE_PROJECT_IMAGES,
        "project": {"id": project_id, "name": args.get("project_name")},
        "env_id": env_id,
        "success": False,
        "verified": False,
        "stage": "pull",
        "timed_out": False,
    }

    def pending(snapshot: Mapping[str, Any]) -> Any:
        value = snapshot.get("update_pending")
        return value if isinstance(value, bool) else "unknown"

    def finish() -> dict[str, Any]:
        if notes:
            summary["note"] = " ".join(_unique(notes))
        if errors:
            summary["errors"] = _unique(errors)
        return summary

    before, problems = await _snapshot(project_id, env_id)
    errors.extend(problems)
    if before.get("name") and not summary["project"]["name"]:
        summary["project"]["name"] = before["name"]
    label = summary["project"]["name"] or project_id

    # 1. Pull.  ProjectDeployOptions is optional; {} leaves the pull policy to the project.
    await report_progress(f"Pulling images for {label}")
    body, error = await try_api_request("POST", deploy_path, params={"action": "pull"}, json={}, stream=True)
    summary["pull"] = _stream_step(body, error)
    if not summary["pull"]["success"]:
        errors.append(f"pull failed: {summary['pull'].get('error')}")
        summary["error"] = (
            "The image pull was cut off, so its outcome is unknown; the project was NOT redeployed."
            if summary["pull"].get("incomplete")
            else "Image pull failed; the project was NOT redeployed and is unchanged."
        )
        summary["final_status"] = before.get("status")
        summary["update_pending"] = pending(before)
        return finish()

    # 2. Redeploy (recreates the containers on the pulled images).
    summary["stage"] = "redeploy"
    await report_progress(f"Images pulled; redeploying {label}")
    body, error = await try_api_request("POST", deploy_path, params={"action": "redeploy"}, json={}, stream=True)
    summary["redeploy"] = _stream_step(body, error)
    if not summary["redeploy"]["success"]:
        errors.append(f"redeploy failed: {summary['redeploy'].get('error')}")
        after, problems = await _snapshot(project_id, env_id)
        errors.extend(problems)
        summary["services"] = _service_changes(before["services"], after["services"])
        summary["final_status"] = after.get("status")
        summary["update_pending"] = pending(after)
        summary["error"] = (
            "The redeploy stream was cut off after the images were pulled, so its outcome is unknown; "
            "check final_status and the project's activity before retrying."
            if summary["redeploy"].get("incomplete")
            else "Redeploy failed after the images were pulled; check final_status and the redeploy log tail."
        )
        return finish()
    for warning in summary["redeploy"].get("warnings", []):
        if _PULL_WARNING in warning:
            errors.append("redeploy reported that its own image pull failed and it used local images")

    # 3. Wait until the project has settled (bounded).
    after, problems = await _snapshot(project_id, env_id)
    settled, settle_note = _settled(before, after)
    waited = 0.0
    if wait:
        summary["stage"] = "wait"
        timeout, interval = update_timeout(), poll_interval()
        started = clock()
        while not settled:
            waited = clock() - started
            if waited >= timeout:
                summary["timed_out"] = True
                break
            await report_progress(
                f"Waiting for {label} to settle: status {after.get('status')!r}, update pending {pending(after)!r} "
                f"({round(waited)} of {timeout:g} s)"
            )
            await sleep(interval)
            after, problems = await _snapshot(project_id, env_id)
            settled, settle_note = _settled(before, after)
        waited = clock() - started
        summary["waited_seconds"] = round(waited, 1)
    errors.extend(problems)

    summary["services"] = _service_changes(before["services"], after["services"])
    summary["final_status"] = after.get("status")
    summary["update_pending"] = pending(after)
    remaining = tag_updates(after["services"])
    if remaining:
        summary["remaining_updates"] = remaining
        notes.append(
            "Updates of type 'tag' remain: a newer tag exists, and pull + redeploy keeps the tag the compose file names. "
            "update_project_services switches the compose file to the new tags."
        )
    if summary["timed_out"]:
        errors.append(
            f"timed out after {round(waited)} s: status is {after.get('status')!r}, update pending: {pending(after)!r} "
            "(wanted 'running' and no update pending)"
        )
        summary["error"] = "Images were pulled and the project redeployed, but it did not settle in time; this is not a confirmed success."
        return finish()

    summary["stage"] = "done"
    summary["success"] = True
    if not wait:
        notes.append(
            "wait=False: pull and redeploy succeeded, but the project state was read once right after the redeploy "
            "and may still be changing; success is not a verified end state."
        )
    else:
        if settle_note:
            notes.append(settle_note)
        if summary["update_pending"] == "unknown":
            notes.append("The update state could not be read, so it is unknown whether an update is still pending.")
        summary["verified"] = settled and summary["update_pending"] is False
    return finish()


register_executor(UPDATE_PROJECT_IMAGES, run_update_project_images)
register_executor(REDEPLOY_PROJECT, run_redeploy_project)
register_executor(PROJECT_UP, run_project_up)
