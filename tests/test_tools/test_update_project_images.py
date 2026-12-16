"""update_project_images: one confirmation, then pull -> redeploy -> poll (``arcane_mcp.workflows``)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from arcane_mcp import budget, workflows
from arcane_mcp.safety import get_audit_log, get_executor, get_token_store, propose_operation, register_executor
from arcane_mcp.workflows import UPDATE_PROJECT_IMAGES, run_update_project_images, service_images
from tests import test_spec_routes
from tests.conftest import PROJECT_ID, call_tool, call_tool_error, project_lookup, register_operations
from tests.spec_utils import load_spec

BASE = "http://localhost:3552/api/agents/0"
OLD_DIGEST = "sha256:" + "a" * 64
NEW_DIGEST = "sha256:" + "b" * 64
OLD_CONTAINER = "1" * 64
NEW_CONTAINER = "2" * 64
IMAGE = "lscr.io/linuxserver/radarr:latest"


def stream(*records: dict[str, Any]) -> httpx.Response:
    body = "".join(json.dumps(record) + "\n" for record in records)
    return httpx.Response(200, content=body.encode(), headers={"content-type": "application/x-json-stream"})


class FakeArcane:
    """Arcane's side of an update: project state before/after, the two streams, and how long it takes to settle."""

    def __init__(
        self,
        *,
        pull: httpx.Response | None = None,
        redeploy: httpx.Response | None = None,
        settle_after_polls: int = 0,
        final_status: str = "running",
        update_still_pending: bool = False,
        initial_status: str = "running",
        one_shot_services: tuple[str, ...] = (),
        update_type: str | None = None,
        updates_unreadable_after_redeploy: bool = False,
    ) -> None:
        self.pull = pull or stream(
            {"activityId": "act-pull", "type": "activity"}, {"log": "Pulling radarr"}, {"log": "Pulled"}, {"done": True}
        )
        self.redeploy = redeploy or stream(
            {"activityId": "act-redeploy", "type": "activity"},
            {"log": "Container radarr Recreated"},
            {"log": "Container radarr Started"},
            {"done": True},
        )
        self.settle_after_polls = settle_after_polls
        self.final_status = final_status
        self.update_still_pending = update_still_pending
        self.initial_status = initial_status
        #: Services whose container has exited by design (init / migration jobs), before and after.
        self.one_shot_services = one_shot_services
        self.update_type = update_type
        self.updates_unreadable_after_redeploy = updates_unreadable_after_redeploy
        self.redeployed = False
        self.polls_after_redeploy = 0
        self.calls: list[str] = []

    def _settled(self) -> bool:
        return self.redeployed and self.polls_after_redeploy > self.settle_after_polls

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(f"/api/agents/0/projects/{PROJECT_ID}")
        action = request.url.params.get("action", "")
        self.calls.append(f"{request.method} {path or '/'}{'?action=' + action if action else ''}")
        if request.method == "POST" and path == "/deploy" and action == "pull":
            return self.pull
        if request.method == "POST" and path == "/deploy" and action == "redeploy":
            self.redeployed = True
            return self.redeploy
        if request.method == "GET" and path == "/updates":
            if self.redeployed:
                self.polls_after_redeploy += 1
            new = self.redeployed
            if new and self.updates_unreadable_after_redeploy:
                return httpx.Response(500, text="update info unavailable")
            pending = not new or self.update_still_pending
            status = self.initial_status if not self.redeployed else (self.final_status if self._settled() else "deploying")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "id": PROJECT_ID,
                        "name": "radarr",
                        "status": status,
                        "updateInfo": {
                            "hasUpdate": pending,
                            "status": "has_update" if pending else "up_to_date",
                            "serviceUpdates": {
                                "radarr": {
                                    "imageRef": IMAGE,
                                    "updateInfo": {
                                        "hasUpdate": pending,
                                        "currentDigest": NEW_DIGEST if new else OLD_DIGEST,
                                        "latestDigest": NEW_DIGEST,
                                        "currentVersion": "6.1.0" if new else "6.0.4",
                                        "latestVersion": "6.1.0",
                                        **({"updateType": self.update_type} if self.update_type else {}),
                                    },
                                }
                            },
                        },
                    },
                },
            )
        if request.method == "GET" and path == "/runtime":
            container = NEW_CONTAINER if self.redeployed else OLD_CONTAINER
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "id": PROJECT_ID,
                        "name": "radarr",
                        "status": self.initial_status if not self.redeployed else self.final_status,
                        "runtimeServices": [
                            {"name": "radarr", "image": IMAGE, "containerId": container, "status": "running"},
                            *({"name": name, "image": "busybox", "status": "exited"} for name in self.one_shot_services),
                        ],
                    },
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")


@pytest.fixture
def ops_mcp(mcp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """Project tools + confirm_operation, with an isolated audit log."""
    from arcane_mcp import safety

    monkeypatch.setenv("ARCANE_MCP_AUDIT_LOG", str(tmp_path / "audit.log"))
    monkeypatch.setattr(safety, "_audit_log", None)
    monkeypatch.setattr(safety, "_token_store", None)
    return register_operations(mcp)


async def propose_and_confirm(server: Any, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    proposal = await call_tool(server, "update_project_images", **kwargs)
    assert "confirmation_token" in proposal, proposal
    result = await call_tool(server, "confirm_operation", token=proposal["confirmation_token"])
    return proposal, result


# ── spec ──────────────────────────────────────────────────────────────


def test_workflow_routes_exist_in_the_spec() -> None:
    spec = load_spec()
    assert spec.has_route("POST", "/agents/{id}/projects/{projectId}/deploy")
    assert set(spec.query_param_enum("POST", "/agents/{id}/projects/{projectId}/deploy", "action") or []) >= {"pull", "redeploy"}
    assert spec.has_route("GET", "/agents/{id}/projects/{projectId}/updates")
    assert spec.has_route("GET", "/agents/{id}/projects/{projectId}/runtime")


# ── happy path ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_happy_path_one_confirmation_then_pull_redeploy_poll(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    arcane = FakeArcane(settle_after_polls=2)
    httpx_mock.add_response(url=f"{BASE}/projects?name=radarr&archived=all&start=0&limit=100", json=project_lookup("radarr"))
    httpx_mock.add_callback(arcane, is_reusable=True)

    proposal = await call_tool(ops_mcp, "update_project_images", project="radarr")
    # Step one only reads: the lookup and the current update state.  Nothing was pulled or redeployed.
    assert arcane.calls == ["GET /updates"]
    assert proposal["action"] == "update_project_images"
    assert proposal["target"] == PROJECT_ID
    assert proposal["project"] == {"id": PROJECT_ID, "name": "radarr"}
    assert proposal["classification"] == "destructive"
    assert proposal["plan"]["status"] == "running"
    assert proposal["plan"]["updateStatus"] == "has_update"
    assert proposal["plan"]["services"] == {
        "radarr": {
            "image": IMAGE,
            "digest": "sha256:aaaaaaaaaaaa",
            "version": "6.0.4",
            "latestDigest": "sha256:bbbbbbbbbbbb",
            "latestVersion": "6.1.0",
            "hasUpdate": True,
        }
    }
    assert len(proposal["plan"]["steps"]) == 3 and "300 s" in proposal["plan"]["steps"][2]
    assert len(get_token_store()) == 1  # ONE token for the whole operation

    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert len(get_token_store()) == 0

    assert result["success"] is True
    assert result["verified"] is True
    assert result["stage"] == "done"
    assert result["timed_out"] is False
    assert result["final_status"] == "running"
    assert result["update_pending"] is False
    assert result["project"] == {"id": PROJECT_ID, "name": "radarr"}
    assert result["pull"] == {"success": True, "activityId": "act-pull", "log_lines": 2, "log_tail": ["Pulling radarr", "Pulled"]}
    assert result["redeploy"]["success"] is True and result["redeploy"]["activityId"] == "act-redeploy"
    assert result["services"] == [
        {
            "service": "radarr",
            "image": IMAGE,
            "before": {"image": IMAGE, "containerId": "1" * 12, "digest": "sha256:aaaaaaaaaaaa", "version": "6.0.4"},
            "after": {
                "image": IMAGE,
                "containerId": "2" * 12,
                "digest": "sha256:bbbbbbbbbbbb",
                "version": "6.1.0",
                "status": "running",
                "hasUpdate": False,
            },
            "recreated": True,
            "image_changed": True,
        }
    ]
    assert "errors" not in result and "error" not in result
    assert budget.serialized_size(result) < 2500  # a concise summary, not the build logs

    # Order: snapshot, pull, redeploy, then polling until settled.
    after_proposal = arcane.calls[1:]
    assert after_proposal[:4] == ["GET /runtime", "GET /updates", "POST /deploy?action=pull", "POST /deploy?action=redeploy"]
    assert set(after_proposal[4:]) == {"GET /runtime", "GET /updates"}
    assert fake_time == [5.0, 5.0]  # two polls were not settled yet
    assert result["waited_seconds"] == 10.0

    # Request bodies match ProjectDeployOptions (all optional).
    deploys = [r for r in httpx_mock.get_requests() if r.method == "POST"]
    assert [json.loads(r.content) for r in deploys] == [{}, {}]


@pytest.mark.asyncio
async def test_confirmed_run_is_audited_like_any_operation(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    httpx_mock.add_callback(FakeArcane(), is_reusable=True)
    proposal, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert result["success"] is True
    events = get_audit_log().read_lines(10)
    assert [e["event"] for e in events] == ["operation_approved", "operation_result"]
    assert all(e["action"] == "update_project_images" and e["target"] == PROJECT_ID for e in events)
    assert events[1]["success"] is True
    assert events[1]["result"]["stage"] == "done"
    assert events[1]["token"] == proposal["confirmation_token"]


@pytest.mark.asyncio
async def test_token_entry_references_the_executor_not_a_request(ops_mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_callback(FakeArcane(), is_reusable=True)
    proposal = await call_tool(ops_mcp, "update_project_images", project=PROJECT_ID, wait=False)
    entry = get_token_store().peek(proposal["confirmation_token"])
    assert entry is not None
    assert entry["executor"] == UPDATE_PROJECT_IMAGES
    assert entry["executor_args"] == {"project_id": PROJECT_ID, "project_name": "radarr", "env_id": "0", "wait": False, "agent_token": None}
    assert entry["endpoint"] == ""
    assert len(proposal["plan"]["steps"]) == 2


@pytest.mark.asyncio
async def test_wait_false_skips_polling(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    arcane = FakeArcane(settle_after_polls=50)
    httpx_mock.add_callback(arcane, is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID, wait=False)
    assert result["success"] is True and result["stage"] == "done"
    assert result["verified"] is False  # the steps succeeded; nobody looked at the end state
    assert result["final_status"] == "deploying"  # read once, reported as is
    assert "may still be changing" in result["note"] and "not a verified end state" in result["note"]
    assert "waited_seconds" not in result
    assert fake_time == []


@pytest.mark.asyncio
async def test_unknown_project_id_fails_at_proposal(ops_mcp: Any, httpx_mock: Any) -> None:
    """A UUID is not verified by the resolver; reading the update state is what catches a wrong one."""
    httpx_mock.add_response(status_code=404, json={"detail": "project not found"})
    result = await call_tool_error(ops_mcp, "update_project_images", project=PROJECT_ID)
    assert "HTTP 404" in result
    assert "confirmation_token" not in result
    assert len(get_token_store()) == 0


# ── failures ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pull_failure_stops_before_redeploy(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    """The pull stream reports an error (HTTP 200): no redeploy request is ever sent."""
    arcane = FakeArcane(
        pull=stream(
            {"activityId": "act-pull", "type": "activity"},
            {"log": "Pulling radarr"},
            {"error": "pull lscr.io/linuxserver/radarr:latest: unauthorized: authentication required"},
        )
    )
    httpx_mock.add_callback(arcane, is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)

    assert result["success"] is False
    assert result["stage"] == "pull"
    assert result["pull"]["success"] is False
    assert "unauthorized" in result["pull"]["error"]
    assert "redeploy" not in result
    assert "NOT redeployed" in result["error"]
    assert result["errors"] == ["pull failed: pull lscr.io/linuxserver/radarr:latest: unauthorized: authentication required"]
    assert result["final_status"] == "running" and result["update_pending"] is True
    assert "POST /deploy?action=redeploy" not in arcane.calls
    assert arcane.redeployed is False
    assert fake_time == []

    audit = get_audit_log().read_lines(5)[-1]
    assert audit["event"] == "operation_result" and audit["success"] is False


@pytest.mark.asyncio
async def test_pull_http_error_stops_before_redeploy(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    arcane = FakeArcane(pull=httpx.Response(500, text="docker daemon unreachable"))
    httpx_mock.add_callback(arcane, is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert result["success"] is False and result["stage"] == "pull"
    assert result["pull"]["status_code"] == 500
    assert result["pull"]["error"].endswith("/deploy failed: HTTP 500: docker daemon unreachable.")
    assert arcane.redeployed is False


@pytest.mark.asyncio
async def test_redeploy_stream_error_is_a_failure(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    """HTTP 200 with an ``error`` line in the redeploy stream is reported as failed, not polled into 'success'."""
    arcane = FakeArcane(
        redeploy=stream(
            {"activityId": "act-redeploy", "type": "activity"},
            {"log": "Container radarr Recreate"},
            {"error": "failed to deploy project: port is already allocated"},
        )
    )
    httpx_mock.add_callback(arcane, is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)

    assert result["success"] is False
    assert result["stage"] == "redeploy"
    assert result["pull"]["success"] is True
    assert result["redeploy"]["success"] is False
    assert result["redeploy"]["error"] == "failed to deploy project: port is already allocated"
    assert result["redeploy"]["log_tail"] == ["Container radarr Recreate"]
    assert result["errors"] == ["redeploy failed: failed to deploy project: port is already allocated"]
    assert "Redeploy failed" in result["error"]
    assert result["timed_out"] is False
    assert fake_time == []  # no polling after a failed redeploy
    assert get_audit_log().read_lines(5)[-1]["success"] is False


@pytest.mark.asyncio
async def test_redeploy_that_fell_back_to_local_images_is_flagged(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    """Arcane's redeploy swallows its own pull failure; the warning line must not go unnoticed."""
    arcane = FakeArcane(
        redeploy=stream(
            {"activityId": "act-redeploy", "type": "activity"},
            {"log": "WARNING: failed to pull project images; deploying with local images:"},
            {"log": "Container radarr Started"},
            {"done": True},
        )
    )
    httpx_mock.add_callback(arcane, is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert result["redeploy"]["warnings"] == ["WARNING: failed to pull project images; deploying with local images:"]
    assert result["errors"] == ["redeploy reported that its own image pull failed and it used local images"]


@pytest.mark.asyncio
async def test_poll_timeout_is_reported_as_timeout_not_success(
    ops_mcp: Any, httpx_mock: Any, fake_time: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_UPDATE_TIMEOUT", "30")
    monkeypatch.setenv("ARCANE_MCP_UPDATE_POLL_INTERVAL", "10")
    arcane = FakeArcane(settle_after_polls=10_000)
    httpx_mock.add_callback(arcane, is_reusable=True)
    proposal, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)

    assert "30 s" in proposal["plan"]["steps"][2] and "every 10 s" in proposal["plan"]["steps"][2]
    assert result["success"] is False
    assert result["timed_out"] is True
    assert result["stage"] == "wait"
    assert result["final_status"] == "deploying"
    assert result["pull"]["success"] is True and result["redeploy"]["success"] is True
    assert "not a confirmed success" in result["error"]
    assert result["errors"] == [
        "timed out after 30 s: status is 'deploying', update pending: False (wanted 'running' and no update pending)"
    ]
    assert fake_time == [10.0, 10.0, 10.0]  # bounded: stops at the timeout
    assert result["waited_seconds"] == 30.0
    assert get_audit_log().read_lines(5)[-1]["success"] is False


@pytest.mark.asyncio
async def test_running_but_update_still_pending_times_out(
    ops_mcp: Any, httpx_mock: Any, fake_time: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_UPDATE_TIMEOUT", "10")
    httpx_mock.add_callback(FakeArcane(update_still_pending=True), is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert result["success"] is False and result["timed_out"] is True
    assert result["final_status"] == "running" and result["update_pending"] is True


@pytest.mark.asyncio
async def test_project_that_was_running_and_ends_partially_running_times_out(
    ops_mcp: Any, httpx_mock: Any, fake_time: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every service ran before; afterwards one does not: that is not settled."""
    monkeypatch.setenv("ARCANE_MCP_UPDATE_TIMEOUT", "10")
    httpx_mock.add_callback(FakeArcane(final_status="partially running"), is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert result["success"] is False and result["timed_out"] is True
    assert result["final_status"] == "partially running"


@pytest.mark.asyncio
async def test_project_with_a_one_shot_service_settles_as_partially_running(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    """Regression: a project with an exited init job is 'partially running' for good; it used to cost 300 s and report failure.

    Arcane's ProjectStatus is 'running' only when every service container runs.
    """
    arcane = FakeArcane(
        initial_status="partially running", final_status="partially running", one_shot_services=("migrate",), settle_after_polls=1
    )
    httpx_mock.add_callback(arcane, is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert result["success"] is True and result["verified"] is True
    assert result["timed_out"] is False and result["stage"] == "done"
    assert result["final_status"] == "partially running"
    assert "as it was before the update" in result["note"] and "migrate" in result["note"]
    assert fake_time == [5.0]  # waited through 'deploying', then recognised the steady state


@pytest.mark.asyncio
async def test_partially_running_with_a_different_service_down_is_not_settled(
    httpx_mock: Any, fake_time: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same status word, but now the main service is the one that is down."""
    monkeypatch.setenv("ARCANE_MCP_UPDATE_TIMEOUT", "10")
    arcane = FakeArcane(initial_status="partially running", final_status="partially running", one_shot_services=("migrate",))

    def respond(request: httpx.Request) -> httpx.Response:
        response = arcane(request)
        if request.url.path.endswith("/runtime") and arcane.redeployed:
            body = json.loads(response.content)
            body["data"]["runtimeServices"] = [
                {"name": "radarr", "image": IMAGE, "containerId": NEW_CONTAINER, "status": "exited"},
                {"name": "migrate", "image": "busybox", "status": "running"},
            ]
            return httpx.Response(200, json=body)
        return response

    httpx_mock.add_callback(respond, is_reusable=True)
    result = await run_update_project_images({"project_id": PROJECT_ID, "env_id": "0"})
    assert result["success"] is False and result["timed_out"] is True and result["verified"] is False


@pytest.mark.asyncio
async def test_tag_updates_are_reported_not_waited_for(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    """A 'tag' update (newer tag exists) is not applied by pull + redeploy; waiting 300 s for it to clear is pointless."""
    httpx_mock.add_callback(FakeArcane(update_still_pending=True, update_type="tag"), is_reusable=True)
    proposal, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)

    assert proposal["plan"]["not_applied"] == [{"service": "radarr", "updateType": "tag", "image": IMAGE, "latestVersion": "6.1.0"}]
    assert "update_project_services" in proposal["plan"]["note"]

    assert result["success"] is True and result["timed_out"] is False
    assert result["verified"] is False  # an update is still pending
    assert result["update_pending"] is True
    assert result["remaining_updates"] == [{"service": "radarr", "updateType": "tag", "image": IMAGE, "latestVersion": "6.1.0"}]
    assert "update_project_services" in result["note"]
    assert fake_time == []


@pytest.mark.asyncio
async def test_digest_update_that_stays_pending_still_times_out(
    ops_mcp: Any, httpx_mock: Any, fake_time: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_UPDATE_TIMEOUT", "10")
    httpx_mock.add_callback(FakeArcane(update_still_pending=True, update_type="digest"), is_reusable=True)
    proposal, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert "not_applied" not in proposal["plan"]
    assert result["success"] is False and result["timed_out"] is True and "remaining_updates" not in result


@pytest.mark.asyncio
async def test_unreadable_update_state_is_reported_as_unknown_not_as_no_update(httpx_mock: Any, fake_time: list[float]) -> None:
    """Regression: update_pending came back null with success: true and the same error line twice."""
    httpx_mock.add_callback(FakeArcane(updates_unreadable_after_redeploy=True), is_reusable=True)
    result = await run_update_project_images({"project_id": PROJECT_ID, "env_id": "0"})
    assert result["success"] is True  # pulled, redeployed, running
    assert result["verified"] is False
    assert result["update_pending"] == "unknown"
    assert "could not be read" in result["note"]
    assert len(result["errors"]) == 1 and result["errors"][0].startswith("could not read project update info: GET ")
    assert "developer.mozilla.org" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b'{"activityId":"act-pull","type":"activity"}\n{"log":"Pulling radarr"}\n',  # cut off before done
        b"",  # empty 200
        b"<html>proxy error</html>",  # a reverse proxy's page, status 200
    ],
)
async def test_cut_off_pull_stream_is_not_a_success_and_nothing_is_redeployed(
    ops_mcp: Any, httpx_mock: Any, fake_time: list[float], body: bytes
) -> None:
    """Regression: a stream without {"done": true} counted as a successful pull and the containers were recreated."""
    arcane = FakeArcane(pull=httpx.Response(200, content=body))
    httpx_mock.add_callback(arcane, is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert result["success"] is False and result["stage"] == "pull"
    assert result["pull"]["success"] is False and result["pull"]["incomplete"] is True
    assert "outcome is unknown" in result["pull"]["error"]
    assert "NOT redeployed" in result["error"]
    assert "POST /deploy?action=redeploy" not in arcane.calls
    assert get_audit_log().read_lines(5)[-1]["success"] is False


@pytest.mark.asyncio
async def test_cut_off_redeploy_stream_is_reported_as_unknown_outcome(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    arcane = FakeArcane(redeploy=httpx.Response(200, content=b"<html>proxy error</html>"))
    httpx_mock.add_callback(arcane, is_reusable=True)
    _, result = await propose_and_confirm(ops_mcp, project=PROJECT_ID)
    assert result["success"] is False and result["stage"] == "redeploy"
    assert result["redeploy"]["incomplete"] is True
    assert "outcome is unknown" in result["error"]
    assert fake_time == []  # no waiting after an unknown outcome


@pytest.mark.asyncio
async def test_confirm_reports_progress_for_each_stage_and_poll(ops_mcp: Any, httpx_mock: Any, fake_time: list[float]) -> None:
    """A run takes minutes; an MCP client that hears nothing times the request out and loses the summary."""
    from fastmcp import Client

    httpx_mock.add_callback(FakeArcane(settle_after_polls=2), is_reusable=True)
    seen: list[tuple[float, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append((progress, message))

    async with Client(ops_mcp) as client:
        proposal = (await client.call_tool("update_project_images", {"project": PROJECT_ID})).data
        result = (await client.call_tool("confirm_operation", {"token": proposal["confirmation_token"]}, progress_handler=on_progress)).data
    assert result["success"] is True
    messages = [message or "" for _, message in seen]
    assert messages[0] == "Pulling images for radarr"
    assert messages[1] == "Images pulled; redeploying radarr"
    assert len(messages) == 4 and all(m.startswith("Waiting for radarr to settle: status 'deploying'") for m in messages[2:])
    assert [progress for progress, _ in seen] == [1, 2, 3, 4]
    assert "progress notifications" in proposal["plan"]["duration"] and "wait=False" in proposal["plan"]["duration"]


def test_confirm_operation_schema_does_not_expose_the_context(ops_mcp: Any) -> None:
    import asyncio

    tool = asyncio.run(ops_mcp.get_tool("confirm_operation"))
    assert set(tool.parameters["properties"]) == {"token", "operation_hash"}


@pytest.mark.asyncio
async def test_unreadable_state_while_polling_times_out(httpx_mock: Any, fake_time: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """If the project cannot be read after the redeploy, the run ends as a timeout with the reason."""
    monkeypatch.setenv("ARCANE_MCP_UPDATE_TIMEOUT", "10")
    arcane = FakeArcane()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and arcane.redeployed:
            return httpx.Response(502, text="bad gateway")
        return arcane(request)

    httpx_mock.add_callback(respond, is_reusable=True)
    result = await run_update_project_images({"project_id": PROJECT_ID, "env_id": "0"})
    assert result["success"] is False and result["timed_out"] is True
    assert result["final_status"] is None
    assert any("could not read project" in error for error in result["errors"])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", 300.0),
        ("45", 45.0),
        ("0", 0.0),
        ("-3", 300.0),
        ("soon", 300.0),
        ("inf", 300.0),
        ("nan", 300.0),
        ("1e9", 3600.0),
        ("7200", 3600.0),
    ],
)
def test_update_timeout_env(monkeypatch: pytest.MonkeyPatch, raw: str, expected: float) -> None:
    """Never unbounded: inf / nan fall back to the default, anything above an hour is an hour."""
    monkeypatch.setenv("ARCANE_MCP_UPDATE_TIMEOUT", raw)
    assert workflows.update_timeout() == expected


@pytest.mark.parametrize(("raw", "expected"), [("", 5.0), ("10", 10.0), ("0", 1.0), ("0.01", 1.0), ("600", 60.0), ("inf", 5.0), ("x", 5.0)])
def test_poll_interval_env_is_never_a_busy_loop(monkeypatch: pytest.MonkeyPatch, raw: str, expected: float) -> None:
    """Regression: ARCANE_MCP_UPDATE_POLL_INTERVAL=0 polled Arcane 1600 times in 0.3 s."""
    monkeypatch.setenv("ARCANE_MCP_UPDATE_POLL_INTERVAL", raw)
    assert workflows.poll_interval() == expected


def test_service_images_tolerates_missing_data() -> None:
    assert service_images({}, {}) == {}
    assert service_images({"runtimeServices": None}, {"updateInfo": None}) == {}
    assert service_images(
        {"runtimeServices": [{"name": "a"}, {"image": "x"}, "junk"]}, {"updateInfo": {"serviceUpdates": {"b": None}}}
    ) == {"a": {}}


# ── the executor registry (safety.py) ─────────────────────────────────


def test_update_executor_is_registered_on_import() -> None:
    assert get_executor(UPDATE_PROJECT_IMAGES) is run_update_project_images


@pytest.mark.asyncio
async def test_custom_executor_runs_on_confirm_and_failure_is_audited(ops_mcp: Any, httpx_mock: Any) -> None:
    seen: list[dict[str, Any]] = []

    async def executor(args: dict[str, Any]) -> Any:
        seen.append(args)
        return {"success": False, "error": "step 2 failed"}

    register_executor("test_executor", executor)
    proposal = await propose_operation(action="test_action", target="t1", executor="test_executor", executor_args={"n": 1})
    assert set(proposal) == {"warning", "confirmation_token", "classification", "operation_hash", "target", "action"}
    result = await call_tool(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == {"success": False, "error": "step 2 failed"}
    assert seen == [{"n": 1}]
    assert httpx_mock.get_requests() == []
    last = get_audit_log().read_lines(5)[-1]
    assert last["success"] is False and last["error"] == "step 2 failed" and last["action"] == "test_action"


@pytest.mark.asyncio
async def test_executor_exception_becomes_an_mcp_error(ops_mcp: Any) -> None:
    async def executor(args: dict[str, Any]) -> Any:
        raise RuntimeError("exploded")

    register_executor("test_exploding", executor)
    proposal = await propose_operation(action="test_action", target="t1", executor="test_exploding")
    result = await call_tool_error(ops_mcp, "confirm_operation", token=proposal["confirmation_token"])
    assert result == "test_action failed: RuntimeError: exploded"
    assert get_audit_log().read_lines(5)[-1]["success"] is False


@pytest.mark.asyncio
async def test_propose_refuses_unknown_executor_and_endpoint_plus_executor() -> None:
    before = len(get_token_store())
    with pytest.raises(ValueError, match="No executor named"):
        await propose_operation(action="a", target="t", executor="no_such_executor")
    with pytest.raises(ValueError, match="exactly one"):
        await propose_operation(action="a", target="t", executor=UPDATE_PROJECT_IMAGES, endpoint="/api/agents/0/projects/x")
    with pytest.raises(ValueError, match="exactly one"):
        await propose_operation(action="a", target="t")
    assert len(get_token_store()) == before


# ── the route guard really follows the workflow ───────────────────────


def test_route_guard_drives_update_project_images_through_confirmation() -> None:
    """tests/test_spec_routes.py checks the pull/redeploy/poll requests against the spec, not just the lookup."""
    assert "update_project_images" in test_spec_routes.TOOL_SCHEMAS
    assert "update_project_images" not in test_spec_routes.NO_REQUEST_TOOLS
