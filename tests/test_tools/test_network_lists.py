"""list_networks filters / compact output / paging, and the ``container`` argument of connect/disconnect."""

from __future__ import annotations

from typing import Any

import pytest

from arcane_mcp import budget
from tests.conftest import call_tool
from tests.spec_utils import load_spec

ROUTE = "/agents/{id}/networks"
FULL_ID = "9b8c7d6e5f4a" + "1" * 52

#: python argument -> (value passed to the tool, API query name, value on the wire)
FILTERS: dict[str, tuple[Any, str, str]] = {
    "search": ("media", "search", "media"),
    "in_use": (False, "inUse", "false"),
    "label": ("com.docker.compose.project=media", "label", "com.docker.compose.project=media"),
    "sort": ("created", "sort", "created"),
    "order": ("desc", "order", "desc"),
}
API_NAMES = [api for _, api, _ in FILTERS.values()]


def full_network(index: int, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"{index:012x}" + "c" * 52,
        "name": f"stack{index}_default",
        "driver": "bridge",
        "scope": "local",
        "created": "2026-01-01T00:00:00Z",
        "inUse": index % 2 == 0,
        "isDefault": False,
        "ipam": {"driver": "default", "config": [{"subnet": f"172.{20 + index % 200}.0.0/16", "gateway": f"172.{20 + index % 200}.0.1"}]},
        "labels": {"com.docker.compose.project": f"stack{index}", "com.docker.compose.network": "default", "note": "x" * 300},
        "options": {"com.docker.network.bridge.name": f"br-{index:012x}"},
    }
    record.update(overrides)
    return record


SIXTY = [full_network(i) for i in range(60)]


def envelope(rows: list[Any], total: int | None = None, has_next: bool = False, **extra: Any) -> dict[str, Any]:
    return {
        "success": True,
        "data": rows,
        "pagination": {"hasNextPage": has_next, "totalItems": len(rows) if total is None else total},
        **extra,
    }


@pytest.mark.parametrize("param", [*API_NAMES, "start", "limit"])
def test_every_list_networks_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", ROUTE, param)


def test_list_networks_exposes_every_filter_the_spec_has() -> None:
    assert set(load_spec().query_params("GET", ROUTE)) == {*API_NAMES, "start", "limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", list(FILTERS))
async def test_each_filter_reaches_the_query_string(mcp: Any, httpx_mock: Any, argument: str) -> None:
    value, api_name, wire = FILTERS[argument]
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_networks", **{argument: value})
    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/networks"
    assert dict(request.url.params) == {api_name: wire, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_all_filters_and_paging_together(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_networks", limit=5, start=10, **{arg: value for arg, (value, _, _) in FILTERS.items()})
    expected = {api: wire for _, api, wire in FILTERS.values()}
    assert dict(httpx_mock.get_requests()[0].url.params) == {**expected, "start": "10", "limit": "5"}


@pytest.mark.asyncio
async def test_unset_filters_are_not_sent(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_networks")
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_in_use_true_is_sent_as_the_word_true(mcp: Any, httpx_mock: Any) -> None:
    """``inUse`` is a string-typed boolean in the spec; the handler compares it with "true"/"false"."""
    httpx_mock.add_response(json=envelope([]))
    await call_tool(mcp, "list_networks", in_use=True)
    assert httpx_mock.get_requests()[0].url.params["inUse"] == "true"


@pytest.mark.asyncio
async def test_compact_items_by_default(mcp: Any, httpx_mock: Any) -> None:
    rows = [SIXTY[0], full_network(1, name="bridge", isDefault=True), {}, {"id": "sha256:" + FULL_ID, "name": "n"}]
    httpx_mock.add_response(json=envelope(rows, counts={"inuse": 2, "unused": 2, "total": 4}))
    result = await call_tool(mcp, "list_networks")
    assert result["items"] == [
        {"id": "000000000000", "name": "stack0_default", "driver": "bridge", "scope": "local", "inUse": True},
        {"id": "000000000001", "name": "bridge", "driver": "bridge", "scope": "local", "inUse": False, "isDefault": True},
        {},
        {"id": "9b8c7d6e5f4a", "name": "n"},
    ]
    assert result["counts"] == {"inuse": 2, "unused": 2, "total": 4}
    assert (result["total"], result["returned"], result["has_more"]) == (4, 4, False)
    assert "next_start" not in result


@pytest.mark.asyncio
async def test_detail_returns_the_full_records(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY[:2]))
    result = await call_tool(mcp, "list_networks", detail=True)
    assert result["items"] == SIXTY[:2]


@pytest.mark.asyncio
async def test_has_more_and_next_start(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY[20:30], total=60, has_next=True))
    result = await call_tool(mcp, "list_networks", limit=10, start=20)
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "20", "limit": "10"}
    assert (result["total"], result["returned"], result["has_more"], result["next_start"]) == (60, 10, True, 30)


@pytest.mark.asyncio
async def test_detail_list_is_cut_to_the_budget_with_a_hint(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=envelope(SIXTY[:50], total=60, has_next=True))
    compact = await call_tool(mcp, "list_networks")
    assert "truncated" not in compact and compact["returned"] == 50

    httpx_mock.add_response(json=envelope(SIXTY[:50], total=60, has_next=True))
    result = await call_tool(mcp, "list_networks", detail=True)
    assert budget.serialized_size(result) <= budget.DEFAULT_MAX_RESPONSE_CHARS
    assert result["truncated"] is True
    assert 0 < result["returned"] < 50
    assert "Filters: search, in_use, label." in result["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["connect_container_to_network", "disconnect_container_from_network"])
async def test_connect_and_disconnect_take_container_name_or_id(mcp: Any, httpx_mock: Any, tool_name: str) -> None:
    """Breaking rename ``container_id`` -> ``container``; Docker's NetworkConnect/Disconnect take a name or an ID."""
    tool = await mcp.get_tool(tool_name)
    assert "container" in tool.parameters["properties"]
    assert "container_id" not in tool.parameters["properties"]
    assert "name or ID" in tool.parameters["properties"]["container"]["description"]

    httpx_mock.add_response(method="POST", json={"success": True})
    await call_tool(mcp, tool_name, network_id="net1", container="radarr")
    import json

    assert json.loads(httpx_mock.get_requests()[0].content)["containerId"] == "radarr"
