"""Response size budget (``ARCANE_MCP_MAX_RESPONSE_CHARS``): every result fits, and says what was cut."""

from __future__ import annotations

import json
import random
from typing import Any

import pytest
from fastmcp import FastMCP

from arcane_mcp import budget
from arcane_mcp.budget import MIN_BUDGET, fit_to_budget, install_response_budget, max_response_chars, serialized_size
from arcane_mcp.client import handle_api_errors
from tests.conftest import call_tool


def _project(i: int) -> dict[str, Any]:
    return {"id": f"0000-{i}", "name": f"project-{i}", "composeContent": "services:\n" + "  x: {}\n" * 40, "status": "running"}


# ── configuration ─────────────────────────────────────────────────────


def test_default_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(budget.ENV_VAR, raising=False)
    assert max_response_chars() == 20000


@pytest.mark.parametrize(("raw", "expected"), [("5000", 5000), ("0", 0), ("-1", 0), ("10", MIN_BUDGET), ("abc", 20000), ("", 20000)])
def test_budget_env(monkeypatch: pytest.MonkeyPatch, raw: str, expected: int) -> None:
    """0 disables; tiny values are raised to MIN_BUDGET; garbage falls back to the default."""
    monkeypatch.setenv(budget.ENV_VAR, raw)
    assert max_response_chars() == expected


def test_result_within_budget_is_returned_unchanged() -> None:
    result = {"items": [1, 2, 3], "total": 3}
    assert fit_to_budget(result, max_chars=1000) is result


def test_budget_zero_disables() -> None:
    result = {"items": ["x" * 1000] * 100}
    assert fit_to_budget(result, max_chars=0) is result


def test_input_is_not_modified() -> None:
    result = {"items": [_project(i) for i in range(50)], "start": 0}
    before = json.dumps(result)
    fit_to_budget(result, max_chars=2000)
    assert json.dumps(result) == before


# ── list results ──────────────────────────────────────────────────────


def test_list_result_drops_items_from_the_end() -> None:
    result = {"total": 50, "returned": 50, "start": 10, "limit": 50, "has_more": False, "items": [_project(i) for i in range(50)]}
    out = fit_to_budget(result, max_chars=3000, hint="Filters: search, status.")
    assert serialized_size(out) <= 3000
    assert out["truncated"] is True
    kept = out["returned"]
    assert 0 < kept < 50
    assert out["items"] == result["items"][:kept]
    assert out["has_more"] is True
    assert out["next_start"] == 10 + kept
    assert out["total"] == 50
    assert f"start={10 + kept}" in out["hint"]
    # The note says how many items are missing, not just that some are.
    assert f"{kept} of 50 items shown, {50 - kept} omitted" in out["hint"]
    assert "Filters: search, status." in out["hint"]
    assert budget.ENV_VAR in out["hint"]


def test_legacy_data_envelope_is_trimmed_too() -> None:
    """Tools that still return Arcane's ``{"data": [...], "pagination": ...}`` are covered."""
    result = {"success": True, "data": [_project(i) for i in range(50)], "pagination": {"totalItems": 50}}
    out = fit_to_budget(result, max_chars=3000)
    assert serialized_size(out) <= 3000
    assert out["truncated"] is True
    assert out["returned"] == len(out["data"]) < 50
    assert out["pagination"] == {"totalItems": 50}
    assert "filters" in out["hint"]


def test_top_level_list_becomes_items() -> None:
    out = fit_to_budget([{"n": i, "pad": "x" * 50} for i in range(200)], max_chars=1000)
    assert serialized_size(out) <= 1000
    assert out["truncated"] is True
    assert out["items"][0] == {"n": 0, "pad": "x" * 50}
    assert out["returned"] == len(out["items"])


def test_single_oversized_item_is_kept_and_shortened() -> None:
    """detail=True on one huge record: the item survives, its big field is cut."""
    item = {"id": "p1", "name": "radarr", "composeContent": "x" * 50000}
    out = fit_to_budget({"total": 1, "returned": 1, "start": 0, "limit": 50, "has_more": False, "items": [item]}, max_chars=2000)
    assert serialized_size(out) <= 2000
    assert out["returned"] == 1
    assert out["items"][0]["id"] == "p1"
    assert out["items"][0]["name"] == "radarr"
    assert "chars truncated" in out["items"][0]["composeContent"]
    assert out["truncated_fields"] == ["items[0].composeContent"]
    assert "detail=False" in out["hint"]


# ── stream results ────────────────────────────────────────────────────


def test_logs_keep_head_and_tail() -> None:
    logs = [f"line {i:05d} " + "x" * 40 for i in range(2000)]
    result = {"success": True, "done": True, "activityId": "a1", "logs": logs}
    out = fit_to_budget(result, max_chars=4000)
    assert serialized_size(out) <= 4000
    assert out["truncated"] is True
    assert out["success"] is True and out["done"] is True and out["activityId"] == "a1"
    dropped = out["logs_dropped"]
    kept = [line for line in out["logs"] if "log lines dropped" not in line]
    assert dropped + len(kept) == 2000
    assert out["logs"][0] == logs[0]
    assert out["logs"][-1] == logs[-1]
    marker = out["logs"].index(f"... [{dropped} log lines dropped] ...")
    assert 0 < marker < len(out["logs"]) - 1
    assert str(dropped) in out["hint"] or "log lines" in out["hint"]


def test_failed_stream_keeps_error_and_log_tail() -> None:
    logs = [f"step {i}" + "y" * 60 for i in range(1000)]
    out = fit_to_budget({"success": False, "error": "pull access denied", "logs": logs}, max_chars=2000)
    assert serialized_size(out) <= 2000
    assert out["error"] == "pull access denied"
    assert out["success"] is False
    assert out["logs"][-1] == logs[-1]
    assert out["logs_dropped"] > 0


def test_one_giant_log_line_is_shortened_not_lost() -> None:
    out = fit_to_budget({"success": True, "logs": ["a" * 30000, "done"]}, max_chars=2000)
    assert serialized_size(out) <= 2000
    assert "chars truncated" in out["logs"][0]
    assert out["logs"][-1] == "done"


# ── errors ────────────────────────────────────────────────────────────


def test_error_result_keeps_error_and_status_and_trims_detail() -> None:
    result = {
        "error": "Server error '500 Internal Server Error' for url 'http://x/api'",
        "status_code": 500,
        "detail": "<html>" + "z" * 90000,
    }
    out = fit_to_budget(result, max_chars=1500)
    assert serialized_size(out) <= 1500
    assert out["error"] == result["error"]
    assert out["status_code"] == 500
    assert out["detail"].startswith("<html>zzz")
    assert "chars truncated" in out["detail"]
    assert out["truncated"] is True
    assert "hint" in out


def test_error_with_candidates_fits() -> None:
    result = {"error": "ambiguous", "candidates": [{"id": f"id-{i}", "name": "n" * 200} for i in range(300)]}
    out = fit_to_budget(result, max_chars=2000)
    assert serialized_size(out) <= 2000
    assert out["error"] == "ambiguous"
    assert out["candidates"][0]["id"] == "id-0"


# ── other oversized results ───────────────────────────────────────────


def test_inspect_like_result_truncates_largest_fields_first() -> None:
    result = {
        "classification": "credential_sensitive",
        "warning": "handle with care",
        "data": {
            "composeContent": "c" * 30000,
            "envContent": "e" * 500,
            "name": "radarr",
            "services": [{"name": f"s{i}"} for i in range(5)],
        },
    }
    out = fit_to_budget(result, max_chars=5000)
    assert serialized_size(out) <= 5000
    assert out["truncated"] is True
    assert out["truncated_fields"] == ["data.composeContent"]
    assert out["data"]["envContent"] == "e" * 500  # smaller fields are untouched
    assert out["data"]["name"] == "radarr"
    assert out["data"]["composeContent"].startswith("ccc")
    assert out["data"]["composeContent"].endswith("ccc")
    assert "truncated_fields" in out["hint"]


def test_truncation_is_deterministic() -> None:
    result = {"a": "x" * 9000, "b": "y" * 9000, "c": [{"k": "v" * 100} for _ in range(100)]}
    assert fit_to_budget(result, max_chars=3000) == fit_to_budget(result, max_chars=3000)


def test_plain_string_result() -> None:
    out = fit_to_budget("q" * 50000, max_chars=1000)
    assert serialized_size(out) <= 1000
    assert out["truncated"] is True
    assert out["result"].startswith("qqq")


def test_many_small_fields_fall_back_to_a_preview() -> None:
    """Nothing is individually large: the last resort still fits and still says so."""
    out = fit_to_budget({f"k{i}": i for i in range(5000)}, max_chars=1000)
    assert serialized_size(out) <= 1000
    assert out["truncated"] is True
    assert out["preview"].startswith('{"k0":0')


def _random_value(rng: random.Random, depth: int) -> Any:
    kind = rng.choice(["str", "str", "int", "list", "dict", "none", "bool"] if depth < 4 else ["str", "int"])
    if kind == "str":
        alphabet = rng.choice(["abc", 'a"\\\n', "äö€😀", " \t"])
        return "".join(rng.choice(alphabet) for _ in range(rng.choice([0, 3, 40, 300, 5000])))
    if kind == "int":
        return rng.randint(-10, 10**9)
    if kind == "none":
        return None
    if kind == "bool":
        return rng.random() < 0.5
    if kind == "list":
        return [_random_value(rng, depth + 1) for _ in range(rng.choice([0, 1, 5, 60]))]
    return {f"key{i}": _random_value(rng, depth + 1) for i in range(rng.choice([0, 1, 4, 12]))}


def _random_result(rng: random.Random) -> Any:
    shape = rng.choice(["list", "data", "logs", "error", "any", "toplist", "errlogs"])
    if shape == "list":
        return {
            "total": 9,
            "start": rng.randint(0, 9),
            "has_more": False,
            "items": [_random_value(rng, 1) for _ in range(rng.randint(0, 80))],
        }
    if shape == "data":
        return {"success": True, "data": [_random_value(rng, 1) for _ in range(rng.randint(0, 80))], "pagination": {"totalItems": 3}}
    if shape == "logs":
        return {"success": True, "logs": [_random_value(rng, 3) for _ in range(rng.randint(0, 400))]}
    if shape == "errlogs":
        return {"success": False, "error": _random_value(rng, 4), "logs": [_random_value(rng, 3) for _ in range(rng.randint(0, 400))]}
    if shape == "error":
        return {"error": "boom " * rng.choice([1, 400]), "status_code": 502, "detail": _random_value(rng, rng.choice([1, 4]))}
    if shape == "toplist":
        return [_random_value(rng, 1) for _ in range(rng.randint(0, 80))]
    return _random_value(rng, 0)


@pytest.mark.parametrize("seed", range(60))
@pytest.mark.parametrize("max_chars", [1, MIN_BUDGET, 1000, 5000, 20000])
def test_any_result_fits_the_budget(seed: int, max_chars: int) -> None:
    """Property: whatever the shape, the serialised result is valid JSON no longer than the budget."""
    rng = random.Random(seed * 7919 + max_chars)
    result = _random_result(rng)
    limit = max(max_chars, MIN_BUDGET)
    out = fit_to_budget(result, max_chars=max_chars)
    text = budget.serialize(out)
    assert len(text) <= limit
    assert json.loads(text) == json.loads(json.dumps(out))
    if serialized_size(result) <= limit:
        assert out is result
    else:
        assert isinstance(out, dict) and out["truncated"] is True and out["hint"]
        if isinstance(result, dict) and "error" in result:
            assert "error" in out
        if isinstance(result, dict) and "status_code" in result:
            assert out["status_code"] == result["status_code"]


# ── where it is applied ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_handle_api_errors_applies_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(budget.ENV_VAR, "1000")

    @handle_api_errors
    async def tool() -> Any:
        return {"data": {"composeContent": "c" * 5000}}

    out = await tool()
    assert serialized_size(out) <= 1000
    assert out["truncated"] is True


@pytest.mark.asyncio
async def test_handle_api_errors_budget_covers_http_errors(mcp: FastMCP, httpx_mock: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 500 with a huge HTML body comes back as a small error result."""
    monkeypatch.setenv(budget.ENV_VAR, "1000")
    httpx_mock.add_response(status_code=500, text="<html>" + "x" * 100000)
    out = await call_tool(mcp, "get_project_counts")
    assert out["status_code"] == 500
    assert "error" in out and out["truncated"] is True
    assert serialized_size(out) <= 1000


@pytest.mark.asyncio
async def test_middleware_covers_tools_without_the_decorator(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tool that does not use @handle_api_errors is still limited by the server middleware."""
    monkeypatch.setenv(budget.ENV_VAR, "1000")
    server = FastMCP("budget-test")

    @server.tool()
    async def big_list() -> Any:
        return [{"event": "operation_result", "n": i, "pad": "p" * 80} for i in range(500)]

    @server.tool()
    async def big_dict() -> Any:
        return {"logs": [f"line {i}" for i in range(5000)], "success": True}

    @server.tool()
    async def small() -> Any:
        return {"ok": True}

    raw = await server.call_tool("big_list", {})
    assert len(raw.content[0].text) > 1000  # without the middleware nothing limits it

    install_response_budget(server)
    install_response_budget(server)  # idempotent
    assert sum(isinstance(m, budget.ResponseBudgetMiddleware) for m in server.middleware) == 1

    limited = await server.call_tool("big_list", {})
    text = limited.content[0].text
    assert len(text) <= 1000
    parsed = json.loads(text)
    assert parsed["truncated"] is True and parsed["items"][0]["n"] == 0

    limited = await server.call_tool("big_dict", {})
    assert len(limited.content[0].text) <= 1000
    assert limited.structured_content == json.loads(limited.content[0].text)
    assert limited.structured_content["logs_dropped"] > 0

    assert (await call_tool(server, "small")) == {"ok": True}


@pytest.mark.asyncio
async def test_real_server_limits_undecorated_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """read_audit_log has no @handle_api_errors; the real server still keeps it within budget."""
    import importlib

    import arcane_mcp.server as server_module
    from arcane_mcp import safety

    log = tmp_path / "audit.log"
    log.write_text("".join(json.dumps({"event": "operation_result", "token": f"t{i}", "result": "r" * 300}) + "\n" for i in range(200)))
    monkeypatch.setenv("ARCANE_MCP_AUDIT_LOG", str(log))
    monkeypatch.setattr(safety, "_audit_log", None)
    real_server = importlib.reload(server_module).mcp  # binds the audit log configured above

    assert any(isinstance(m, budget.ResponseBudgetMiddleware) for m in real_server.middleware)
    monkeypatch.setenv(budget.ENV_VAR, "2000")
    result = await real_server.call_tool("read_audit_log", {"lines": 200})
    text = result.content[0].text
    assert len(text) <= 2000
    parsed = json.loads(text)
    assert parsed["truncated"] is True
    assert parsed["items"][0]["token"] == "t0"
