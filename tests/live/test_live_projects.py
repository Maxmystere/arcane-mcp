"""The life of a Compose project on a real Arcane, on the local host and through a remote agent."""

from __future__ import annotations

from typing import Any

import pytest

from .conftest import SECRET, Session

pytestmark = pytest.mark.asyncio

IMAGE = "busybox:1.36"


def compose(command: str = "echo hello-live; echo DB_PASSWORD=$$DB_PASSWORD; sleep 3600", image: str = IMAGE, extra: str = "") -> str:
    return f"""services:
  app:
    image: {image}
    init: true
    command: ["sh", "-c", "{command}"]
{extra}"""


async def start(arcane: Session, name: str, text: str) -> Any:
    await arcane.ok("deploy_project", project_name=name, compose_content=text)
    return await arcane.ok("project_up", project=name)


async def only_container(arcane: Session, name: str) -> dict[str, Any]:
    found = await arcane.ok("list_containers", project=name)
    assert found["total"] == 1, found
    item: dict[str, Any] = found["items"][0]
    return item


async def test_life_of_a_project(arcane: Session, name: str) -> None:
    text = compose(
        "echo note-live > /conf/note.txt; echo hello-live; sleep 3600",
        extra="    volumes: ['data:/data', './conf:/conf']\nvolumes: {data: {}}\n",
    )

    await arcane.ok("deploy_project", project_name=name, compose_content=text)
    assert name in arcane.prompts[-1] and IMAGE in arcane.prompts[-1]
    listed = await arcane.ok("list_projects", search=name)
    assert [p["name"] for p in listed["items"]] == [name]
    assert (await arcane.ok("list_containers", project=name))["total"] == 0  # created stopped

    up = await arcane.ok("project_up", project=name)
    assert up["success"] is True and up["activityId"]
    container = await only_container(arcane, name)
    assert container["state"] == "running"
    assert await arcane.ok("get_activity", activity_id=up["activityId"])

    project = await arcane.ok("get_project", project=name)
    assert name in str(project) and "running" in str(project)
    assert IMAGE in str(await arcane.ok("get_project_compose", project=name))
    assert "note-live" in str(await arcane.ok("get_project_file", project=name, path="conf/note.txt"))
    refused = await arcane.error("get_project_file", project=name, path="compose.yaml")
    assert "project configuration" in refused and "for the reason in the message" in refused
    assert "app" in str(await arcane.ok("get_project_runtime", project=name))
    assert name in str(await arcane.ok("find_project", name=name))

    logs = await arcane.ok("get_container_logs", container=container["name"])
    assert any("hello-live" in line for line in logs["lines"]), logs
    assert await arcane.ok("restart_project", project=name)

    await arcane.ok("update_project", project=name, compose_content=text.replace("hello-live", "second-version"))
    assert "second-version" in arcane.prompts[-1], "the prompt shows no diff"
    await arcane.ok("project_up", project=name)
    logs = await arcane.ok("get_container_logs", container=container["name"])
    assert any("second-version" in line for line in logs["lines"]), logs

    await arcane.ok("project_down", project=name)
    assert (await arcane.ok("list_containers", project=name))["total"] == 0
    volumes = await arcane.ok("list_volumes", search=name)
    assert volumes["total"] == 1, "project_down must keep the volume"

    await arcane.ok("remove_project", project=name, remove_files=True, remove_volumes=True)
    assert (await arcane.ok("list_projects", search=name))["total"] == 0
    assert (await arcane.ok("list_volumes", search=name))["total"] == 0


async def test_remove_keeps_the_volume_unless_asked(arcane: Session, name: str) -> None:
    await start(arcane, name, compose(extra="    volumes: [data:/data]\nvolumes: {data: {}}\n"))
    await arcane.ok("remove_project", project=name, remove_files=True)
    left = await arcane.ok("list_volumes", search=name)
    assert left["total"] == 1
    await arcane.ok("remove_volume", name=left["items"][0]["name"])


async def test_secrets_stay_hidden(arcane: Session, name: str) -> None:
    """``Session`` checks every result and prompt for the planted value."""
    text = compose(extra="    environment:\n      DB_PASSWORD: ${DB_PASSWORD?set it in .env}\n")
    refused = await arcane.error("deploy_project", project_name=name, compose_content=text)
    assert "DB_PASSWORD" in refused, "Arcane's reason must reach the agent"

    plain = compose(extra="    environment:\n      OTHER: x\n")
    await arcane.ok("deploy_project", project_name=name, compose_content=plain)
    await arcane.ok("update_project", project=name, compose_content=text, env_content=f"DB_PASSWORD={SECRET}\n")
    assert "DB_PASSWORD" in arcane.prompts[-1], "the prompt does not name the changed variable"
    await arcane.ok("project_up", project=name)
    container = await only_container(arcane, name)
    for tool, args in (
        ("get_project", {"project": name}),
        ("get_project_compose", {"project": name}),
        ("get_project_runtime", {"project": name}),
        ("inspect_container", {"container": container["name"]}),
        ("list_containers", {"project": name, "detail": True}),
        ("list_projects", {"search": name, "detail": True}),
        ("get_container_logs", {"container": container["name"]}),
    ):
        assert await arcane.ok(tool, **args)
    revealed = await arcane.client.call_tool("get_project_compose", {"env_id": arcane.env, "project": name, "reveal_secrets": True})
    assert SECRET in str(revealed.content), "the value was never saved, so the checks above prove nothing"


async def test_no_changes_nothing(arcane: Session, name: str) -> None:
    arcane.answer = "no"
    result = await arcane.ok("deploy_project", project_name=name, compose_content=compose())
    assert result["status"] == "declined" and result["executed"] is False
    assert (await arcane.ok("list_projects", search=name))["total"] == 0


async def test_failed_deployment_says_why(arcane: Session, name: str) -> None:
    text = compose(extra="    networks: [nope]\nnetworks: {nope: {external: true}}\n")
    await arcane.ok("deploy_project", project_name=name, compose_content=text)
    message = await arcane.error("project_up", project=name)
    assert "nope" in message and "could not be found" in message, message


async def test_update_images(arcane: Session, name: str) -> None:
    """An old image under the project's tag: Arcane reports the update, and the tool installs it."""
    await arcane.ok("pull_image", image="busybox:1.35")
    await arcane.ok("tag_image", source="busybox:1.35", target="busybox:1.37")
    await start(arcane, name, compose(image="busybox:1.37"))
    before = (await arcane.ok("inspect_container", container=(await only_container(arcane, name))["name"]))["data"]
    await arcane.ok("check_all_image_updates")
    assert name in str(await arcane.ok("projects_with_updates"))

    summary = await arcane.ok("update_project_images", project=name)
    assert summary["success"] is True, summary
    after = (await arcane.ok("inspect_container", container=(await only_container(arcane, name))["name"]))["data"]
    assert before["id"] != after["id"], summary
    assert name not in str(await arcane.ok("projects_with_updates"))
