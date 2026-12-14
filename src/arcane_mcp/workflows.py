"""Multi-step operations that run after one confirmation.

A gated tool normally stores a single HTTP request that ``confirm_operation``
replays.  A workflow is several requests with decisions in between; it is
registered with :func:`arcane_mcp.safety.register_executor` under a name, and
the proposal stores ``{"executor": <name>, "executor_args": {...}}`` instead of
a request.  Importing this module registers the executors.

``update_project_images`` — why three steps when ``redeploy`` already pulls:
Arcane's ``RedeployProject`` pulls the project's images first but **swallows a
pull failure** (``backend/internal/project/service.go:1919-1926`` logs
``WARNING: failed to pull project images; deploying with local images`` and
carries on), so a redeploy alone would report success while running the old
images.  The explicit ``deploy?action=pull`` step returns the joined pull
errors as a failed stream, which lets the workflow stop *before* anything is
recreated.  After the redeploy the project is polled until it is ``running``
and no update is pending, within ``ARCANE_MCP_UPDATE_TIMEOUT`` seconds.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from .client import agent_path, try_api_request
from .listing import clip, nested, short_id
from .safety import register_executor

logger = logging.getLogger(__name__)

UPDATE_PROJECT_IMAGES = "update_project_images"

DEFAULT_UPDATE_TIMEOUT = 300.0
DEFAULT_POLL_INTERVAL = 5.0
_LOG_TAIL_LINES = 8
_LOG_LINE_CHARS = 200
#: The line RedeployProject writes when its own pull failed and it went on with local images.
_PULL_WARNING = "failed to pull project images"

#: Replaced in tests so that polling does not really wait.
sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
clock: Callable[[], float] = time.monotonic


def _env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default
    return value if value >= 0 else default


def update_timeout() -> float:
    """Seconds to wait for a redeployed project to settle (``ARCANE_MCP_UPDATE_TIMEOUT``, default 300)."""
    return _env_seconds("ARCANE_MCP_UPDATE_TIMEOUT", DEFAULT_UPDATE_TIMEOUT)


def poll_interval() -> float:
    """Seconds between polls (``ARCANE_MCP_UPDATE_POLL_INTERVAL``, default 5)."""
    return _env_seconds("ARCANE_MCP_UPDATE_POLL_INTERVAL", DEFAULT_POLL_INTERVAL)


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
    latestVersion, hasUpdate}}`` — keys are present only when Arcane provided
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
    return services


async def _snapshot(project_id: str, env_id: str, agent_token: str | None) -> tuple[dict[str, Any], list[str]]:
    """``({"status", "update_pending", "services"}, [problems])`` — best effort, never raises."""
    problems: list[str] = []
    runtime_body, error = await try_api_request("GET", agent_path(env_id, "projects", project_id, "runtime"), agent_token=agent_token)
    if error is not None:
        problems.append(f"could not read project runtime: {clip(error.get('error'), 200)}")
    updates_body, error = await try_api_request("GET", agent_path(env_id, "projects", project_id, "updates"), agent_token=agent_token)
    if error is not None:
        problems.append(f"could not read project update info: {clip(error.get('error'), 200)}")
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


def _stream_step(body: Any, error: dict[str, Any] | None) -> dict[str, Any]:
    """Summarise one streamed action (pull / redeploy): success, activity, trimmed log tail."""
    if error is not None:
        step: dict[str, Any] = {"success": False, "error": clip(error.get("error"), 300)}
        if "status_code" in error:
            step["status_code"] = error["status_code"]
        if error.get("detail"):
            step["detail"] = clip(str(error["detail"]), 300)
        return step
    result = body if isinstance(body, Mapping) else {}
    logs = [line for line in result.get("logs") or [] if isinstance(line, str) and line.strip()]
    step = {"success": bool(result.get("success"))}
    if result.get("activityId"):
        step["activityId"] = result["activityId"]
    if result.get("error"):
        step["error"] = clip(str(result["error"]), 300)
    elif not step["success"]:
        step["error"] = "the stream ended without reporting success"
    step["log_lines"] = len(logs)
    step["log_tail"] = [clip(line, _LOG_LINE_CHARS) for line in logs[-_LOG_TAIL_LINES:]]
    warnings = [clip(line, 300) for line in logs if _PULL_WARNING in line or line.lstrip().upper().startswith("WARNING")]
    if warnings:
        step["warnings"] = warnings[:5]
    return step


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


async def run_update_project_images(args: dict[str, Any]) -> dict[str, Any]:
    """Pull a project's images, redeploy it, and wait until it is running with no update pending.

    ``args``: ``project_id`` (UUID, already resolved), ``env_id``,
    ``project_name`` (display only), ``wait`` (default true), ``agent_token``.

    Always returns a summary dict — a failed step is reported, not raised:

    * ``success`` — every step succeeded (and, when waiting, the project
      settled in time);
    * ``stage`` — where it ended: ``"pull"`` / ``"redeploy"`` (that step
      failed), ``"wait"`` (timed out) or ``"done"``;
    * ``pull`` / ``redeploy`` — per step: success, activityId, error, the last
      log lines, warnings;
    * ``services`` — per service: image, container and digest/version before
      and after, ``recreated``, ``image_changed``;
    * ``final_status``, ``update_pending``, ``timed_out``, ``waited_seconds``,
      ``errors``.

    A pull failure stops before the redeploy: nothing has been recreated.
    """
    project_id = str(args["project_id"])
    env_id = str(args.get("env_id", "0"))
    agent_token: str | None = args.get("agent_token")
    wait = bool(args.get("wait", True))
    deploy_path = agent_path(env_id, "projects", project_id, "deploy")
    errors: list[str] = []

    summary: dict[str, Any] = {
        "action": UPDATE_PROJECT_IMAGES,
        "project": {"id": project_id, "name": args.get("project_name")},
        "env_id": env_id,
        "success": False,
        "stage": "pull",
        "timed_out": False,
    }

    before, problems = await _snapshot(project_id, env_id, agent_token)
    errors.extend(problems)
    if before.get("name") and not summary["project"]["name"]:
        summary["project"]["name"] = before["name"]

    # 1. Pull.  ProjectDeployOptions is optional; {} leaves the pull policy to the project.
    body, error = await try_api_request("POST", deploy_path, params={"action": "pull"}, json={}, stream=True, agent_token=agent_token)
    summary["pull"] = _stream_step(body, error)
    if not summary["pull"]["success"]:
        errors.append(f"pull failed: {summary['pull'].get('error')}")
        summary["errors"] = errors
        summary["error"] = "Image pull failed; the project was NOT redeployed and is unchanged."
        summary["final_status"] = before.get("status")
        summary["update_pending"] = before.get("update_pending")
        return summary

    # 2. Redeploy (recreates the containers on the pulled images).
    summary["stage"] = "redeploy"
    body, error = await try_api_request("POST", deploy_path, params={"action": "redeploy"}, json={}, stream=True, agent_token=agent_token)
    summary["redeploy"] = _stream_step(body, error)
    if not summary["redeploy"]["success"]:
        errors.append(f"redeploy failed: {summary['redeploy'].get('error')}")
        after, problems = await _snapshot(project_id, env_id, agent_token)
        errors.extend(problems)
        summary["services"] = _service_changes(before["services"], after["services"])
        summary["final_status"] = after.get("status")
        summary["update_pending"] = after.get("update_pending")
        summary["errors"] = errors
        summary["error"] = "Redeploy failed after the images were pulled; check final_status and the redeploy log tail."
        return summary
    for warning in summary["redeploy"].get("warnings", []):
        if _PULL_WARNING in warning:
            errors.append("redeploy reported that its own image pull failed and it used local images")

    # 3. Wait until running and no update pending (bounded).
    after, problems = await _snapshot(project_id, env_id, agent_token)
    waited = 0.0
    if wait:
        summary["stage"] = "wait"
        timeout, interval = update_timeout(), poll_interval()
        started = clock()
        while not (after.get("status") == "running" and after.get("update_pending") is not True):
            waited = clock() - started
            if waited >= timeout:
                summary["timed_out"] = True
                break
            await sleep(interval)
            after, problems = await _snapshot(project_id, env_id, agent_token)
        waited = clock() - started
        summary["waited_seconds"] = round(waited, 1)
    errors.extend(problems)

    summary["services"] = _service_changes(before["services"], after["services"])
    summary["final_status"] = after.get("status")
    summary["update_pending"] = after.get("update_pending")
    if summary["timed_out"]:
        errors.append(
            f"timed out after {round(waited)} s: status is {after.get('status')!r}, update pending: {after.get('update_pending')!r} "
            "(wanted 'running' and no update pending)"
        )
        summary["error"] = "Images were pulled and the project redeployed, but it did not settle in time; this is not a confirmed success."
    else:
        summary["stage"] = "done"
        summary["success"] = True
        if not wait:
            summary["note"] = "wait=False: the project state was read once right after the redeploy and may still be changing."
    if errors:
        summary["errors"] = errors
    return summary


register_executor(UPDATE_PROJECT_IMAGES, run_update_project_images)
