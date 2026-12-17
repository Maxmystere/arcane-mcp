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

from ..client import DEFAULT_ENV_ID, ToolFailure, agent_path, api_request, try_api_request
from ..compose import changes_text, compose_diff, compose_plan, env_changes_text, env_diff, risks_text
from ..listing import DEFAULT_LIMIT, Detail, Limit, Order, Start, clip, fetch_list, nested
from ..resolve import (
    MAX_CANDIDATES,
    ProjectRef,
    check_reference,
    is_uuid,
    lookup_project,
    project_summary,
    rank_suggestions,
    resolve_project,
)
from ..safety import RevealSecrets, propose_operation, refuse_masked_content, secret_bearing_result, tool
from ..workflows import (
    PROJECT_UP,
    REDEPLOY_PROJECT,
    UPDATE_PROJECT_IMAGES,
    action_summary,
    poll_interval,
    service_images,
    tag_updates,
    update_timeout,
)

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


def _record(body: Any) -> dict[str, Any]:
    """The object inside Arcane's ``{success, data}`` envelope (or the body itself); ``{}`` for anything else."""
    record = body.get("data", body) if isinstance(body, dict) else None
    return record if isinstance(record, dict) else {}


def _named(name: str | None) -> dict[str, Any]:
    """``{"project_name": name}`` for a proposal, when the name is known."""
    return {"project_name": name} if name else {}


def _label(ref: ProjectRef) -> str:
    """``'radarr' (<uuid>)`` — how a warning names the project."""
    return f"'{clip(ref.name, 80)}' ({ref.id})" if ref.name else ref.id


#: Longest project name this server passes on.  Arcane has no documented limit; a name is a directory
#: name and a compose project name, and it is shown to whoever approves the operation.
MAX_PROJECT_NAME = 100


def _checked_name(name: str) -> str:
    """``name`` if it can be a project name; refused before anything is proposed otherwise.

    The name is part of the text a person approves.  A name of several lines
    could write lines of its own into that text ("risk_level: low"), a very
    long one could push the real ones out — so neither gets that far.
    """
    if not name.strip() or len(name) > MAX_PROJECT_NAME or not name.isprintable():
        raise ToolFailure(
            f"project_name must be 1 to {MAX_PROJECT_NAME} printable characters on one line (got {len(name)} characters).",
            hint="Nothing was sent. Use a short name such as 'radarr'.",
        )
    return name


def _risk_sentence(plan: dict[str, Any]) -> str:
    high = sum(1 for risk in plan["risks"] if risk.endswith("[high]"))
    if high:
        return (
            f" The compose file has {high} HIGH-RISK setting(s) that give a container control over the host; read 'risks' before approving."
        )
    return ""


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def list_projects(
        env_id: str = DEFAULT_ENV_ID,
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
        )

    @tool(mcp)
    async def find_project(
        name: Annotated[str, Field(description="Project name, part of it, or a UUID.")],
        env_id: str = DEFAULT_ENV_ID,
    ) -> Any:
        """Find a project by name and get its id; exact matches first, close names as suggestions when nothing matches."""
        check_reference(name)
        if is_uuid(name):
            body, error = await try_api_request("GET", agent_path(env_id, "projects", name.lower()))
            if error is None:
                return {"query": name, "count": 1, "matches": [{**project_summary(_record(body)), "match": "exact"}]}
            if error.status_code != 404:
                raise error
            # No project has this ID; a project may still be *named* like a UUID.

        found = await lookup_project(name, env_id, thorough=True)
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

    @tool(mcp)
    async def projects_with_updates(env_id: str = DEFAULT_ENV_ID) -> Any:
        """List the projects that have an image update available (compact, with ids and updatedImages).

        Update one with update_project_images; items marked isDiscovered are not managed by Arcane and cannot be updated.
        """
        path = agent_path(env_id, "projects")
        body, error = await try_api_request("GET", path, params={"updates": "has_update", "start": 0, "limit": 100})
        if error is None:
            data = body.get("data") if isinstance(body, dict) else body
            rows = [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
            more = bool(nested(body, "pagination", "hasNextPage"))
            filtered = "server"
        elif error.status_code in _REJECTED:
            # The server does not know the filter: fetch the projects and filter here.
            result = await fetch_list(path, limit=500, detail=True, apply_budget=False)
            rows = [row for row in result["items"] if isinstance(row, dict) and nested(row, "updateInfo", "hasUpdate") is True]
            more = bool(result.get("has_more"))
            filtered = "client"
        else:
            raise error
        out: dict[str, Any] = {
            "count": len(rows),
            "has_more": more,
            "filtered": filtered,
            "items": [_update_summary(row) for row in rows],
        }
        if more:
            out["hint"] = "More projects have updates than fit in one page; use list_projects(updates='has_update', start=...)."
        return out

    @tool(mcp)
    async def update_project_images(
        project: Project,
        env_id: str = DEFAULT_ENV_ID,
        wait: Annotated[bool, Field(description="true: poll until the project is running again (default 300 s at most).")] = True,
    ) -> Any:
        """Update a project to the newest images: pull, redeploy, wait until it runs again; returns a before/after summary.

        One confirmation covers all steps; a failed pull stops before anything is recreated.
        """
        ref = await resolve_project(project, env_id, fresh=True)
        # This GET is also what verifies a UUID: an unknown project fails here, before a token exists.
        body = await api_request("GET", agent_path(env_id, "projects", ref.id, "updates"))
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
            executor_args={"project_id": ref.id, "project_name": name, "env_id": env_id, "wait": wait},
            env_id=env_id,
            warning=f"This pulls new images for project '{clip(name or ref.id, 80)}' and recreates its containers (all steps in one run).",
            extra={**_named(name), "plan": plan},
        )

    @tool(mcp)
    async def get_project(project: Project, env_id: str = DEFAULT_ENV_ID, reveal_secrets: RevealSecrets = False) -> Any:
        """Get one Compose project: status, services, compose and .env content. Secret-looking values are redacted."""
        ref = await resolve_project(project, env_id)
        result = await api_request("GET", agent_path(env_id, "projects", ref.id))
        return secret_bearing_result(result, reveal=reveal_secrets, action="get_project", target=ref.id, env_id=env_id)

    @tool(mcp)
    async def deploy_project(
        compose_content: Annotated[str, Field(description="The complete compose file (YAML).")],
        project_name: Annotated[str, Field(description="Name of the new project.")],
        env_id: str = DEFAULT_ENV_ID,
    ) -> Any:
        """Create a new Compose project from compose content; it is created stopped — start it with project_up.

        Asks for confirmation with a plan of the services, images and risky settings; invalid YAML is refused.
        """
        # Checked and parsed before anything else: a bad file raises here, so nothing is proposed, asked or sent.
        refuse_masked_content(compose_content, "compose file")
        _checked_name(project_name)
        plan = compose_plan(compose_content)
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
            encoding="multipart",
            # project/service.go CreateProject: writes the project directory, Status: stopped; nothing is started.
            warning=f"Creates project '{project_name}' with {plan['service_count']} service(s) on the Arcane host. "
            "Nothing is started by this step, but the next deploy runs exactly this file." + _risk_sentence(plan),
            extra={"risk_level": plan["risk_level"], "risks": risks_text(plan), "plan": plan},
        )

    @tool(mcp)
    async def redeploy_project(project: Project, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Redeploy a Compose project (pull images, rebuild, recreate its containers) and return a short summary.

        Asks for confirmation.
        """
        ref = await resolve_project(project, env_id, fresh=True, verify=True)
        return await propose_operation(
            action="redeploy_project",
            target=ref.id,
            executor=REDEPLOY_PROJECT,
            executor_args={"project_id": ref.id, "project_name": ref.name, "env_id": env_id},
            env_id=env_id,
            warning=f"Recreates every container of project {_label(ref)}: its services are down while images are pulled, "
            "built and the containers are replaced. Data outside volumes is lost with the old containers.",
            extra=_named(ref.name),
        )

    @tool(mcp)
    async def remove_project(
        project: Project,
        env_id: str = DEFAULT_ENV_ID,
        remove_files: Annotated[
            bool, Field(description="Also delete the project directory on disk (compose file, .env, any data kept in it).")
        ] = False,
        remove_volumes: Annotated[bool, Field(description="Also delete the project's named volumes.")] = False,
    ) -> Any:
        """Remove a Compose project: compose down, then delete it from Arcane. Files and volumes stay unless asked for."""
        ref = await resolve_project(project, env_id, fresh=True, verify=True)
        # Always send both flags: without a body Arcane defaults removeFiles to
        # TRUE (project/handler.go DestroyProject, `.OrElse(true)`) and deletes
        # the whole project directory.
        also = [what for what, wanted in (("its directory on disk", remove_files), ("its named volumes", remove_volumes)) if wanted]
        label = _label(ref)
        return await propose_operation(
            action="remove_project",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            method="DELETE",
            body={"removeFiles": remove_files, "removeVolumes": remove_volumes},
            env_id=env_id,
            warning=f"Destructive operation: stops and removes the containers of project {label} and deletes the project from Arcane"
            + (f", AND DELETES {' and '.join(also)}" if also else "; its files on disk and its volumes are kept")
            + ".",
            extra={**_named(ref.name), "remove_files": remove_files, "remove_volumes": remove_volumes},
        )

    @tool(mcp)
    async def update_project(
        project: Project,
        env_id: str = DEFAULT_ENV_ID,
        compose_content: Annotated[
            str | None, Field(description="The complete new compose file (YAML); it replaces the current one.")
        ] = None,
        env_content: Annotated[
            str | None, Field(description="The complete new .env file (NAME=value lines); it replaces the current one.")
        ] = None,
        project_name: Annotated[str | None, Field(description="New project name (Arcane only renames a stopped project).")] = None,
    ) -> Any:
        """Replace a project's compose file and/or .env file, or rename it; containers change only at the next project_up.

        Asks for confirmation with the risky settings and a diff against the current files; invalid YAML is refused.
        """
        if compose_content is None and env_content is None and project_name is None:
            raise ValueError("Nothing to update: pass compose_content, env_content and/or project_name.")
        # Checked and parsed before any request: a bad file raises here, so nothing is proposed, asked or sent.
        refuse_masked_content(compose_content, "compose file")
        refuse_masked_content(env_content, ".env file")
        if project_name is not None:
            _checked_name(project_name)
        plan = compose_plan(compose_content) if compose_content is not None else None
        ref = await resolve_project(project, env_id, fresh=True, verify=True)
        payload: dict[str, Any] = {}
        extra: dict[str, Any] = dict(_named(ref.name))
        parts: list[str] = []
        files: list[str] = []
        changes: list[str] = []
        if project_name is not None:
            payload["name"] = project_name
            extra["rename"] = {"from": ref.name, "to": project_name}
            parts.append(f"renames it to '{project_name}'")
        current: dict[str, Any] | None = None
        if compose_content is not None or env_content is not None:
            # One read for both comparisons: the compose view carries composeContent and envContent
            # (project/handler.go GetProjectCompose: IncludeComposeContent, IncludeEnvState).
            body, failure = await try_api_request("GET", agent_path(env_id, "projects", ref.id, "compose"))
            current = _record(body) if failure is None else None
        if compose_content is not None and plan is not None:
            payload["composeContent"] = compose_content
            was = current.get("composeContent") if current is not None else None
            diff = compose_diff(was if isinstance(was, str) else None, compose_content)
            changes.append(changes_text(diff))
            extra.update({"risk_level": plan["risk_level"], "risks": risks_text(plan)})
            extra["plan"] = {"changes": {key: value for key, value in diff.items() if key != "diff"}, **plan}
            if diff.get("diff"):
                extra["diff"] = diff["diff"]
            files.append("compose file")
        if env_content is not None:
            # PATCH applies only the submitted fields (handler.go UpdateProject: SubmittedFields), so
            # envContent alone leaves the compose file as it is, and the other way round.
            payload["envContent"] = env_content
            # No .env file is an empty one: the field is omitted from the answer then.
            env_was = (current.get("envContent") or "") if current is not None else None
            env_changes = env_diff(env_was if isinstance(env_was, str) else None, env_content)
            changes.append(".env: " + env_changes_text(env_changes))
            extra["env"] = {key: value for key, value in env_changes.items() if key != "diff"}
            if env_changes.get("diff"):
                extra["env_diff"] = env_changes["diff"]
            files.append(".env file")
        if changes:
            extra["changes"] = "; ".join(changes)
        if files:
            parts.insert(
                0, f"OVERWRITES its {' and its '.join(files)} (the current {'files are' if len(files) > 1 else 'file is'} not kept)"
            )
        # project/service.go UpdateProject only writes the files; nothing is restarted.
        return await propose_operation(
            action="update_project",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            method="PATCH",
            body=payload,
            env_id=env_id,
            warning=f"Updates project {_label(ref)}: {' and '.join(parts)}. "
            "Running containers are not touched until the project is redeployed (project_up applies the files too)."
            + (_risk_sentence(plan) if plan is not None else ""),
            extra=extra,
        )

    @tool(mcp)
    async def get_project_counts(env_id: str = DEFAULT_ENV_ID) -> Any:
        """Get counts of Compose projects in the given environment."""
        return await api_request("GET", agent_path(env_id, "projects", "counts"))

    @tool(mcp)
    async def project_down(project: Project, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Take a Compose project down: stop and remove its containers and networks (volumes and files stay). Asks for confirmation."""
        ref = await resolve_project(project, env_id, fresh=True, verify=True)
        return await propose_operation(
            action="project_down",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            params={"action": "down"},
            env_id=env_id,
            warning=f"Takes project {_label(ref)} down: its containers and networks are removed and its services stop. "
            "Volumes and the compose file are kept; project_up brings it back.",
            extra=_named(ref.name),
        )

    @tool(mcp)
    async def project_up(project: Project, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Start a Compose project (compose up): create and start its containers, replacing those whose configuration changed.

        Asks for confirmation; returns a short summary (activityId, last log lines).
        """
        ref = await resolve_project(project, env_id, fresh=True, verify=True)
        return await propose_operation(
            action="project_up",
            target=ref.id,
            executor=PROJECT_UP,
            executor_args={"project_id": ref.id, "project_name": ref.name, "env_id": env_id},
            env_id=env_id,
            warning=f"Brings project {_label(ref)} up with its compose file as it is now: missing containers are created and "
            "started, and a container whose configuration or image differs from the file is REPLACED (data outside volumes "
            "is lost with it). Images are only pulled when missing.",
            extra=_named(ref.name),
        )

    @tool(mcp)
    async def restart_project(project: Project, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Restart a Compose project's containers (no pull, nothing recreated). Asks for confirmation."""
        ref = await resolve_project(project, env_id, fresh=True, verify=True)
        # An empty services list (i.e. no ``services`` query parameter) targets
        # every service in the project.
        return await propose_operation(
            action="restart_project",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            params={"action": "restart"},
            env_id=env_id,
            warning=f"Restarts every service container of project {_label(ref)}; its services are briefly unavailable. "
            "Nothing is recreated.",
            extra=_named(ref.name),
        )

    @tool(mcp)
    async def build_project(project: Project, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Build a Compose project's images without recreating containers; returns a short summary (activityId, last log lines)."""
        ref = await resolve_project(project, env_id, fresh=True)
        result = await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id, "build"),
            stream=True,
        )
        return action_summary("build_project", ref.id, ref.name, result)

    @tool(mcp)
    async def archive_project(project: Project, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Archive a Compose project."""
        ref = await resolve_project(project, env_id, fresh=True)
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id),
            params={"action": "archive"},
        )

    @tool(mcp)
    async def unarchive_project(project: Project, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Unarchive a Compose project."""
        ref = await resolve_project(project, env_id, fresh=True)
        return await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id),
            params={"action": "unarchive"},
        )

    @tool(mcp)
    async def pull_project_images(project: Project, env_id: str = DEFAULT_ENV_ID) -> Any:
        """Pull a Compose project's images without recreating anything; returns a short summary (activityId, last log lines).

        Running containers keep their old image until redeploy_project; update_project_images does both.
        """
        ref = await resolve_project(project, env_id, fresh=True)
        # Empty ProjectDeployOptions: the ``pull`` action is itself the
        # instruction to pull, so leave the policy to the server/project
        # rather than forcing ``"always"`` over a policy the user chose.
        result = await api_request(
            "POST",
            agent_path(env_id, "projects", ref.id, "deploy"),
            params={"action": "pull"},
            json={},
            stream=True,
        )
        return action_summary("pull_project_images", ref.id, ref.name, result)

    @tool(mcp)
    async def get_project_compose(project: Project, env_id: str = DEFAULT_ENV_ID, reveal_secrets: RevealSecrets = False) -> Any:
        """Get a project's compose file. Secret-looking values are redacted: use reveal_secrets=true to edit and save it."""
        ref = await resolve_project(project, env_id)
        result = await api_request("GET", agent_path(env_id, "projects", ref.id, "compose"))
        return secret_bearing_result(result, reveal=reveal_secrets, action="get_project_compose", target=ref.id, env_id=env_id)

    @tool(mcp)
    async def get_project_file(
        project: Project,
        path: Annotated[
            str, Field(description='File path inside the project directory, e.g. "config/app.yml"; not the compose or .env file.')
        ],
        env_id: str = DEFAULT_ENV_ID,
        reveal_secrets: RevealSecrets = False,
    ) -> Any:
        """Read one file of a project's directory (its workspace). Secret-looking values are redacted."""
        ref = await resolve_project(project, env_id)
        # ``relativePath`` names the file; without it the path is the project directory itself and Arcane
        # answers 400 "workspace path is a directory" (project/children/workspace/service.go File).
        result = await api_request(
            "GET",
            agent_path(env_id, "projects", ref.id, "workspace", "file"),
            params={"relativePath": path},
        )
        return secret_bearing_result(result, reveal=reveal_secrets, action="get_project_file", target=ref.id, env_id=env_id)

    @tool(mcp)
    async def update_project_services(
        project: Project,
        env_id: str = DEFAULT_ENV_ID,
        services: Annotated[list[str] | None, Field(description="Service names to update; omit for every service.")] = None,
    ) -> Any:
        """Apply available image updates, new tags included: may REWRITE image tags in the compose file, then pulls and recreates.

        Asks for confirmation.
        """
        ref = await resolve_project(project, env_id, fresh=True)
        # This GET is also what verifies a UUID: an unknown project fails here, before anything is proposed.
        body = await api_request("GET", agent_path(env_id, "projects", ref.id, "updates"))
        current = _record(body)
        name = ref.name or current.get("name")
        images = service_images({}, current)
        wanted = [str(service) for service in services] if services else sorted(images)
        pending = {service: images[service] for service in wanted if images.get(service, {}).get("hasUpdate") is True}
        plan: dict[str, Any] = {
            "steps": [
                "look up newer tags and write them into the compose file",
                "pull the images",
                "recreate the updated services",
            ],
            "services": wanted if services else "all",
            "pending_updates": pending,
        }
        unknown = [service for service in wanted if services and images and service not in images]
        if unknown:
            plan["unknown_services"] = unknown
        if not pending:
            plan["note"] = "Arcane's last check lists no pending update for these services; the action may change nothing."
        # handler.go "updateservices": UpdateProjectServices(..., DiscoverTags: true) looks up
        # newer tags, saves them into the compose file, pulls and recreates.
        # No ``services`` query parameter targets every service.
        params: dict[str, Any] = {"action": "updateservices"}
        if services:
            params["services"] = services
        scope = f"service(s) {', '.join(wanted)}" if services else "every service with an update"
        return await propose_operation(
            action="update_project_services",
            target=ref.id,
            endpoint=agent_path(env_id, "projects", ref.id),
            params=params,
            env_id=env_id,
            warning=f"Updates {scope} of project '{clip(name or ref.id, 80)}': Arcane may REWRITE image tags in the compose file, "
            "then pulls the images and recreates those containers. The old tags are not kept anywhere.",
            extra={**_named(name), "plan": plan},
        )

    @tool(mcp)
    async def get_project_runtime(project: Project, env_id: str = DEFAULT_ENV_ID, reveal_secrets: RevealSecrets = False) -> Any:
        """Get the runtime info (services, containers, status) for a Compose project. Secret-looking values are redacted."""
        ref = await resolve_project(project, env_id)
        result = await api_request("GET", agent_path(env_id, "projects", ref.id, "runtime"))
        return secret_bearing_result(result, reveal=reveal_secrets, action="get_project_runtime", target=ref.id, env_id=env_id)
