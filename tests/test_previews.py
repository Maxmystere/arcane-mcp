"""``arcane_mcp.previews``: the one vocabulary of every prune / remove preview."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from arcane_mcp import previews, safety
from arcane_mcp.previews import PREVIEW_ITEMS, category, counted, human_size, one_line
from tests.conftest import build_full_server, call_tool
from tests.test_spec_routes import _catch_all


@pytest.mark.parametrize(
    ("size", "text"),
    [(0, "0 B"), (1023, "1023 B"), (1024, "1.0 KB"), (1536, "1.5 KB"), (5 * 1024**3, "5.0 GB"), (3 * 1024**4, "3.0 TB")],
)
def test_human_size(size: int, text: str) -> None:
    assert human_size(size) == text


@pytest.mark.parametrize(("value", "expected"), [(0, 0), (17, 17), (-1, None), (True, None), ("17", None), (None, None), (1.5, None)])
def test_byte_count_accepts_only_non_negative_integers(value: Any, expected: int | None) -> None:
    assert previews.byte_count(value) == expected


def test_docker_rules_live_in_one_place() -> None:
    assert previews.is_dangling_image({"repoTags": []}) and previews.is_dangling_image({"repoTags": ["<none>:<none>"]})
    assert previews.is_dangling_image({}) and not previews.is_dangling_image({"repoTags": ["nginx:1.27"]})
    assert previews.is_anonymous_volume({"labels": {previews.ANONYMOUS_VOLUME_LABEL: ""}})
    assert not previews.is_anonymous_volume({"labels": {"com.docker.compose.volume": "data"}}) and not previews.is_anonymous_volume({})
    assert all(previews.is_predefined_network({"name": name}) for name in ("bridge", "host", "none", "ingress"))
    assert previews.is_predefined_network({"name": "custom", "isDefault": True})
    assert not previews.is_predefined_network({"name": "media_default", "isDefault": False})
    assert previews.container_name({"names": ["/web"]}) == "web" and previews.container_name({"names": []}) is None


def test_category_has_one_shape() -> None:
    rows = [{"name": f"item-{index}"} for index in range(13)]
    assert category([]) == {"count": 0, "items": []}
    assert category(rows[:2], size=2048, mode="all") == {
        "mode": "all",
        "count": 2,
        "reclaimable_bytes": 2048,
        "reclaimable": "2.0 KB",
        "items": rows[:2],
    }
    big = category(rows, incomplete=True)
    assert big["count"] == 13 and big["count_is_minimum"] is True
    assert big["items"] == rows[:PREVIEW_ITEMS] and big["items_omitted"] == 13 - PREVIEW_ITEMS


def test_one_line_for_a_confirmation() -> None:
    assert counted(12, False) == "12" and counted(500, True) == "500+"
    assert one_line(category([])) == "0"
    assert one_line(category([{"name": "a"}, {"id": "0123456789ab"}], size=4096)) == "2 (a, 0123456789ab), about 4.0 KB"
    images = [{"id": "111111111111", "tags": ["nginx:1.25", "nginx:latest"]}, {"id": "222222222222"}]
    assert one_line(category(images), label="tags") == "2 (nginx:1.25, 222222222222)"
    many = category([{"name": f"n{index}"} for index in range(600)], incomplete=True)
    assert one_line(many) == "600+ (n0, n1, n2, ...)"


@pytest.mark.parametrize(("mode", "wanted"), [("elicit", True), ("token", True), ("none", False), ("", True)])
def test_a_preview_is_fetched_only_when_somebody_reads_it(monkeypatch: pytest.MonkeyPatch, mode: str, wanted: bool) -> None:
    monkeypatch.setenv(safety.CONFIRM_ENV_VAR, mode)
    assert safety.preview_wanted() is wanted


#: The single-kind prunes and the per-kind categories of prune_system: same keys, so a model reads them the same way.
CATEGORY_KEYS = {"mode", "count", "count_is_minimum", "reclaimable_bytes", "reclaimable", "items", "items_omitted"}
OWN_KEYS = {"dry_run", "action", "target", "notes", "next_step", "summary", "size_unknown", "unused_named_volumes_kept"}
OWN_KEYS |= {"unused_tagged_images_kept"}


@pytest.mark.httpx_mock(assert_all_responses_were_requested=False, can_send_already_matched_responses=True)
def test_every_prune_dry_run_speaks_the_same_language(httpx_mock: Any) -> None:
    httpx_mock.add_callback(_catch_all, is_reusable=True)
    server = build_full_server()

    async def previews_of() -> dict[str, Any]:
        return {name: await call_tool(server, name) for name in ("prune_images", "prune_volumes", "prune_networks", "prune_system")}

    results = asyncio.run(previews_of())
    for name in ("prune_images", "prune_volumes", "prune_networks"):
        result = results[name]
        assert result["dry_run"] is True and result["action"] == name and result["count"] == 0 and result["items"] == []
        assert set(result) <= CATEGORY_KEYS | OWN_KEYS, name
        assert result["notes"][0] == previews.ESTIMATE_NOTE and "dry_run=false" in result["next_step"]
    system = results["prune_system"]
    assert system["dry_run"] is True and system["notes"][0] == previews.ESTIMATE_NOTE
    for kind, entry in system["would_remove"].items():
        assert set(entry) <= CATEGORY_KEYS | OWN_KEYS, kind
        assert entry["count"] == 0 and entry["items"] == []
