"""Phase 4 for the project tools: gating in every confirmation mode, honest short results, the compose plan in proposals.

``redeploy_project`` and ``pull_project_images`` are two of the four action
tools of the Hermes deployment, which runs with ``ARCANE_MCP_CONFIRM=none``
(the client asks its user): there they must run in one call, return a short
result and leave an audit entry.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client

from arcane_mcp import safety
from arcane_mcp.safety import get_token_store
from tests.conftest import PROJECT_ID as P1
from tests.conftest import (
    PROPOSAL_KEYS,
    audit_entries,
    build_full_server,
    call_tool,
    call_tool_error,
    project_lookup,
    register_operations,
)
from tests.spec_utils import load_spec
from tests.test_confirmation import User
from tests.test_tools.test_projects import UPDATES

BASE = "http://localhost:3552/api/agents/0"
LOOKUP = f"{BASE}/projects?name=radarr&archived=all&start=0&limit=100"
STREAM = {"content-type": "application/x-json-stream"}
OLD = "services:\n  web:\n    image: nginx:1.25\n    ports: ['8080:80']\n  db:\n    image: postgres:16\n"
NEW = "services:\n  web:\n    image: nginx:1.27\n    ports: ['8080:80']\n  cache:\n    image: redis:7\n"
RISKY = "services:\n  agent:\n    image: x/agent\n    privileged: true\n    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n"


def stream(*lines: str, activity: str | None = "act-1", end: str = '{"done":true}') -> bytes:
    head = [json.dumps({"activityId": activity, "type": "activity"})] if activity else []
    return ("\n".join([*head, *(json.dumps({"log": line}) for line in lines), end]) + "\n").encode()


def writes(httpx_mock: Any) -> list[tuple[str, str]]:
    return [(r.method, str(r.url.raw_path, "ascii")) for r in httpx_mock.get_requests() if r.method != "GET"]


def events() -> list[tuple[str, str]]:
    return [(entry["event"], entry["mode"]) for entry in audit_entries()]


def by_name(httpx_mock: Any) -> None:
    httpx_mock.add_response(url=LOOKUP, json=project_lookup("radarr"), is_reusable=True)


@pytest.fixture
def none_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "none")


# ── redeploy_project ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_redeploy_project_asks_before_anything_is_recreated(mcp: Any, httpx_mock: Any) -> None:
    """Regression (review finding 6): redeploy_project recreated every container without any confirmation."""
    ops = register_operations(mcp)
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream("Container radarr Recreated"), headers=STREAM)

    proposal = await call_tool(ops, "redeploy_project", project="radarr")
    assert set(proposal) == PROPOSAL_KEYS | {"project_name"}
    assert proposal["target"] == P1 and proposal["project_name"] == "radarr" and proposal["classification"] == "destructive"
    assert proposal["warning"].startswith(f"Recreates every container of project 'radarr' ({P1})")
    assert writes(httpx_mock) == []  # nothing but the lookup so far

    result = await call_tool(ops, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {
        "success": True,
        "action": "redeploy_project",
        "project": {"id": P1, "name": "radarr"},
        "activityId": "act-1",
        "log_lines": 1,
        "log_tail": ["Container radarr Recreated"],
    }
    assert writes(httpx_mock) == [("POST", f"/api/agents/0/projects/{P1}/deploy?action=redeploy")]
    assert events() == [("operation_proposed", "token"), ("operation_approved", "token"), ("operation_result", "token")]


@pytest.mark.asyncio
async def test_redeploy_project_runs_in_one_call_without_confirmation_mode_and_is_audited(
    mcp: Any, httpx_mock: Any, none_mode: None
) -> None:
    """The Hermes setup: the client approved the call, the server runs it at once and says briefly how it went."""
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream(*(f"layer {i} " + "x" * 300 for i in range(400))), headers=STREAM)
    result = await call_tool(mcp, "redeploy_project", project="radarr")
    assert result["success"] is True and result["project"] == {"id": P1, "name": "radarr"}
    assert result["log_lines"] == 400 and len(result["log_tail"]) == 5 and result["log_tail"][-1].startswith("layer 399 ")
    assert "truncated" not in result and len(json.dumps(result)) < 1200  # 125 KB of log in, about 1 KB out
    assert writes(httpx_mock) == [("POST", f"/api/agents/0/projects/{P1}/deploy?action=redeploy")]
    assert len(get_token_store()) == 0

    assert events() == [("operation_proposed", "none"), ("operation_result", "none")]
    done = audit_entries("operation_result")[0]
    assert done["action"] == "redeploy_project" and done["target"] == P1 and done["success"] is True
    assert done["classification"] == "destructive" and done["result"]["log_lines"] == 400


@pytest.mark.asyncio
async def test_redeploy_that_could_not_pull_says_so(mcp: Any, httpx_mock: Any, none_mode: None) -> None:
    """Arcane redeploys with the local images when its pull fails and still reports ``done`` (project/service.go RedeployProject)."""
    by_name(httpx_mock)
    log = ["WARNING: failed to pull project images; deploying with local images:", "pull access denied for ghcr.io/x/y", "Container up"]
    httpx_mock.add_response(method="POST", content=stream(*log), headers=STREAM)
    result = await call_tool(mcp, "redeploy_project", project="radarr")
    assert result["success"] is True and result["images_pulled"] is False
    assert result["warnings"] == ["WARNING: failed to pull project images; deploying with local images:"]
    assert "may not be on the newest images" in result["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("end", "expected"),
    [('{"error":"no such service: web"}', "Arcane reported that the action failed: no such service: web."), ("", "outcome is unknown")],
)
async def test_failed_redeploy_is_an_mcp_error_with_the_log_tail_and_is_audited_as_failed(
    mcp: Any, httpx_mock: Any, none_mode: None, end: str, expected: str
) -> None:
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream("Pulling", "Recreating web", end=end), headers=STREAM)
    text = await call_tool_error(mcp, "redeploy_project", project="radarr")
    assert text.startswith(f"redeploy_project failed: POST /api/agents/0/projects/{P1}/deploy: ") and expected in text
    assert "Last log lines: Pulling | Recreating web" in text and "Activity act-1." in text
    assert len(writes(httpx_mock)) == 1  # sent once, never retried
    done = audit_entries("operation_result")[0]
    # The audit entry keeps the start of the message (it is a summary, 200 characters).
    assert done["success"] is False and done["error"].startswith(f"POST /api/agents/0/projects/{P1}/deploy: ")
    assert ("no such service" in done["error"]) is bool(end) and ("stream ended without" in done["error"]) is not bool(end)


@pytest.mark.asyncio
async def test_redeploy_of_an_unknown_uuid_proposes_nothing(mcp: Any, httpx_mock: Any) -> None:
    ghost = "99999999-9999-4999-8999-999999999999"
    httpx_mock.add_response(url=f"{BASE}/projects/{ghost}", status_code=404, json={"detail": "project not found"})
    httpx_mock.add_response(json={"success": True, "data": [], "pagination": {"totalItems": 0, "hasNextPage": False}}, is_reusable=True)
    text = await call_tool_error(mcp, "redeploy_project", project=ghost)
    assert text.startswith("redeploy_project failed: No project matches") and "Hint: " in text
    assert writes(httpx_mock) == [] and len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_redeploy_project_asks_the_user_and_runs_on_yes(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.delenv(safety.CONFIRM_ENV_VAR, raising=False)  # default: elicit
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream("Container radarr Recreated"), headers=STREAM)
    user = User("yes")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = await session.call_tool("redeploy_project", {"project": "radarr"})
    assert result.data["success"] is True and result.data["log_tail"] == ["Container radarr Recreated"]
    (message,) = user.messages
    assert message.splitlines()[:2] == ["Arcane: Redeploy project (redeploy_project)", f"Target: radarr ({P1}) in environment 0"]
    assert "Recreates every container of project 'radarr'" in message and message.endswith("Run it?")
    assert events() == [("operation_proposed", "elicit"), ("operation_approved", "elicit"), ("operation_result", "elicit")]


@pytest.mark.asyncio
async def test_redeploy_project_declined_by_the_user_sends_nothing(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    by_name(httpx_mock)
    async with Client(build_full_server(), elicitation_handler=User("no")) as session:
        result = await session.call_tool("redeploy_project", {"project": "radarr"}, raise_on_error=False)
    assert result.is_error is False
    assert result.data["status"] == "declined" and result.data["executed"] is False
    assert writes(httpx_mock) == []
    assert events() == [("operation_proposed", "elicit"), ("operation_declined", "elicit")]


# ── pull_project_images / build_project: write, not gated ──────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["none", "token", "elicit"])
async def test_pull_project_images_runs_directly_in_every_mode_and_is_audited(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Pulling deletes and recreates nothing (project/service.go PullProjectImages): no confirmation, one audit entry."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream("radarr Pulling", "radarr Pulled"), headers=STREAM)
    result = await call_tool(mcp, "pull_project_images", project="radarr")
    assert result == {
        "success": True,
        "action": "pull_project_images",
        "project": {"id": P1, "name": "radarr"},
        "activityId": "act-1",
        "log_lines": 2,
        "log_tail": ["radarr Pulling", "radarr Pulled"],
    }
    assert writes(httpx_mock) == [("POST", f"/api/agents/0/projects/{P1}/deploy?action=pull")]
    (entry,) = audit_entries()
    assert (entry["event"], entry["mode"], entry["action"], entry["success"]) == ("operation_result", "direct", "pull_project_images", True)


@pytest.mark.asyncio
async def test_failed_pull_is_an_error_and_audited_as_failed(mcp: Any, httpx_mock: Any, none_mode: None) -> None:
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream("radarr Pulling", end='{"error":"pull access denied"}'), headers=STREAM)
    text = await call_tool_error(mcp, "pull_project_images", project="radarr")
    assert "Arcane reported that the action failed: pull access denied." in text
    (entry,) = audit_entries()
    assert entry["mode"] == "direct" and entry["success"] is False


@pytest.mark.asyncio
async def test_build_project_returns_a_summary_not_the_build_log(mcp: Any, httpx_mock: Any) -> None:
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream(*(f"#{i} RUN step" for i in range(900)), activity="b-1"), headers=STREAM)
    result = await call_tool(mcp, "build_project", project="radarr")
    assert result["action"] == "build_project" and result["activityId"] == "b-1"
    assert result["log_lines"] == 900 and result["log_tail"] == [f"#{i} RUN step" for i in range(895, 900)]
    assert "logs" not in result


# ── update_project_services ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_project_services_is_gated_and_shows_what_is_pending(mcp: Any, httpx_mock: Any) -> None:
    """Regression (Phase 3 review fix 3): it rewrote the compose file and recreated services without confirmation."""
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/updates", json=UPDATES)
    proposal = await call_tool(mcp, "update_project_services", project=P1)
    assert proposal["status"] == "confirmation_required" and proposal["classification"] == "destructive"
    assert proposal["project_name"] == "myapp"
    assert "REWRITE image tags in the compose file" in proposal["warning"] and "every service with an update" in proposal["warning"]
    plan = proposal["plan"]
    assert plan["services"] == "all" and len(plan["steps"]) == 3
    assert plan["pending_updates"] == {
        "app": {"image": "ghcr.io/x/app:1.0", "version": "1.0", "latestVersion": "1.1", "hasUpdate": True, "updateType": "tag"}
    }
    assert writes(httpx_mock) == []
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None and entry.params == {"action": "updateservices"} and entry.endpoint == f"/api/agents/0/projects/{P1}"


@pytest.mark.asyncio
async def test_update_project_services_names_services_without_a_pending_update(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/updates", json=UPDATES)
    proposal = await call_tool(mcp, "update_project_services", project=P1, services=["db", "ghost"])
    plan = proposal["plan"]
    assert plan["services"] == ["db", "ghost"] and plan["pending_updates"] == {} and plan["unknown_services"] == ["ghost"]
    assert "may change nothing" in plan["note"]
    assert "service(s) db, ghost" in proposal["warning"]
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None and entry.params == {"action": "updateservices", "services": ["db", "ghost"]}


@pytest.mark.asyncio
async def test_update_project_services_for_an_unknown_project_proposes_nothing(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/updates", status_code=404, json={"detail": "project not found"})
    text = await call_tool_error(mcp, "update_project_services", project=P1)
    assert "HTTP 404: project not found." in text
    assert writes(httpx_mock) == [] and len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_update_project_services_runs_at_once_without_confirmation_mode(mcp: Any, httpx_mock: Any, none_mode: None) -> None:
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/updates", json=UPDATES)
    httpx_mock.add_response(method="POST", json={"success": True, "data": {"message": "Project services updated successfully"}})
    result = await call_tool(mcp, "update_project_services", project=P1, services=["app"])
    assert result["data"]["message"] == "Project services updated successfully"
    assert writes(httpx_mock) == [("POST", f"/api/agents/0/projects/{P1}?action=updateservices&services=app")]
    assert events() == [("operation_proposed", "none"), ("operation_result", "none")]


# ── project_up ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_project_up_asks_then_sends_the_up_action_and_returns_a_summary(mcp: Any, httpx_mock: Any) -> None:
    """The counterpart of project_down: ``POST .../deploy?action=up`` with empty options (no pull, no forced recreate)."""
    ops = register_operations(mcp)
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream("Container radarr Created", "Container radarr Started"), headers=STREAM)

    proposal = await call_tool(ops, "project_up", project="radarr")
    assert set(proposal) == PROPOSAL_KEYS | {"project_name"}
    assert proposal["target"] == P1 and proposal["project_name"] == "radarr" and proposal["classification"] == "destructive"
    assert proposal["warning"].startswith(f"Brings project 'radarr' ({P1}) up with its compose file as it is now")
    assert "REPLACED" in proposal["warning"] and "only pulled when missing" in proposal["warning"]
    assert writes(httpx_mock) == []  # nothing but the lookup so far

    result = await call_tool(ops, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {
        "success": True,
        "action": "project_up",
        "project": {"id": P1, "name": "radarr"},
        "activityId": "act-1",
        "log_lines": 2,
        "log_tail": ["Container radarr Created", "Container radarr Started"],
    }
    assert writes(httpx_mock) == [("POST", f"/api/agents/0/projects/{P1}/deploy?action=up")]
    (post,) = [request for request in httpx_mock.get_requests() if request.method == "POST"]
    assert json.loads(post.content) == {}  # Arcane's defaults: pull policy "missing", recreate what diverged, keep volumes
    assert events() == [("operation_proposed", "token"), ("operation_approved", "token"), ("operation_result", "token")]


def test_up_is_an_action_of_the_deploy_endpoint_in_the_spec() -> None:
    spec = load_spec()
    assert spec.query_param_enum("POST", "/agents/{id}/projects/{projectId}/deploy", "action") == ["up", "redeploy", "pull"]


@pytest.mark.asyncio
async def test_project_up_runs_in_one_call_without_confirmation_mode_and_is_audited(mcp: Any, httpx_mock: Any, none_mode: None) -> None:
    by_name(httpx_mock)
    httpx_mock.add_response(method="POST", content=stream(*(f"layer {i} " + "x" * 300 for i in range(400))), headers=STREAM)
    result = await call_tool(mcp, "project_up", project="radarr")
    assert result["success"] is True and result["action"] == "project_up" and result["log_lines"] == 400
    assert len(result["log_tail"]) == 5 and len(json.dumps(result)) < 1200
    assert "images_pulled" not in result  # up does not pull first, so there is no failed pull to report
    assert writes(httpx_mock) == [("POST", f"/api/agents/0/projects/{P1}/deploy?action=up")]
    assert events() == [("operation_proposed", "none"), ("operation_result", "none")]
    done = audit_entries("operation_result")[0]
    assert done["action"] == "project_up" and done["target"] == P1 and done["success"] is True


@pytest.mark.asyncio
async def test_failed_project_up_is_an_mcp_error_with_the_log_tail(mcp: Any, httpx_mock: Any, none_mode: None) -> None:
    by_name(httpx_mock)
    end = '{"error":"failed to deploy project: port is already allocated"}'
    httpx_mock.add_response(method="POST", content=stream("Creating web", end=end), headers=STREAM)
    text = await call_tool_error(mcp, "project_up", project="radarr")
    assert text.startswith(f"project_up failed: POST /api/agents/0/projects/{P1}/deploy: ")
    assert "port is already allocated" in text and "Last log lines: Creating web" in text
    assert audit_entries("operation_result")[0]["success"] is False


@pytest.mark.asyncio
async def test_project_up_for_an_unknown_project_proposes_nothing(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(method="GET", json={"success": True, "data": [], "pagination": {"hasNextPage": False}}, is_reusable=True)
    text = await call_tool_error(mcp, "project_up", project="ghost")
    assert "project_up failed" in text and "ghost" in text
    assert len(get_token_store()) == 0 and writes(httpx_mock) == []


@pytest.mark.asyncio
async def test_project_down_points_at_project_up(mcp: Any, httpx_mock: Any) -> None:
    by_name(httpx_mock)
    assert "project_up brings it back" in (await call_tool(mcp, "project_down", project="radarr"))["warning"]


# ── project_down / restart_project ─────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "classification", "says"),
    [
        ("project_down", "destructive", "its containers and networks are removed"),
        ("restart_project", "write", "Nothing is recreated"),
    ],
)
async def test_down_and_restart_say_what_happens_to_which_project(
    mcp: Any, httpx_mock: Any, tool_name: str, classification: str, says: str
) -> None:
    by_name(httpx_mock)
    proposal = await call_tool(mcp, tool_name, project="radarr")
    assert proposal["classification"] == classification
    assert f"project 'radarr' ({P1})" in proposal["warning"] and says in proposal["warning"]


# ── deploy_project: the compose plan ───────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["token", "none", "elicit"])
@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("services:\n  web:\n    image: [nginx\n", "The compose content is not valid YAML: line"),
        ("web:\n  image: nginx\n", "defines no services"),
        ("just deploy nginx please", "is not a compose file"),
    ],
)
async def test_deploy_project_refuses_invalid_compose_before_anything_exists(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, mode: str, content: str, message: str
) -> None:
    """No request, no token, no audit entry — in every mode, ``none`` included."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    text = await call_tool_error(mcp, "deploy_project", compose_content=content, project_name="demo")
    assert text.startswith("deploy_project failed: ") and message in text and "Hint: Nothing was sent" in text
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_deploy_project_proposal_carries_the_plan_and_the_risks(mcp: Any, httpx_mock: Any) -> None:
    """Regression (review finding 7): the plan was always empty (services are indented under ``services:``)."""
    proposal = await call_tool(mcp, "deploy_project", compose_content=RISKY, project_name="agent")
    assert proposal["risk_level"] == "high"
    assert proposal["risks"] == (
        "agent: privileged (full access to the host's devices and kernel) [high]; "
        "agent: mounts the container engine socket /var/run/docker.sock (control over every container, i.e. root on the host) [high]"
    )
    assert proposal["plan"]["services"] == {"agent": {"image": "x/agent", "host_mounts": ["/var/run/docker.sock -> /var/run/docker.sock"]}}
    assert proposal["plan"]["images"] == ["x/agent"]
    assert "2 HIGH-RISK setting(s)" in proposal["warning"] and "Nothing is started by this step" in proposal["warning"]
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_the_user_sees_the_risks_before_a_project_is_created(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    user = User("no")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = await session.call_tool("deploy_project", {"compose_content": RISKY, "project_name": "agent"}, raise_on_error=False)
    assert result.data["status"] == "declined" and httpx_mock.get_requests() == []
    (message,) = user.messages
    assert "risk_level: high" in message
    assert "risks: agent: privileged" in message and "container engine socket /var/run/docker.sock" in message
    assert "2 HIGH-RISK setting(s)" in message


@pytest.mark.asyncio
async def test_deploy_project_description_says_the_project_is_not_started(mcp: Any) -> None:
    """POST /projects only creates (project/service.go CreateProject: ``Status: stopped``)."""
    description = (await mcp.get_tool("deploy_project")).description
    assert "created stopped" in description and "project_up" in description


# ── update_project: plan and diff ──────────────────────────────────────


@pytest.mark.asyncio
async def test_update_project_shows_the_diff_against_the_current_compose_file(mcp: Any, httpx_mock: Any) -> None:
    by_name(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", json={"success": True, "data": {"id": P1, "composeContent": OLD}})
    proposal = await call_tool(mcp, "update_project", project="radarr", compose_content=NEW)
    assert proposal["changes"] == "adds cache; REMOVES db; changes web (image nginx:1.25 -> nginx:1.27)"
    assert proposal["risk_level"] == "medium" and proposal["risks"] == "web: publishes 8080->80 [medium]"
    changes = proposal["plan"]["changes"]
    assert changes["added"] == ["cache"] and changes["removed"] == ["db"] and changes["unchanged"] == 0
    assert changes["changed"] == [{"service": "web", "settings": ["image"], "image": {"from": "nginx:1.25", "to": "nginx:1.27"}}]
    assert "diff" not in changes  # the text diff is its own key
    assert proposal["plan"]["services"]["web"] == {"image": "nginx:1.27", "ports": ["8080->80"]}
    assert "-    image: nginx:1.25" in proposal["diff"] and "+    image: redis:7" in proposal["diff"]
    assert f"Updates project 'radarr' ({P1}): OVERWRITES its compose file" in proposal["warning"]
    assert "not touched until the project is redeployed" in proposal["warning"]
    assert writes(httpx_mock) == []
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None and entry.method == "PATCH" and entry.body == {"composeContent": NEW}


OLD_ENV = "# radarr\nTZ=UTC\nPUID=1000\nAPI_KEY=old-key-4711\nLEGACY=1\n"
NEW_ENV = "# radarr\nTZ=Europe/Paris\nPUID=1000\nAPI_KEY=new-key-0815\nexport UMASK=002\n"


@pytest.mark.asyncio
async def test_update_project_replaces_the_env_file_and_shows_what_changes_without_secret_values(mcp: Any, httpx_mock: Any) -> None:
    """``envContent`` is a field of the PATCH body; the proposal names the variables and shows a redacted diff."""
    ops = register_operations(mcp)
    by_name(httpx_mock)
    current = {"id": P1, "composeContent": OLD, "envContent": OLD_ENV}
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", json={"success": True, "data": current})
    httpx_mock.add_response(method="PATCH", json={"success": True, "data": {"id": P1, "name": "radarr"}})

    proposal = await call_tool(ops, "update_project", project="radarr", env_content=NEW_ENV)
    assert proposal["changes"] == ".env: adds UMASK; REMOVES LEGACY; changes API_KEY, TZ"
    assert proposal["env"] == {
        "identical": False,
        "added": ["UMASK"],
        "removed": ["LEGACY"],
        "changed": ["API_KEY", "TZ"],
        "diff_lines": proposal["env"]["diff_lines"],
        "secret_values_changed": True,  # API_KEY: its line is in the diff as "[redacted]" on both sides, i.e. not at all
    }
    assert "-TZ=UTC" in proposal["env_diff"] and "+TZ=Europe/Paris" in proposal["env_diff"] and "+export UMASK=002" in proposal["env_diff"]
    assert "old-key-4711" not in json.dumps(proposal) and "new-key-0815" not in json.dumps(proposal)
    assert f"Updates project 'radarr' ({P1}): OVERWRITES its .env file (the current file is not kept)" in proposal["warning"]
    assert "risk_level" not in proposal and "plan" not in proposal  # no compose file was sent, so none was judged
    assert writes(httpx_mock) == []

    await call_tool(ops, "confirm_operation", token=proposal["confirmation_token"])
    (patch,) = [request for request in httpx_mock.get_requests() if request.method == "PATCH"]
    assert json.loads(patch.content) == {"envContent": NEW_ENV}  # only the submitted field: the compose file is left alone
    schema = load_spec().request_body_schema("PATCH", "/agents/{id}/projects/{projectId}")
    assert schema is not None and not schema["properties"]["envContent"].get("readOnly")
    assert "old-key-4711" not in json.dumps(audit_entries()) and "new-key-0815" not in json.dumps(audit_entries())


@pytest.mark.asyncio
async def test_update_project_with_both_files_reads_once_and_reports_both(mcp: Any, httpx_mock: Any) -> None:
    by_name(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", json={"success": True, "data": {"id": P1, "composeContent": OLD}})
    proposal = await call_tool(mcp, "update_project", project="radarr", compose_content=NEW, env_content="TZ=UTC\n")
    # No envContent in the answer: the project has no .env file, so everything is new.
    assert proposal["changes"] == "adds cache; REMOVES db; changes web (image nginx:1.25 -> nginx:1.27); .env: adds TZ"
    assert "OVERWRITES its compose file and its .env file (the current files are not kept)" in proposal["warning"]
    assert "diff" in proposal and proposal["env_diff"].endswith("+TZ=UTC")
    assert [r.url.path for r in httpx_mock.get_requests()].count(f"/api/agents/0/projects/{P1}/compose") == 1
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None and entry.body == {"composeContent": NEW, "envContent": "TZ=UTC\n"}


@pytest.mark.asyncio
async def test_a_changed_secret_in_the_env_file_is_reported_but_not_shown(mcp: Any, httpx_mock: Any) -> None:
    by_name(httpx_mock)
    current = {"id": P1, "envContent": "DB_PASSWORD=hunter2\nTZ=UTC\n"}
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", json={"success": True, "data": current})
    proposal = await call_tool(mcp, "update_project", project="radarr", env_content="DB_PASSWORD=correct-horse\nTZ=UTC\n")
    assert proposal["changes"] == ".env: changes DB_PASSWORD"
    assert proposal["env"]["secret_values_changed"] is True and "env_diff" not in proposal
    assert "hunter2" not in json.dumps(proposal) and "correct-horse" not in json.dumps(proposal)


@pytest.mark.asyncio
async def test_the_user_sees_the_env_changes_before_the_file_is_replaced(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    by_name(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", json={"success": True, "data": {"id": P1, "envContent": OLD_ENV}})
    user = User("no")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        result = await session.call_tool("update_project", {"project": "radarr", "env_content": NEW_ENV}, raise_on_error=False)
    assert result.data["status"] == "declined" and writes(httpx_mock) == []
    (message,) = user.messages
    assert "changes: .env: adds UMASK; REMOVES LEGACY; changes API_KEY, TZ" in message
    assert "env_diff: --- current" in message and "\n-TZ=UTC\n+TZ=Europe/Paris" in message  # the diff keeps its lines
    assert "old-key-4711" not in message and "new-key-0815" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["token", "none"])
async def test_update_project_refuses_a_masked_env_file(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """A .env read without reveal_secrets holds ``[redacted]``; saving that copy would overwrite every secret with the placeholder."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    text = await call_tool_error(mcp, "update_project", project="radarr", env_content="TZ=UTC\nAPI_KEY=[redacted]\n")
    assert "The .env file contains the placeholder [redacted]" in text and "reveal_secrets=true" in text
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_update_project_env_still_proposes_when_the_current_file_cannot_be_read(mcp: Any, httpx_mock: Any) -> None:
    by_name(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", status_code=500, text="boom")
    proposal = await call_tool(mcp, "update_project", project="radarr", env_content=NEW_ENV)
    assert proposal["changes"] == ".env: The current .env file could not be read, so no comparison is shown."
    assert "env_diff" not in proposal


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["token", "none"])
async def test_update_project_refuses_invalid_yaml_before_any_request(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    text = await call_tool_error(mcp, "update_project", project="radarr", compose_content="services:\n  web: {image: nginx\n")
    assert text.startswith("update_project failed: The compose content is not valid YAML: line")
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_update_project_still_proposes_when_the_current_file_cannot_be_read(mcp: Any, httpx_mock: Any) -> None:
    by_name(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", status_code=500, text="boom")
    proposal = await call_tool(mcp, "update_project", project="radarr", compose_content=NEW)
    assert proposal["changes"] == "The current compose file could not be read, so no comparison is shown."
    assert "diff" not in proposal and proposal["plan"]["service_count"] == 2


@pytest.mark.asyncio
async def test_update_project_rename_only_reads_no_compose_file(mcp: Any, httpx_mock: Any) -> None:
    by_name(httpx_mock)
    proposal = await call_tool(mcp, "update_project", project="radarr", project_name="radarr4k")
    assert proposal["rename"] == {"from": "radarr", "to": "radarr4k"}
    assert "renames it to 'radarr4k'" in proposal["warning"] and "OVERWRITES" not in proposal["warning"]
    assert "plan" not in proposal and "risk_level" not in proposal
    assert len(httpx_mock.get_requests()) == 1  # the lookup


@pytest.mark.asyncio
async def test_update_project_runs_at_once_without_confirmation_mode_and_never_logs_the_compose_file(
    mcp: Any, httpx_mock: Any, none_mode: None
) -> None:
    by_name(httpx_mock)
    secret = NEW + "    environment:\n      REDIS_PASSWORD: hunter2\n"
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", json={"data": {"composeContent": OLD}})
    httpx_mock.add_response(method="PATCH", json={"success": True, "data": {"id": P1, "name": "radarr"}})
    result = await call_tool(mcp, "update_project", project="radarr", compose_content=secret)
    assert result["data"]["id"] == P1
    request = next(r for r in httpx_mock.get_requests() if r.method == "PATCH")
    assert json.loads(request.content) == {"composeContent": secret}
    assert events() == [("operation_proposed", "none"), ("operation_result", "none")]
    assert "hunter2" not in json.dumps(audit_entries())


@pytest.mark.asyncio
async def test_the_user_sees_what_an_update_changes(monkeypatch: pytest.MonkeyPatch, httpx_mock: Any) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    by_name(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/compose", json={"data": {"composeContent": OLD}})
    httpx_mock.add_response(method="PATCH", json={"success": True, "data": {"id": P1}})
    user = User("yes")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        await session.call_tool("update_project", {"project": "radarr", "compose_content": NEW})
    (message,) = user.messages
    assert "changes: adds cache; REMOVES db; changes web (image nginx:1.25 -> nginx:1.27)" in message
    assert "risks: web: publishes 8080->80 [medium]" in message
    assert [r.method for r in httpx_mock.get_requests()] == ["GET", "GET", "PATCH"]


# ── secrets in compose files: masked on the way out, refused on the way back in ──

SECRET_COMPOSE = "services:\n  db:\n    image: postgres:16\n    environment:\n      - POSTGRES_PASSWORD=hunter2\n"


@pytest.mark.asyncio
async def test_compose_file_is_masked_unless_revealed(mcp: Any, httpx_mock: Any) -> None:
    """Brief 4.7: anything returning env vars redacts secret-looking values unless ``reveal_secrets=True``, which is audited."""
    answer = {"success": True, "data": {"name": "radarr", "composeContent": SECRET_COMPOSE, "envContent": "API_TOKEN=abc\n"}}
    httpx_mock.add_response(method="GET", json=answer, is_reusable=True)

    for tool_name in ("get_project_compose", "get_project"):
        hidden = await call_tool(mcp, tool_name, project=P1)
        assert "hunter2" not in json.dumps(hidden) and "abc" not in json.dumps(hidden["data"]["envContent"])
        assert hidden["data"]["composeContent"] == SECRET_COMPOSE.replace("hunter2", "[redacted]")
        assert hidden["secrets_redacted"] == 2 and "reveal_secrets=true" in hidden["note"]
    assert audit_entries() == []

    shown = await call_tool(mcp, "get_project_compose", project=P1, reveal_secrets=True)
    assert shown["data"]["composeContent"] == SECRET_COMPOSE and shown["classification"] == "credential_sensitive"
    (entry,) = audit_entries()
    assert (entry["event"], entry["action"], entry["target"]) == ("secrets_revealed", "get_project_compose", P1)
    assert "hunter2" not in json.dumps(entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["token", "elicit", "none"])
async def test_a_masked_compose_file_is_not_saved(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Read masked, edit, save: without this every secret in the file would become the literal ``[redacted]``."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    masked = SECRET_COMPOSE.replace("hunter2", "[redacted]")
    for tool_name, args in (("update_project", {"project": P1}), ("deploy_project", {"project_name": "new"})):
        text = await call_tool_error(mcp, tool_name, compose_content=masked, **args)
        assert "masked copy" in text and "reveal_secrets=true" in text
    assert httpx_mock.get_requests() == [] and len(get_token_store()) == 0 and audit_entries() == []


@pytest.mark.asyncio
async def test_update_project_images_names_the_project_in_the_question(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The elicitation used to show only the UUID as target."""
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    by_name(httpx_mock)
    httpx_mock.add_response(url=f"{BASE}/projects/{P1}/updates", json=UPDATES, is_reusable=True)
    user = User("decline")
    async with Client(build_full_server(), elicitation_handler=user) as session:
        await session.call_tool("update_project_images", {"project": "radarr"})
    assert user.messages[0].splitlines()[1] == f"Target: radarr ({P1}) in environment 0"
