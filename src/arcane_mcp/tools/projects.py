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
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ..client import agent_path, api_request, handle_api_errors, try_api_request
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, fetch_list, nested
from ..resolve import MAX_CANDIDATES, check_reference, is_uuid, lookup_project, project_summary, rank_suggestions, resolve_project
from ..safety import ToolClass, propose_operation
from ..workflows import UPDATE_PROJECT_IMAGES, poll_interval, service_images, tag_updates, update_timeout

UpdateStatus = Literal["has_update", "up_to_date", "error", "not_pulled", "unknown"]

#: A project reference; the description is part of every project tool's schema.
Project = Annotated[str, Field(description="Project name or UUID.")]

_FILTERS_HINT = "Filters: search, status, updates, name, tags, label, archived."
#: Statuses that mean "the server does not accept this query parameter".
_REJECTED = (400, 422)


def _update_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Compact project plus the image refs that have an update (``projects_with_updates``)."""
    out = project_summary(item)
    refs = nested(item, "updateInfo", "updatedImageRefs")
    if isinstance(refs, list) and refs:
        out["updatedImages"] = refs[:10]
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


def _record(body: Any) -> dict[str, Any]:
    """The object inside Arcane's ``{success, data}`` envelope (or the body itself); ``{}`` for anything else."""
    record = body.get("data", body) if isinstance(body, dict) else None
    return record if isinstance(record, dict) else {}


def _named(name: str | None) -> dict[str, Any]:
    """``{"project_name": name}`` for a proposal, when the name is known."""
    return {"project_name": name} if name else {}


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_projects(
        env_id: str = "0",
        search: Annotated[
            str | None,
            Field(description="Substring of the name, directory, path, status or a tag (case-sensitive if Arcane uses PostgreSQL)."),
        ] = None,
        status: Annotated[str | None, Field(description='running, stopped or "partially running"; comma-separated.')] = None,
        updates: Annotated[UpdateStatus | None, Field(description="Image update state; has_update = newer images exist.")] = None,
        name: Annotated[str | None, Field(description="Exact, case-sensitive project name; comma-separated.")] = None,
        tags: Annotated[str | None, Field(description="Tag names, comma-separated (any of them).")] = None,
        label: Annotated[str | None, Field(description='Label of a running service container, "key" or "key=value".')] = None,
        archived: Annotated[
            Literal["true", "all"] | None, Field(description="true: only archived; all: include archived (hidden by default).")
        ] = None,
        sort: Annotated[str | None, Field(description="Sort column, e.g. name or status.")] = None,
        order: Order = None,
        limit: Limit = DEFAULT_LIMIT,
        start: Start = 0,
        detail: Detail = False,
        agent_token: str | None = None,
    ) -> Any:
        """List Compose projects (compact: id, name, status, hasUpdate, updateStatus, serviceCount, runningCount).

        For one project's id use find_project; for pending updates use projects_with_updates.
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
    async def find_project(
        name: Annotated[str, Field(description="Project name, part of it, or a UUID.")],
        env_id: str = "0",
        agent_token: str | None = None,
    ) -> Any:
        """Find a project by name and get its id; exact matches first, close names as suggestions when nothing matches."""
        check_reference(name)
        if is_uuid(name):
            body, error = await try_api_request("GET", agent_path(env_id, "projects", name.lower()), agent_token=agent_token)
            if error is None:
                return {"query": name, "count": 1, "matches": [{**project_summary(_record(body)), "match": "exact"}]}
            if error.get("status_code") != 404:
                return error
            # No project has this ID; a project may still be *named* like a UUID.

        found = await lookup_project(name, env_id, agent_token, thorough=True)
        matches = [{**project_summary(row), "match": "exact"} for row in (*found.by_name, *found.by_search, *found.by_scan)]
        matches += [{**project_summary(row), "match": "compose-label"} for row in found.by_label]
        matches += [{**project_summary(row), "match": "search"} for row in found.related]
        result: dict[str, Any] = {"query": name, "count": len(matches), "matches": matches[:MAX_CANDIDATES]}
        if len(matches) > MAX_CANDIDATES:
            result["hint"] = (
                f"Showing the first {MAX_CANDIDATES} of {len(matches)} matches; use a longer search term or list_projects(search=...)."
            )
        elif found.incomplete:
            result["hint"] = "More projects matched than were read; another project with this name may exist. Use a longer search term."
        if not matches:
            result["suggestions"] = [project_summary(row) for row in rank_suggestions(name, found.scanned)]
            result["hint"] = (
                f"No project name, directory name or compose project name contains {name!r}. "
                "Arcane has no name prefix rule: a name like 'ar-sync-in' may be a compose project or network name. "
                "Try a shorter, distinctive part of the name, or list_projects."
            )
        return result

    @mcp.tool()
    @handle_api_errors
    async def projects_with_updates(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List the projects that have an image update available (compact, with ids and updatedImages).

        Update one with update_project_images; items marked isDiscovered are not managed by Arcane and cannot be updated.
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
    async def update_project_images(
        project: Project,
        env_id: str = "0",
        wait: Annotated[bool, Field(description="true: poll until the project is running again (default 300 s at most).")] = True,
        agent_token: str | None = None,
    ) -> Any:
        """Update a project to the newest images: pull, redeploy, wait until it runs again; returns a before/after summary.

        One confirmation covers all steps; a failed pull stops before anything is recreated.
        """
        ref = await resolve_project(project, env_id, agent_token, fresh=True)
        # This GET is also what verifies a UUID: an unknown project fails here, before a token exists.
        body = await api_request("GET", agent_path(env_id, "projects", ref.id, "updates"), agent_token=agent_token)
        current = _record(body)
        name = ref.name or current.get("name")
        timeout = update_timeout()
        steps = ["pull images (a failure stops here; nothing is recreated)", "redeploy (recreate containers on the pulled images)"]
        if wait:
            steps.append(f"wait until running and no update pending (at most {timeout:g} s, polling every {poll_interval():g} s)")
        services = service_images({}, current)
        plan: dict[str, Any] = {
            "steps": steps,
            "status": current.get("status"),
            "updateStatus": nested(current, "updateInfo", "status"),
            "services": services,
            "duration": "pull and redeploy take as long as the images need"
            + (f", then up to {timeout:g} s of waiting; progress notifications are sent meanwhile" if wait else "")
            + ". For a client with a short request timeout use wait=False and check with get_project_runtime.",
        }
        new_tags = tag_updates(services)
        if new_tags:
            plan["not_applied"] = new_tags
            plan["note"] = (
                "The updates listed in not_applied are new tags; pull + redeploy keeps the tag in the compose file. "
                "update_project_services rewrites the compose file to the new tags and recreates those services."
            )
        return await propose_operation(
            action="update_project_images",
            target=ref.id,
            executor=UPDATE_PROJECT_IMAGES,
            executor_args={"project_id": ref.id, "project_name": name, "env_id": env_id, "wait": wait, "agent_token": agent_token},
            env_id=env_id,
            agent_token=agent_token,
            warning=f"This pulls new images for project '{name or ref.id}' and recreates its containers. "
            "Review the plan, then call confirm_operation(token=...) once to run all steps.",
            extra={"project": {"id": ref.id, "name": name}, "plan": plan},
        )

    @mcp.tool()
    @handle_api_errors
    async def get_project(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get details of a specific Compose project."""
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
    async def redeploy_project(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Redeploy a Compose project: pull images, rebuild, recreate its containers; returns the action log."""
        ref = await resolve_project(project, env_id, agent_token, fresh=True)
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
    async def remove_project(
        project: Project,
        env_id: str = "0",
        remove_files: Annotated[
            bool, Field(description="Also delete the project directory on disk (compose file, .env, any data kept in it).")
        ] = False,
        remove_volumes: Annotated[bool, Field(description="Also delete the project's named volumes.")] = False,
        agent_token: str | None = None,
    ) -> Any:
        """Remove a Compose project: compose down, then delete it from Arcane. Files and volumes stay unless asked for."""
        ref = await resolve_project(project, env_id, agent_token, fresh=True, verify=True)
        # Always send both flags: without a body Arcane defaults removeFiles to
        # TRUE (project/handler.go DestroyProject, `.OrElse(true)`) and deletes
        # the whole project directory.
        also = [what for what, wanted in (("its directory on disk", remove_files), ("its named volumes", remove_volumes)) if wanted]
        label = f"'{ref.name}' ({ref.id})" if ref.name else ref.id
        return await propose_operation(
            action="remove_project",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            method="DELETE",
            body={"removeFiles": remove_files, "removeVolumes": remove_volumes},
            env_id=env_id,
            agent_token=agent_token,
            warning=f"Destructive operation: stops and removes the containers of project {label} and deletes the project from Arcane"
            + (f", AND DELETES {' and '.join(also)}" if also else "; its files on disk and its volumes are kept")
            + ". Call confirm_operation(token=...) to proceed.",
            extra={**_named(ref.name), "remove_files": remove_files, "remove_volumes": remove_volumes},
        )

    @mcp.tool()
    @handle_api_errors
    async def update_project(
        project: Project,
        env_id: str = "0",
        agent_token: str | None = None,
        compose_content: str | None = None,
        project_name: str | None = None,
    ) -> Any:
        """Update a Compose project's configuration (compose content and/or name)."""
        payload: dict[str, Any] = {}
        if compose_content is not None:
            payload["composeContent"] = compose_content
        if project_name is not None:
            payload["name"] = project_name
        if not payload:
            return {"warning": "No update payload provided. Pass compose_content or project_name to update."}
        ref = await resolve_project(project, env_id, agent_token, fresh=True, verify=True)
        plan: dict[str, Any] = {}
        if compose_content:
            plan = _parse_compose_plan(compose_content)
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
    async def project_down(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Take a Compose project down (stop and remove containers)."""
        ref = await resolve_project(project, env_id, agent_token, fresh=True, verify=True)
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
    async def restart_project(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Restart a Compose project."""
        ref = await resolve_project(project, env_id, agent_token, fresh=True, verify=True)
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
    async def build_project(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Build a Compose project's images."""
        ref = await resolve_project(project, env_id, agent_token, fresh=True)
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id, "build"),
            stream=True,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def archive_project(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Archive a Compose project."""
        ref = await resolve_project(project, env_id, agent_token, fresh=True)
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id),
            params={"action": "archive"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def unarchive_project(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Unarchive a Compose project."""
        ref = await resolve_project(project, env_id, agent_token, fresh=True)
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id),
            params={"action": "unarchive"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def pull_project_images(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Pull images for a Compose project without redeploying it.

        To pull and redeploy in one confirmed operation, use update_project_images.
        """
        ref = await resolve_project(project, env_id, agent_token, fresh=True)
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
    async def get_project_compose(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the Compose file content for a project."""
        ref = await resolve_project(project, env_id, agent_token)
        result = await api_request("GET", agent_path(env_id, "projects", ref.id, "compose"), agent_token=agent_token)
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    @handle_api_errors
    async def get_project_file(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the project file content for a Compose project."""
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
    async def update_project_services(
        project: Project,
        env_id: str = "0",
        services: Annotated[list[str] | None, Field(description="Service names to update; omit for every service.")] = None,
        agent_token: str | None = None,
    ) -> Any:
        """Apply available image updates: may REWRITE image tags in the compose file, then pulls and recreates the services.

        Arcane's own "update" action (covers new-tag updates). To re-pull the tags the compose file names, use update_project_images.
        """
        ref = await resolve_project(project, env_id, agent_token, fresh=True)
        # handler.go "updateservices": UpdateProjectServices(..., DiscoverTags: true) looks up
        # newer tags, saves them into the compose file, pulls and recreates.
        # No ``services`` query parameter targets every service.
        params: dict[str, Any] = {"action": "updateservices"}
        if services:
            params["services"] = services
        return await api_request("POST", agent_path(env_id, "projects", ref.id), params=params, agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_project_runtime(project: Project, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the runtime info (services, containers, status) for a Compose project."""
        ref = await resolve_project(project, env_id, agent_token)
        return await api_request("GET", agent_path(env_id, "projects", ref.id, "runtime"), agent_token=agent_token)
