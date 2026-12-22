"""Live tests: the real MCP server, over the in-memory client, against a real Arcane that may be destroyed.

Skipped unless ``ARCANE_LIVE_URL`` and ``ARCANE_LIVE_API_KEY`` are set.  They create, change, remove and
prune, so they refuse every Docker host whose engine does not carry the label ``arcane-mcp.live-test=1``
(``/etc/docker/daemon.json``: ``{"labels": ["arcane-mcp.live-test=1"]}``).  See ``tests/live/README.md``.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult

URL = os.environ.get("ARCANE_LIVE_URL", "")
KEY = os.environ.get("ARCANE_LIVE_API_KEY", "")
LABEL = "arcane-mcp.live-test=1"
#: A planted secret: no result, prompt or error text may ever contain it.
SECRET = "planted-secret-7f3a"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if URL and KEY:
        return
    here = os.path.dirname(__file__)
    for item in items:
        if str(item.path).startswith(here):
            item.add_marker(pytest.mark.skip(reason="live tests need ARCANE_LIVE_URL and ARCANE_LIVE_API_KEY"))


@pytest.fixture(scope="session")
def hosts() -> dict[str, str]:
    """``{"local": "0", "remote": "<uuid>"}``; fails when a host is not marked as a test host."""
    found = {"local": "0"}
    with httpx.Client(base_url=URL, headers={"X-Api-Key": KEY}, timeout=30) as http:
        for env in http.get("/api/agents").raise_for_status().json()["data"]:
            if env["id"] != "0" and env.get("connected"):
                found.setdefault("remote", env["id"])
        for env_id in found.values():
            info = http.get(f"/api/agents/{env_id}/system/docker/info").raise_for_status().json()
            labels = (info.get("data") or info).get("Labels") or []
            if LABEL not in labels:
                pytest.exit(f"Docker host of environment {env_id} has no label {LABEL}: refusing to run live tests on it", returncode=3)
    return found


@pytest.fixture(params=["local", "remote"])
def env_id(request: pytest.FixtureRequest, hosts: dict[str, str]) -> str:
    if request.param not in hosts:
        pytest.skip(f"no {request.param} environment is connected")
    return hosts[request.param]


@pytest.fixture(autouse=True)
def setup_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Overrides the fake server address of ``tests/conftest.py``."""
    monkeypatch.setenv("ARCANE_BASE_URL", URL)
    monkeypatch.setenv("ARCANE_API_KEY", KEY)
    monkeypatch.setenv("ARCANE_MCP_TOOLSET", "full")


@pytest.fixture(autouse=True)
def fake_time() -> None:
    """Overrides the fake clock of ``tests/conftest.py``: a real container takes real time."""


class Session:
    """The MCP client of one test: ``ok`` / ``error`` call a tool, ``answer`` is what the user replies to prompts."""

    def __init__(self, env: str) -> None:
        self.env = env
        self.answer = "yes"
        self.prompts: list[str] = []
        self.client: Client[Any]

    async def elicit(self, message: str, response_type: Any, params: Any, context: Any) -> Any:
        self.prompts.append(message)
        assert SECRET not in message
        return ElicitResult(action="accept", content=response_type(value=self.answer))

    async def _call(self, tool: str, args: dict[str, Any]) -> tuple[bool, str]:
        result = await self.client.call_tool(tool, args, raise_on_error=False)
        text = getattr(result.content[0], "text", "") if result.content else ""
        assert SECRET not in text, f"{tool} leaked the planted secret"
        assert KEY not in text, f"{tool} leaked the API key"
        return result.is_error, text

    async def ok(self, tool: str, **args: Any) -> Any:
        failed, text = await self._call(tool, {"env_id": self.env, **args})
        assert not failed, text
        return json.loads(text)

    async def ok_global(self, tool: str, **args: Any) -> Any:
        """A tool that takes no ``env_id``."""
        failed, text = await self._call(tool, args)
        assert not failed, text
        return json.loads(text)

    async def error(self, tool: str, **args: Any) -> str:
        failed, text = await self._call(tool, {"env_id": self.env, **args})
        assert failed, f"{tool} was expected to fail: {text[:500]}"
        return text


@pytest_asyncio.fixture
async def arcane(env_id: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Session]:
    from arcane_mcp import client, safety, server

    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, "elicit")
    monkeypatch.setattr(client, "_client", None)  # bound to the previous test's event loop
    session = Session(env_id)
    async with Client(server.build_server(), elicitation_handler=session.elicit) as session.client:
        yield session
    if client._client is not None:
        await client._client.aclose()


@pytest_asyncio.fixture
async def name(arcane: Session) -> AsyncIterator[str]:
    """A project name of its own; whatever the test left under it is removed, volumes and files included."""
    project = f"live-{uuid.uuid4().hex[:8]}"
    yield project
    arcane.answer = "yes"
    await arcane._call("remove_project", {"env_id": arcane.env, "project": project, "remove_files": True, "remove_volumes": True})
