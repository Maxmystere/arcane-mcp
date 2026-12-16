"""list_images / list_image_vulnerabilities: filters, compact output, paging, short image IDs.

Arcane keeps vulnerability scans under the complete image ID, so the image
vulnerability tools turn the short ID that ``list_images`` shows into the full
one with a single inspect request before they ask for the report.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.conftest import call_tool
from tests.spec_utils import load_spec

BASE = "http://localhost:3552/api/agents/0"
FULL_ID = "sha256:" + "4f9a" * 16
SHORT_ID = "4f9a" * 3


def page(rows: list[Any], total: int | None = None, has_next: bool = False) -> dict[str, Any]:
    return {
        "success": True,
        "data": rows,
        "pagination": {"hasNextPage": has_next, "totalItems": len(rows) if total is None else total},
    }


def full_image(index: int = 0, **overrides: Any) -> dict[str, Any]:
    """An ``ImageSummary`` roughly as heavy as a real one (labels, digests, usedBy, update info)."""
    digest = f"{index + 10:02x}" * 32
    record: dict[str, Any] = {
        "id": f"sha256:{digest}",
        "repo": f"ghcr.io/example/app{index}",
        "tag": "latest",
        "repoTags": [f"ghcr.io/example/app{index}:latest"],
        "repoDigests": [f"ghcr.io/example/app{index}@sha256:{digest}"],
        "created": 1765000000,
        "size": 123456789 + index,
        "virtualSize": 123456789 + index,
        "inUse": index % 2 == 0,
        "labels": {f"org.opencontainers.image.label{i}": "x" * 40 for i in range(10)},
        "usedBy": [{"type": "container", "id": "c" * 64, "name": f"app{index}"}],
        "updateInfo": {
            "hasUpdate": index % 3 == 0,
            "updateType": "digest",
            "currentVersion": "1.0.0",
            "latestVersion": "1.1.0",
            "currentDigest": "sha256:" + "a" * 64,
            "latestDigest": "sha256:" + "b" * 64,
            "checkTime": "2026-12-01T00:00:00Z",
            "responseTimeMs": 120,
            "error": "",
        },
        "vulnerabilityScan": {"imageId": f"sha256:{digest}", "status": "completed", "summary": {"critical": 1, "total": 9}},
    }
    record.update(overrides)
    return record


# ── list_images: filters ──────────────────────────────────────────────

IMAGE_FILTERS: dict[str, tuple[str, Any, str]] = {
    # python argument: (API parameter, value passed, value on the wire)
    "search": ("search", "nginx", "nginx"),
    "in_use": ("inUse", False, "false"),
    "updates": ("updates", "has_update", "has_update"),
    "hardened": ("hardened", "true", "true"),
    "label": ("label", "maintainer=me", "maintainer=me"),
    "sort": ("sort", "size", "size"),
    "order": ("order", "desc", "desc"),
}
IMAGE_API_PARAMS = [api for api, _, _ in IMAGE_FILTERS.values()]


@pytest.mark.parametrize("param", [*IMAGE_API_PARAMS, "start", "limit"])
def test_every_list_images_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", "/agents/{id}/images", param)


def test_list_images_exposes_every_filter_the_spec_has() -> None:
    assert set(load_spec().query_params("GET", "/agents/{id}/images")) == {*IMAGE_API_PARAMS, "start", "limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", list(IMAGE_FILTERS))
async def test_each_list_images_filter_reaches_the_query_string(mcp: Any, httpx_mock: Any, argument: str) -> None:
    api_name, value, wire = IMAGE_FILTERS[argument]
    httpx_mock.add_response(json=page([]))
    await call_tool(mcp, "list_images", **{argument: value})
    request = httpx_mock.get_requests()[0]
    assert request.url.path == "/api/agents/0/images"
    assert dict(request.url.params) == {api_name: wire, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_list_images_all_filters_and_paging_together(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=page([]))
    await call_tool(mcp, "list_images", limit=5, start=10, **{arg: value for arg, (_, value, _) in IMAGE_FILTERS.items()})
    expected = {api: wire for api, _, wire in IMAGE_FILTERS.values()}
    assert dict(httpx_mock.get_requests()[0].url.params) == {**expected, "start": "10", "limit": "5"}


@pytest.mark.asyncio
async def test_list_images_in_use_true_is_sent_as_the_word_true(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=page([]))
    await call_tool(mcp, "list_images", in_use=True)
    assert httpx_mock.get_requests()[0].url.params["inUse"] == "true"


@pytest.mark.asyncio
async def test_list_images_unset_filters_are_not_sent(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=page([]))
    await call_tool(mcp, "list_images")
    assert set(httpx_mock.get_requests()[0].url.params) == {"start", "limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), [("updates", "true"), ("order", "sideways"), ("sort", "name")])
async def test_list_images_enum_filters_are_validated_by_the_schema(mcp: Any, httpx_mock: Any, argument: str, value: str) -> None:
    from fastmcp.exceptions import ToolError
    from pydantic import ValidationError

    with pytest.raises((ToolError, ValidationError)):
        await call_tool(mcp, "list_images", **{argument: value})
    assert httpx_mock.get_requests() == []


# ── list_images: compact vs detail ────────────────────────────────────


@pytest.mark.asyncio
async def test_list_images_compact_items_by_default(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_image(0), full_image(1)]
    httpx_mock.add_response(json=page(rows))
    result = await call_tool(mcp, "list_images")
    assert result["items"] == [
        {
            "id": "0a" * 6,
            "repoTags": ["ghcr.io/example/app0:latest"],
            "size": 123456789,
            "inUse": True,
            "hasUpdate": True,
            "latestVersion": "1.1.0",
        },
        {
            "id": "0b" * 6,
            "repoTags": ["ghcr.io/example/app1:latest"],
            "size": 123456790,
            "inUse": False,
            "hasUpdate": False,
        },
    ]
    assert {key: result[key] for key in ("total", "returned", "start", "limit", "has_more")} == {
        "total": 2,
        "returned": 2,
        "start": 0,
        "limit": 50,
        "has_more": False,
    }


@pytest.mark.asyncio
async def test_list_images_compact_edge_cases(mcp: Any, httpx_mock: Any) -> None:
    """Dangling image, never-checked image, failed update check, and an empty record."""
    rows = [
        {"id": FULL_ID, "repoTags": None, "size": 5, "inUse": False},
        {"id": FULL_ID, "repoTags": ["a:1"], "size": 5, "inUse": True, "updateInfo": {"hasUpdate": False, "error": "x" * 500}},
        {},
    ]
    httpx_mock.add_response(json=page(rows))
    result = await call_tool(mcp, "list_images")
    dangling, failed, empty = result["items"]
    assert dangling == {"id": SHORT_ID, "repoTags": [], "size": 5, "inUse": False}
    assert "hasUpdate" not in dangling  # unknown, not "false"
    assert failed["hasUpdate"] is False
    assert failed["updateError"] == "x" * 120 + "..."
    assert empty == {}


@pytest.mark.asyncio
async def test_list_images_detail_returns_the_full_records(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_image(0), full_image(1)]
    httpx_mock.add_response(json=page(rows))
    result = await call_tool(mcp, "list_images", detail=True)
    assert result["items"] == rows


@pytest.mark.asyncio
async def test_list_images_default_output_is_small(mcp: Any, httpx_mock: Any) -> None:
    rows = [full_image(i) for i in range(50)]
    assert len(json.dumps(rows)) > 60_000
    httpx_mock.add_response(json=page(rows))
    result = await call_tool(mcp, "list_images")
    assert result["returned"] == 50
    assert "truncated" not in result
    assert len(json.dumps(result)) < 8_000


# ── list_images: paging and truncation ────────────────────────────────


@pytest.mark.asyncio
async def test_list_images_has_more_and_next_start(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=page([full_image(i) for i in range(5)], total=42, has_next=True))
    result = await call_tool(mcp, "list_images", limit=5, start=10)
    assert dict(httpx_mock.get_requests()[0].url.params) == {"start": "10", "limit": "5"}
    assert (result["total"], result["returned"], result["has_more"], result["next_start"]) == (42, 5, True, 15)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"limit": 0}, {"start": -1}])
async def test_list_images_rejects_bad_paging_without_a_request(mcp: Any, httpx_mock: Any, arguments: dict[str, int]) -> None:
    result = await call_tool(mcp, "list_images", **arguments)
    assert "error" in result
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_list_images_detail_is_cut_to_the_budget_with_a_filter_hint(
    mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARCANE_MCP_MAX_RESPONSE_CHARS", "6000")
    httpx_mock.add_response(json=page([full_image(i) for i in range(50)]))
    result = await call_tool(mcp, "list_images", detail=True)
    assert result["truncated"] is True
    assert 0 < result["returned"] < 50
    assert "Filters: search, in_use, updates, hardened, label." in result["hint"]
    assert len(json.dumps(result)) <= 6000


# ── list_image_vulnerabilities ────────────────────────────────────────

VULN_LIST = "/agents/{id}/images/{imageId}/vulnerabilities/list"
VULN_FILTERS = {"search": "openssl", "severity": "CRITICAL,HIGH", "sort": "severity", "order": "desc"}
FINDING = {
    "vulnerabilityId": "CVE-2024-0001",
    "severity": "HIGH",
    "pkgName": "openssl",
    "installedVersion": "3.0.1",
    "fixedVersion": "3.0.2",
    "title": "openssl: " + "t" * 300,
    "description": "d" * 2000,
    "references": ["https://example.invalid/a", "https://example.invalid/b"],
    "cvss": {"score": 7.5},
}


@pytest.mark.parametrize("param", [*VULN_FILTERS, "start", "limit"])
def test_every_list_image_vulnerabilities_filter_exists_in_the_v311_spec(param: str) -> None:
    assert load_spec().accepts_query_param("GET", VULN_LIST, param)


def test_list_image_vulnerabilities_exposes_every_filter_the_spec_has() -> None:
    assert set(load_spec().query_params("GET", VULN_LIST)) == {*VULN_FILTERS, "start", "limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("argument", "value"), list(VULN_FILTERS.items()))
async def test_each_list_image_vulnerabilities_filter_reaches_the_query_string(
    mcp: Any, httpx_mock: Any, argument: str, value: str
) -> None:
    httpx_mock.add_response(json=page([]))
    await call_tool(mcp, "list_image_vulnerabilities", image_id=FULL_ID, **{argument: value})
    requests = httpx_mock.get_requests()
    assert len(requests) == 1  # a full ID needs no lookup
    assert requests[0].url.raw_path.split(b"?")[0] == f"/api/agents/0/images/sha256%3A{FULL_ID[7:]}/vulnerabilities/list".encode()
    assert dict(requests[0].url.params) == {argument: value, "start": "0", "limit": "50"}


@pytest.mark.asyncio
async def test_list_image_vulnerabilities_compact_and_detail(mcp: Any, httpx_mock: Any) -> None:
    httpx_mock.add_response(json=page([FINDING, {}], total=37, has_next=True), is_reusable=True)
    compact = await call_tool(mcp, "list_image_vulnerabilities", image_id=FULL_ID, limit=2)
    assert compact["items"] == [
        {
            "vulnerabilityId": "CVE-2024-0001",
            "severity": "HIGH",
            "pkgName": "openssl",
            "installedVersion": "3.0.1",
            "fixedVersion": "3.0.2",
            "title": ("openssl: " + "t" * 300)[:100] + "...",
        },
        {},
    ]
    assert (compact["total"], compact["has_more"], compact["next_start"]) == (37, True, 2)
    detail = await call_tool(mcp, "list_image_vulnerabilities", image_id=FULL_ID, limit=2, detail=True)
    assert detail["items"] == [FINDING, {}]


@pytest.mark.asyncio
async def test_list_image_vulnerabilities_truncation_names_the_filters(mcp: Any, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCANE_MCP_MAX_RESPONSE_CHARS", "6000")
    httpx_mock.add_response(json=page([FINDING] * 50))
    result = await call_tool(mcp, "list_image_vulnerabilities", image_id=FULL_ID, detail=True)
    assert result["truncated"] is True
    assert "Filters: search, severity." in result["hint"]


# ── short image IDs on the scan-report tools ──────────────────────────

REPORT_TOOLS = [
    ("get_image_vulnerabilities", "/vulnerabilities"),
    ("get_vulnerability_summary", "/vulnerabilities/summary"),
    ("list_image_vulnerabilities", "/vulnerabilities/list"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "suffix"), REPORT_TOOLS)
async def test_short_image_id_is_resolved_to_the_full_id_first(mcp: Any, httpx_mock: Any, tool_name: str, suffix: str) -> None:
    """Scans are stored under the complete ID: the short one from list_images costs one inspect."""
    httpx_mock.add_response(url=f"{BASE}/images/{SHORT_ID}", method="GET", json={"success": True, "data": {"id": FULL_ID}})
    httpx_mock.add_response(method="GET", json=page([]))
    await call_tool(mcp, tool_name, image_id=SHORT_ID)
    requests = httpx_mock.get_requests()
    assert [request.method for request in requests] == ["GET", "GET"]
    assert requests[0].url.path == f"/api/agents/0/images/{SHORT_ID}"
    assert requests[1].url.path == f"/api/agents/0/images/{FULL_ID}{suffix}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "suffix"), REPORT_TOOLS)
async def test_full_image_id_needs_no_lookup(mcp: Any, httpx_mock: Any, tool_name: str, suffix: str) -> None:
    httpx_mock.add_response(method="GET", json=page([]))
    await call_tool(mcp, tool_name, image_id=FULL_ID)
    requests = httpx_mock.get_requests()
    assert len(requests) == 1
    assert requests[0].url.path == f"/api/agents/0/images/{FULL_ID}{suffix}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "suffix"), REPORT_TOOLS)
async def test_unknown_image_stops_at_the_lookup(mcp: Any, httpx_mock: Any, tool_name: str, suffix: str) -> None:
    httpx_mock.add_response(status_code=404, json={"detail": "image not found"})
    result = await call_tool(mcp, tool_name, image_id="nope")
    assert result["status_code"] == 404
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_lookup_without_an_id_falls_back_to_the_given_reference(mcp: Any, httpx_mock: Any) -> None:
    """An inspect answer without ``data.id`` (another Arcane version) must not break the call."""

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": {}})

    httpx_mock.add_callback(answer, is_reusable=True)
    await call_tool(mcp, "get_vulnerability_summary", image_id="nginx:latest")
    paths = [request.url.raw_path for request in httpx_mock.get_requests()]
    assert paths == [b"/api/agents/0/images/nginx%3Alatest", b"/api/agents/0/images/nginx%3Alatest/vulnerabilities/summary"]
