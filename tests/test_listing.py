"""The shared list helper: bounded paging, one result shape, compact projection."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastmcp.exceptions import ToolError

from arcane_mcp import budget
from arcane_mcp.client import agent_path, handle_api_errors
from arcane_mcp.listing import MAX_LIMIT, clean_params, clip, fetch_list, nested, pick, short_id

PATH = agent_path("0", "projects")
URL = "http://localhost:3552/api/agents/0/projects"


def _page_server(rows: list[dict[str, Any]], *, total: int | None = None, cap: int | None = None, with_next: bool = True) -> Any:
    """An httpx callback that pages ``rows`` like Arcane (``cap`` = server-side clamp on ``limit``)."""

    def respond(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("start", "0"))
        limit = int(request.url.params.get("limit", "20"))
        if cap is not None:
            limit = min(limit, cap)
        page = rows[start : start + limit]
        exact = request.url.params.get("includeTotal") == "true"
        pagination: dict[str, Any] = {"totalItems": (len(rows) if total is None or exact else total)}
        if with_next:
            pagination["hasNextPage"] = start + limit < len(rows)
        return httpx.Response(200, json={"success": True, "data": page, "pagination": pagination, "counts": {"all": len(rows)}})

    return respond


ROWS = [{"id": f"id-{i}", "name": f"n{i}", "heavy": "h" * 50} for i in range(250)]


def _compact(item: dict[str, Any]) -> dict[str, Any]:
    return pick(item, "id", "name")


@pytest.mark.asyncio
async def test_result_shape_and_defaults(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server(ROWS[:3]), is_reusable=True)
    result = await fetch_list(PATH, compact=_compact)
    assert result == {
        "total": 3,
        "returned": 3,
        "start": 0,
        "limit": 50,
        "has_more": False,
        "items": [{"id": "id-0", "name": "n0"}, {"id": "id-1", "name": "n1"}, {"id": "id-2", "name": "n2"}],
    }
    request = httpx_mock.get_requests()[0]
    assert dict(request.url.params) == {"start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_only_set_filters_reach_the_query_string(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server([]), is_reusable=True)
    await fetch_list(PATH, params={"search": "radarr", "status": None, "inUse": False, "includeInternal": True, "tags": ""})
    params = dict(httpx_mock.get_requests()[0].url.params)
    assert params == {"search": "radarr", "inUse": "false", "includeInternal": "true", "tags": "", "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_pages_only_until_limit(httpx_mock: Any) -> None:
    """limit=130 -> two requests (100 + 30), not all 250 rows."""
    httpx_mock.add_callback(_page_server(ROWS), is_reusable=True)
    result = await fetch_list(PATH, limit=130, start=10, compact=_compact)
    assert result["returned"] == 130
    assert result["items"][0]["id"] == "id-10"
    assert result["items"][-1]["id"] == "id-139"
    assert result["total"] == 250
    assert result["has_more"] is True
    assert result["next_start"] == 140
    sent = [(r.url.params["start"], r.url.params["limit"]) for r in httpx_mock.get_requests()]
    assert sent == [("10", "100"), ("110", "30")]


@pytest.mark.asyncio
async def test_last_page_has_no_more(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server(ROWS), is_reusable=True)
    result = await fetch_list(PATH, limit=50, start=220)
    assert result["returned"] == 30
    assert result["has_more"] is False
    assert "next_start" not in result
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_server_side_clamp_is_followed(httpx_mock: Any) -> None:
    """Projects' in-memory filters clamp limit; the helper keeps paging by what it got."""
    httpx_mock.add_callback(_page_server(ROWS, cap=20), is_reusable=True)
    result = await fetch_list(PATH, limit=50)
    assert result["returned"] == 50
    assert [r.url.params["start"] for r in httpx_mock.get_requests()] == ["0", "20", "40"]
    assert result["has_more"] is True


@pytest.mark.asyncio
async def test_include_total_is_sent_once_and_minus_one_is_not_a_total(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server(ROWS, total=-1), is_reusable=True)
    result = await fetch_list(PATH, limit=150, include_total=True)
    assert result["total"] == 250
    flags = [r.url.params.get("includeTotal") for r in httpx_mock.get_requests()]
    assert flags == ["true", None]


@pytest.mark.asyncio
async def test_unknown_total_is_null_and_has_more_comes_from_has_next_page(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server(ROWS, total=-1), is_reusable=True)
    result = await fetch_list(PATH, limit=10)
    assert result["total"] is None
    assert result["has_more"] is True
    assert "includeTotal" not in httpx_mock.get_requests()[0].url.params


@pytest.mark.asyncio
async def test_has_more_falls_back_to_total_without_has_next_page(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server(ROWS, with_next=False), is_reusable=True)
    assert (await fetch_list(PATH, limit=10))["has_more"] is True
    assert (await fetch_list(PATH, limit=10, start=245))["has_more"] is False


@pytest.mark.asyncio
async def test_server_ignoring_limit_is_cut_to_limit(httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"data": ROWS[:40], "pagination": {}})
    result = await fetch_list(PATH, limit=5)
    assert result["returned"] == 5
    assert result["has_more"] is True
    assert result["total"] is None


@pytest.mark.asyncio
async def test_empty_page_stops_even_if_envelope_claims_more(httpx_mock: Any) -> None:
    httpx_mock.add_response(json={"data": [], "pagination": {"hasNextPage": True, "totalItems": -1}})
    result = await fetch_list(PATH)
    assert result["items"] == [] and result["has_more"] is False
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_unpaginated_endpoint_is_sliced_client_side(httpx_mock: Any) -> None:
    """Webhooks: no query parameters at all, whole list in one answer."""
    httpx_mock.add_response(json={"success": True, "data": ROWS[:30]})
    result = await fetch_list(PATH, paginated=False, limit=10, start=5, compact=_compact)
    assert result["total"] == 30
    assert result["returned"] == 10
    assert result["items"][0]["id"] == "id-5"
    assert result["has_more"] is True and result["next_start"] == 15
    assert httpx_mock.get_requests()[0].url.query == b""


@pytest.mark.asyncio
async def test_unpaginated_with_server_cap_reports_no_total(httpx_mock: Any) -> None:
    """Updater history: ``limit`` only; ask for one more than needed to learn has_more."""
    httpx_mock.add_response(json={"success": True, "data": ROWS[:11]})
    result = await fetch_list(PATH, paginated=False, params={"limit": 11}, limit=10, total_exact=False)
    assert result["total"] is None
    assert result["returned"] == 10
    assert result["has_more"] is True
    assert dict(httpx_mock.get_requests()[0].url.params) == {"limit": "11"}


@pytest.mark.asyncio
async def test_bare_array_response(httpx_mock: Any) -> None:
    httpx_mock.add_response(json=ROWS[:3])
    result = await fetch_list(PATH, paginated=False)
    assert result["returned"] == 3 and result["total"] == 3


@pytest.mark.asyncio
async def test_detail_returns_full_records(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server(ROWS[:2]), is_reusable=True)
    compact = await fetch_list(PATH, compact=_compact)
    full = await fetch_list(PATH, compact=_compact, detail=True)
    assert compact["items"][0] == {"id": "id-0", "name": "n0"}
    assert full["items"][0] == ROWS[0]


@pytest.mark.asyncio
async def test_extra_keys_are_copied(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server(ROWS[:2]), is_reusable=True)
    result = await fetch_list(PATH, extra_keys=("counts", "warnings"))
    assert result["counts"] == {"all": 2}
    assert "warnings" not in result
    assert list(result)[-1] == "items"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"), [({"limit": 0}, "limit"), ({"limit": -5}, "limit"), ({"start": -1}, "start"), ({"limit": True}, "limit")]
)
async def test_bad_limit_or_start_is_an_error_without_a_request(httpx_mock: Any, kwargs: dict[str, Any], message: str) -> None:
    @handle_api_errors
    async def tool() -> Any:
        return await fetch_list(PATH, **kwargs)

    with pytest.raises(ToolError, match=f"tool failed: {message} must be"):
        await tool()
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_limit_is_clamped(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_page_server(ROWS[:1]), is_reusable=True)
    result = await fetch_list(PATH, limit=10**6)
    assert result["limit"] == MAX_LIMIT


@pytest.mark.asyncio
async def test_budget_cuts_the_list_and_names_the_filters(httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(budget.ENV_VAR, "1500")
    httpx_mock.add_callback(_page_server(ROWS), is_reusable=True)
    result = await fetch_list(PATH, limit=100, detail=True, filters_hint="Filters: search, status.")
    assert budget.serialized_size(result) <= 1500
    assert result["truncated"] is True
    assert result["returned"] == len(result["items"]) < 100
    assert result["has_more"] is True
    assert result["next_start"] == result["returned"]
    assert result["total"] == 250
    assert "Filters: search, status." in result["hint"]


@pytest.mark.asyncio
async def test_http_error_propagates(httpx_mock: Any) -> None:
    httpx_mock.add_response(status_code=422, json={"detail": "bad filter"})
    with pytest.raises(httpx.HTTPStatusError):
        await fetch_list(PATH, params={"updates": "nope"})


# ── projection helpers ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("sha256:" + "ab12" * 16, "ab12ab12ab12"),
        ("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef", "0123456789ab"),
        ("ABCDEF0123456789", "ABCDEF012345"),
        ("abc123", "abc123"),  # already short
        ("0b8f4c1e-7a3d-4c55-9e0f-2a6f3b1c9d10", "0b8f4c1e-7a3d-4c55-9e0f-2a6f3b1c9d10"),  # a UUID is never shortened
        ("my_volume_name_that_is_long", "my_volume_name_that_is_long"),
        (None, None),
        (17, 17),
    ],
)
def test_short_id(value: Any, expected: Any) -> None:
    assert short_id(value) == expected


def test_pick_tolerates_missing_keys_and_renames() -> None:
    item = {"id": "1", "name": "", "state": None, "updateStrategy": "auto", "zero": 0, "flag": False}
    assert pick(item, "id", "name", "state", "missing", "zero", "flag", update="updateStrategy", gone="nope") == {
        "id": "1",
        "zero": 0,
        "flag": False,
        "update": "auto",
    }
    assert pick({}, "id") == {}


def test_nested_and_clip() -> None:
    assert nested({"updateInfo": {"hasUpdate": True}}, "updateInfo", "hasUpdate") is True
    assert nested({"updateInfo": None}, "updateInfo", "hasUpdate") is None
    assert nested({}, "a", "b") is None
    assert nested(None, "a") is None
    assert clip("x" * 300, 10) == "x" * 10 + "..."
    assert clip("short") == "short"
    assert clip(None) is None


def test_clean_params() -> None:
    assert clean_params({"a": None, "b": True, "c": False, "d": 0, "e": "x"}) == {"b": "true", "c": "false", "d": 0, "e": "x"}
    assert clean_params(None) == {}
