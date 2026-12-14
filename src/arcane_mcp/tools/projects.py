"""Compose project management tools.

Targets Arcane v3+ only.  v3 moved project *actions* off their own sub-paths and
onto a query parameter — ``POST /projects/{projectId}?action=down`` — and gave
up/redeploy/pull a single endpoint, ``POST /projects/{projectId}/deploy``, whose
``action`` query parameter picks the operation and whose JSON body is a
``ProjectDeployOptions``.  Project update is ``PATCH``, teardown is a plain
``DELETE /projects/{projectId}``.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, try_api_request
from ..listing import DEFAULT_LIMIT, fetch_list, nested
from ..resolve import MAX_CANDIDATES, clear_cache, is_uuid, lookup_project, project_summary, resolve_project, suggest_projects
from ..safety import ToolClass, propose_operation
from ..workflows import UPDATE_PROJECT_IMAGES, poll_interval, service_images, update_timeout

UpdateStatus = Literal["has_update", "up_to_date", "error", "not_pulled", "unknown"]

_FILTERS_HINT = "Filters: search, status, updates, name, tags, label, archived."
_DISCOVERED_NOTE = "untracked compose project (isDiscovered): it has no Arcane project id and cannot be redeployed with the project tools"
#: Statuses that mean "the server does not accept this query parameter".
_REJECTED = (400, 422)


def _update_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact project plus the image refs that have an update (``projects_with_updates``)."""
    out = project_summary(item)
    refs = nested(item, "updateInfo", "updatedImageRefs")
    if isinstance(refs, list) and refs:
        out["updatedImages"] = refs[:10]
    if item.get("isDiscovered") is True:
        out["note"] = _DISCOVERED_NOTE
    return out


def _parse_compose_plan(compose_content: str) -> dict[str, list[str]]:
    """Extract a basic plan/receipt from compose content without yaml parser."""
    plan: dict[str, list[str]] = {"services": [], "images": []}
    current_service = None
    for line in compose_content.split("\n"):
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        # Detect service definition (top-level key with colon, not indented)
        if (
            not line.startswith(" ")
            and not line.startswith("\t")
            and stripped.endswith(":")
            and stripped not in ("services:", "networks:", "volumes:", "configs:", "secrets:")
        ):
            current_service = stripped[:-1]
            plan["services"].append(current_service)
        elif "image:" in stripped and current_service:
            img = stripped.split("image:")[1].strip().strip('"').strip("'")
            if img:
                plan["images"].append(img)
    return plan


def _named(name: str | None) -> dict[str, Any]:
    """``{"project_name": name}`` for a proposal, when the name is known."""
    return {"project_name": name} if name else {}


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_projects(
        env_id: str = "0",
        search: str | None = None,
        status: str | None = None,
        updates: UpdateStatus | None = None,
        name: str | None = None,
        tags: str | None = None,
        label: str | None = None,
        archived: Literal["true", "all"] | None = None,
        sort: str | None = None,
        order: Literal["asc", "desc"] | None = None,
        limit: int = DEFAULT_LIMIT,
        start: int = 0,
        detail: bool = False,
        agent_token: str | None = None,
    ) -> Any:
        """List Compose projects (compact: id, name, status, update state, service counts).

        To get one project's id from its name, use find_project instead. To see
        what needs updating, use projects_with_updates.

        Filters (all optional, combined with AND, applied by Arcane):
        - search: substring of the name, directory name, path, status or a tag.
          Use it when you know part of a name.
        - status: comma-separated: running, stopped, "partially running"
          (also unknown, deploying, stopping, restarting).
        - updates: has_update, up_to_date, error, not_pulled or unknown —
          the image update state. Results may include untracked projects
          (isDiscovered) that have no usable id.
        - name: exact, case-sensitive project name; comma-separated for several.
        - tags: comma-separated tag names (any of them).
        - label: container label "key" or "key=value" on a running service,
          e.g. com.docker.compose.project=myapp.
        - archived: "true" = only archived, "all" = include archived.
          Archived projects are left out by default.
        - sort / order: column to sort by (name, status, ...) and asc/desc.

        Paging: returns at most `limit` items (default 50) starting at `start`.
        The result always has total, returned, has_more (and next_start when
        there is more). detail=True returns the full records (large: compose
        content, services, update info) — prefer get_project for one project.
        """
        return await fetch_list(
            agent_path(env_id, "projects"),
            params={
                "search": search,
                "status": status,
                "updates": updates,
                "name": name,
                "tags": tags,
                "label": label,
                "archived": archived,
                "sort": sort,
                "order": order,
            },
            limit=limit,
            start=start,
            compact=project_summary,
            detail=detail,
            filters_hint=_FILTERS_HINT,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def find_project(name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Find a project by name and get its id — the first call for "do X to project Y".

        `name` is matched case-insensitively against the project name, its
        directory name and its compose project name; exact matches come first
        (match: "exact"), then projects that merely contain the term (match:
        "search"). A UUID is looked up directly. Every match carries the id
        the other project tools accept (they also accept the name itself when
        it is unambiguous). No match returns close names as suggestions.
        """
        if is_uuid(name):
            body = await api_request("GET", agent_path(env_id, "projects", name), agent_token=agent_token)
            record = body.get("data", body) if isinstance(body, dict) else {}
            return {"query": name, "count": 1, "matches": [{**project_summary(record), "match": "exact"}]}

        found = await lookup_project(name, env_id, agent_token, thorough=True)
        matches = [{**project_summary(row), "match": "exact"} for row in (*found.by_name, *found.by_search)]
        matches += [{**project_summary(row), "match": "compose-label"} for row in found.by_label]
        matches += [{**project_summary(row), "match": "search"} for row in found.related]
        result: dict[str, Any] = {"query": name, "count": len(matches), "matches": matches[:MAX_CANDIDATES]}
        if len(matches) > MAX_CANDIDATES:
            result["hint"] = (
                f"Showing the first {MAX_CANDIDATES} of {len(matches)} matches; use a longer search term or list_projects(search=...)."
            )
        if not matches:
            suggestions = await suggest_projects(name, env_id, agent_token)
            result["suggestions"] = [project_summary(row) for row in suggestions]
            result["hint"] = (
                f"No project name, directory name or compose project name contains {name!r}. "
                "Arcane has no name prefix rule: a name like 'ar-sync-in' may be a compose project or network name. "
                "Try a shorter, distinctive part of the name, or list_projects."
            )
        return result

    @mcp.tool()
    @handle_api_errors
    async def projects_with_updates(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List the projects that have an image update available (compact, with ids).

        Uses Arcane's `updates=has_update` filter. Each item names the images
        with an update (updatedImages). Items marked isDiscovered are compose
        projects Arcane found running but does not manage: they have no
        project id and cannot be updated with update_project_images.
        Follow up with update_project_images(project=<name or id>).
        """
        path = agent_path(env_id, "projects")
        body, error = await try_api_request(
            "GET", path, params={"updates": "has_update", "start": 0, "limit": 100}, agent_token=agent_token
        )
        if error is None:
            data = body.get("data") if isinstance(body, dict) else body
            rows = [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
            more = bool(nested(body, "pagination", "hasNextPage"))
            filtered = "server"
        elif error.get("status_code") in _REJECTED:
            # The server does not know the filter: fetch the projects and filter here.
            result = await fetch_list(path, limit=500, detail=True, apply_budget=False, agent_token=agent_token)
            rows = [row for row in result["items"] if isinstance(row, dict) and nested(row, "updateInfo", "hasUpdate") is True]
            more = bool(result.get("has_more"))
            filtered = "client"
        else:
            return error
        out: dict[str, Any] = {
            "count": len(rows),
            "has_more": more,
            "filtered": filtered,
            "items": [_update_summary(row) for row in rows],
        }
        if more:
            out["hint"] = "More projects have updates than fit in one page; use list_projects(updates='has_update', start=...)."
        return out

    @mcp.tool()
    @handle_api_errors
    async def update_project_images(project: str, env_id: str = "0", wait: bool = True, agent_token: str | None = None) -> Any:
        """Update a project to the newest images: pull, redeploy, wait until it is running again.

        One confirmation covers all steps. After confirm_operation it:
        1. pulls the project's images — a pull failure stops here, nothing is
           recreated;
        2. redeploys the project (containers are recreated on the new images);
        3. with wait=True, polls until the project is running and no update is
           pending (at most ARCANE_MCP_UPDATE_TIMEOUT seconds, default 300).

        The result is a short summary: per service the image, container and
        digest/version before and after, final_status, timed_out, the last log
        lines of each step and any errors. success is true only when every
        step succeeded and (when waiting) the project settled in time.

        project: project name or UUID.
        """
        ref = await resolve_project(project, env_id, agent_token)
        body = await api_request("GET", agent_path(env_id, "projects", ref.id, "updates"), agent_token=agent_token)
        current = body.get("data", body) if isinstance(body, dict) else {}
        name = ref.name or current.get("name")
        timeout = update_timeout()
        steps = ["pull images (a failure stops here; nothing is recreated)", "redeploy (recreate containers on the pulled images)"]
        if wait:
            steps.append(f"wait until running and no update pending (at most {timeout:g} s, polling every {poll_interval():g} s)")
        return await propose_operation(
            action="update_project_images",
            target=ref.id,
            executor=UPDATE_PROJECT_IMAGES,
            executor_args={"project_id": ref.id, "project_name": name, "env_id": env_id, "wait": wait, "agent_token": agent_token},
            env_id=env_id,
            agent_token=agent_token,
            warning=f"This pulls new images for project '{name or ref.id}' and recreates its containers. "
            "Review the plan, then call confirm_operation(token=...) once to run all steps.",
            extra={
                "project": {"id": ref.id, "name": name},
                "plan": {
                    "steps": steps,
                    "status": current.get("status"),
                    "updateStatus": nested(current, "updateInfo", "status"),
                    "services": service_images({}, current),
                },
            },
        )

    @mcp.tool()
    @handle_api_errors
    async def get_project(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get details of a specific Compose project. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        return await api_request("GET", agent_path(env_id, "projects", ref.id), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def deploy_project(compose_content: str, project_name: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Deploy a new Compose project from compose content."""
        plan = _parse_compose_plan(compose_content)
        body = {
            "project": json.dumps(
                {"name": project_name, "composeContent": compose_content},
                sort_keys=True,
            ),
            "manifest": json.dumps({"fileChanges": []}, sort_keys=True),
        }
        clear_cache()  # a new project may take a name that was resolved (or not found) a moment ago
        return await propose_operation(
            action="deploy_project",
            target=project_name,
            endpoint=agent_path(env_id, "projects"),
            method="POST",
            body=body,
            env_id=env_id,
            agent_token=agent_token,
            encoding="multipart",
            warning="Compose deployment is a high-risk operation. "
            f"This will deploy project '{project_name}' with the resources listed below. "
            "Verify the plan, then call confirm_operation() with the token.",
            extra={"risk_level": "high", "plan": plan},
        )

    @mcp.tool()
    @handle_api_errors
    async def redeploy_project(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Redeploy a Compose project (pulls images, rebuilds, recreates containers). project: name or UUID.

        To update a project to newer images and verify the outcome, prefer
        update_project_images.
        """
        ref = await resolve_project(project, env_id, agent_token)
        # build=true: a "redeploy" that skips the build would serve a stale
        # image, which is what the upstream GitOps sync avoids too.
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id, "deploy"),
            params={"action": "redeploy"},
            json={"build": True},
            stream=True,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def remove_project(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Remove a Compose project. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        clear_cache()  # the name must not resolve to the removed project afterwards
        return await propose_operation(
            action="remove_project",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
            extra=_named(ref.name),
        )

    @mcp.tool()
    @handle_api_errors
    async def update_project(
        project: str,
        env_id: str = "0",
        agent_token: str | None = None,
        compose_content: str | None = None,
        project_name: str | None = None,
    ) -> Any:
        """Update a Compose project's configuration (compose content and/or name). project: name or UUID."""
        payload: dict[str, Any] = {}
        if compose_content is not None:
            payload["composeContent"] = compose_content
        if project_name is not None:
            payload["name"] = project_name
        if not payload:
            return {"warning": "No update payload provided. Pass compose_content or project_name to update."}
        ref = await resolve_project(project, env_id, agent_token)
        plan: dict[str, Any] = {}
        if compose_content:
            plan = _parse_compose_plan(compose_content)
        if project_name is not None:
            clear_cache()  # a rename changes what names resolve to
        return await propose_operation(
            action="update_project",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            method="PATCH",
            body=payload,
            env_id=env_id,
            agent_token=agent_token,
            warning="Compose update is a high-risk operation. "
            f"This will update project '{ref.name or ref.id}' and may mutate networks, volumes, "
            "env, images, and restart policies. Verify the plan, then call confirm_operation() with the token.",
            extra={"risk_level": "high", "plan": plan, **_named(ref.name)},
        )

    @mcp.tool()
    @handle_api_errors
    async def get_project_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get counts of Compose projects in the given environment."""
        return await api_request("GET", agent_path(env_id, "projects", "counts"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def project_down(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Take a Compose project down (stop and remove containers). project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        return await propose_operation(
            action="project_down",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            params={"action": "down"},
            env_id=env_id,
            agent_token=agent_token,
            extra=_named(ref.name),
        )

    @mcp.tool()
    @handle_api_errors
    async def restart_project(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Restart a Compose project. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        # An empty services list (i.e. no ``services`` query parameter) targets
        # every service in the project.
        return await propose_operation(
            action="restart_project",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            params={"action": "restart"},
            env_id=env_id,
            agent_token=agent_token,
            extra=_named(ref.name),
        )

    @mcp.tool()
    @handle_api_errors
    async def build_project(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Build a Compose project's images. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id, "build"),
            stream=True,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def archive_project(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Archive a Compose project. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id),
            params={"action": "archive"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def unarchive_project(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Unarchive a Compose project. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id),
            params={"action": "unarchive"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def pull_project_images(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Pull images for a Compose project without redeploying it. project: name or UUID.

        To pull and redeploy in one confirmed operation, use update_project_images.
        """
        ref = await resolve_project(project, env_id, agent_token)
        # Empty ProjectDeployOptions: the ``pull`` action is itself the
        # instruction to pull, so leave the policy to the server/project
        # rather than forcing ``"always"`` over a policy the user chose.
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id, "deploy"),
            params={"action": "pull"},
            json={},
            stream=True,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_project_compose(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the Compose file content for a project. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        result = await api_request("GET", agent_path(env_id, "projects", ref.id, "compose"), agent_token=agent_token)
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    @handle_api_errors
    async def get_project_file(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the project file content for a Compose project. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        result = await api_request(
            "GET",
            agent_path(env_id, "projects", ref.id, "workspace", "file"),
            agent_token=agent_token,
        )
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    @handle_api_errors
    async def update_project_services(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Update services of a Compose project from the current compose config. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        # No ``services`` query parameter: the action targets every service.
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id),
            params={"action": "updateservices"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_project_runtime(project: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the runtime info (services, containers, status) for a Compose project. project: name or UUID."""
        ref = await resolve_project(project, env_id, agent_token)
        return await api_request("GET", agent_path(env_id, "projects", ref.id, "runtime"), agent_token=agent_token)
