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
from typing import Any

from fastmcp import FastMCP

from ..client import agent_path, api_request, handle_api_errors, paginate_all
from ..safety import ToolClass, propose_operation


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


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    @handle_api_errors
    async def list_projects(env_id: str = "0", agent_token: str | None = None) -> Any:
        """List all Compose projects in the given environment."""
        return await paginate_all(agent_path(env_id, "projects"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def get_project(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get details of a specific Compose project."""
        return await api_request("GET", agent_path(env_id, "projects", project_id), agent_token=agent_token)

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
    async def redeploy_project(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Redeploy a Compose project."""
        # build=true: a "redeploy" that skips the build would serve a stale
        # image, which is what the upstream GitOps sync avoids too.
        return await api_request(
            "POST",
            agent_path(env_id, "projects", project_id, "deploy"),
            params={"action": "redeploy"},
            json={"build": True},
            stream=True,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def remove_project(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Remove a Compose project."""
        return await propose_operation(
            action="remove_project",
            target=project_id,
            endpoint=agent_path(env_id, "projects", project_id),
            method="DELETE",
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def update_project(
        project_id: str,
        env_id: str = "0",
        agent_token: str | None = None,
        compose_content: str | None = None,
        project_name: str | None = None,
    ) -> Any:
        """Update a Compose project's configuration."""
        payload: dict[str, Any] = {}
        if compose_content is not None:
            payload["composeContent"] = compose_content
        if project_name is not None:
            payload["name"] = project_name
        if not payload:
            return {"warning": "No update payload provided. Pass compose_content or project_name to update."}
        plan: dict[str, Any] = {}
        if compose_content:
            plan = _parse_compose_plan(compose_content)
        return await propose_operation(
            action="update_project",
            target=project_id,
            endpoint=agent_path(env_id, "projects", project_id),
            method="PATCH",
            body=payload,
            env_id=env_id,
            agent_token=agent_token,
            warning="Compose update is a high-risk operation. "
            f"This will update project '{project_id}' and may mutate networks, volumes, "
            "env, images, and restart policies. Verify the plan, then call confirm_operation() with the token.",
            extra={"risk_level": "high", "plan": plan},
        )

    @mcp.tool()
    @handle_api_errors
    async def get_project_counts(env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get counts of Compose projects in the given environment."""
        return await api_request("GET", agent_path(env_id, "projects", "counts"), agent_token=agent_token)

    @mcp.tool()
    @handle_api_errors
    async def project_down(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Take a Compose project down (stop and remove containers)."""
        return await propose_operation(
            action="project_down",
            target=project_id,
            endpoint=agent_path(env_id, "projects", project_id),
            params={"action": "down"},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def restart_project(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Restart a Compose project."""
        # An empty services list (i.e. no ``services`` query parameter) targets
        # every service in the project.
        return await propose_operation(
            action="restart_project",
            target=project_id,
            endpoint=agent_path(env_id, "projects", project_id),
            params={"action": "restart"},
            env_id=env_id,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def build_project(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Build a Compose project's images."""
        return await api_request(
            "POST",
            agent_path(env_id, "projects", project_id, "build"),
            stream=True,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def archive_project(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Archive a Compose project."""
        return await api_request(
            "POST",
            agent_path(env_id, "projects", project_id),
            params={"action": "archive"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def unarchive_project(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Unarchive a Compose project."""
        return await api_request(
            "POST",
            agent_path(env_id, "projects", project_id),
            params={"action": "unarchive"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def pull_project_images(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Pull images for a Compose project."""
        # Empty ProjectDeployOptions: the ``pull`` action is itself the
        # instruction to pull, so leave the policy to the server/project
        # rather than forcing ``"always"`` over a policy the user chose.
        return await api_request(
            "POST",
            agent_path(env_id, "projects", project_id, "deploy"),
            params={"action": "pull"},
            json={},
            stream=True,
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_project_compose(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the Compose file content for a project."""
        result = await api_request("GET", agent_path(env_id, "projects", project_id, "compose"), agent_token=agent_token)
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    @handle_api_errors
    async def get_project_file(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the project file content for a Compose project."""
        result = await api_request(
            "GET",
            agent_path(env_id, "projects", project_id, "workspace", "file"),
            agent_token=agent_token,
        )
        return {
            "classification": ToolClass.CREDENTIAL_SENSITIVE,
            "warning": "This response may contain sensitive data (env vars, secrets, config). Handle with care.",
            "data": result,
        }

    @mcp.tool()
    @handle_api_errors
    async def update_project_services(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Update services of a Compose project from the current compose config."""
        # No ``services`` query parameter: the action targets every service.
        return await api_request(
            "POST",
            agent_path(env_id, "projects", project_id),
            params={"action": "updateservices"},
            agent_token=agent_token,
        )

    @mcp.tool()
    @handle_api_errors
    async def get_project_runtime(project_id: str, env_id: str = "0", agent_token: str | None = None) -> Any:
        """Get the runtime info for a Compose project."""
        return await api_request("GET", agent_path(env_id, "projects", project_id, "runtime"), agent_token=agent_token)
