"""Host-wide tools on a real Arcane: lists, monitoring, prune."""

from __future__ import annotations

import asyncio

import pytest

from .conftest import Session

pytestmark = pytest.mark.asyncio

LISTS = ("list_projects", "list_containers", "list_volumes", "list_networks", "list_images", "list_activities", "list_all_vulnerabilities")


@pytest.mark.parametrize("tool", LISTS)
async def test_lists(arcane: Session, tool: str) -> None:
    page = await arcane.ok(tool, limit=1)
    assert {"total", "returned", "start", "limit", "has_more", "items"} <= set(page)
    assert page["returned"] == len(page["items"]) <= 1


@pytest.mark.parametrize(
    "tool", ("get_docker_info", "get_docker_version", "get_vulnerability_summary_all", "check_system_upgrade", "check_all_image_updates")
)
async def test_monitoring(arcane: Session, tool: str) -> None:
    assert await arcane.ok(tool)


async def test_environments_and_events(arcane: Session) -> None:
    assert arcane.env in str(await arcane.ok_global("list_environments"))
    assert (await arcane.ok_global("list_events", limit=5))["items"]


async def test_prune(arcane: Session, name: str) -> None:
    """The dry run names the stopped container; the real run removes it and leaves the running ones alone."""
    from .test_live_projects import compose, only_container, start

    await start(arcane, name, compose())
    await arcane.ok("stop_container", container=(await only_container(arcane, name))["name"])
    stopped = await only_container(arcane, name)
    assert stopped["state"] == "exited", stopped
    running = {c["name"] for c in (await arcane.ok("list_containers", status="running"))["items"]}

    prompts = len(arcane.prompts)
    preview = await arcane.ok("prune_system")
    assert stopped["name"] in str(preview) and len(arcane.prompts) == prompts
    assert (await only_container(arcane, name))["name"] == stopped["name"], "the dry run removed something"

    started = await arcane.ok("prune_system", dry_run=False)
    assert started["started"] is True
    for _ in range(20):  # the prune runs in the background
        activity = await arcane.ok("get_activity", activity_id=started["activityId"])
        if "running" not in str(activity) and "queued" not in str(activity):
            break
        await asyncio.sleep(0.5)
    assert (await arcane.ok("list_containers", project=name))["total"] == 0, activity
    assert running <= {c["name"] for c in (await arcane.ok("list_containers", status="running"))["items"]}


async def test_upgrade_can_be_declined(arcane: Session) -> None:
    arcane.answer = "no"
    assert (await arcane.ok("trigger_upgrade"))["executed"] is False
