"""What a destructive tool shows before it acts: one vocabulary for every preview.

Arcane has no dry-run on any prune or remove route, so previews are built from
GET requests and are estimates.  Every tool module builds its own (it knows its
resource), but they all speak the same language, defined here once:

* a **category** (:func:`category`) is ``{"count", ["count_is_minimum"],
  ["reclaimable_bytes", "reclaimable"], "items", ["items_omitted"]}`` — how
  many things would go, the first few of them, and the space they hold when it
  is known.  ``prune_images`` / ``prune_volumes`` / ``prune_networks`` return
  one category; ``prune_system`` returns one per selected kind under
  ``would_remove``;
* at most :data:`PREVIEW_SCAN` records are read per category (beyond that the
  count is a minimum) and at most :data:`PREVIEW_ITEMS` are listed;
* the rules Docker applies — which image is dangling, which volume is
  anonymous, which networks are built in — are written down here and nowhere
  else.

A preview is for whoever approves.  In ``ARCANE_MCP_CONFIRM=none`` nobody does
inside this server, so gated tools skip it there
(:func:`arcane_mcp.safety.preview_wanted`); a ``dry_run`` always previews.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from pydantic import Field

from .listing import clip, data_record, fetch_list, pick, pick_docker

#: Most records one preview category reads (5 pages); beyond that the count is a minimum.
PREVIEW_SCAN = 500
#: Most items one preview category lists; the count still covers everything scanned.
PREVIEW_ITEMS = 10
#: Most names an executed prune reports back.
REPORT_ITEMS = 10

ESTIMATE_NOTE = "Estimate from the current state; nothing locks it until the prune runs."

#: The label Docker 23+ puts on a volume it created without a name; ``VolumePrune`` without ``all`` selects by it.
ANONYMOUS_VOLUME_LABEL = "com.docker.volume.anonymous"
#: Docker's built-in networks: never pruned, cannot be removed.
PREDEFINED_NETWORKS = frozenset({"bridge", "host", "none", "ingress"})


#: The ``dry_run`` argument of the prune tools.
DryRun = Annotated[bool, Field(description="true: only report what would be removed. false: prune (asks for confirmation).")]


def human_size(size: int) -> str:
    """``1536`` -> ``"1.5 KB"`` (binary units, one decimal)."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def byte_count(value: Any) -> int | None:
    """``value`` if it is a size in bytes (a non-negative integer), else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def image_tags(item: dict[str, Any]) -> list[str]:
    """An image's real tags; Docker's ``<none>:<none>`` placeholder is not one."""
    return [tag for tag in item.get("repoTags") or [] if isinstance(tag, str) and "<none>" not in tag]


def image_row(item: dict[str, Any]) -> dict[str, Any]:
    """One image of a preview: short id, up to three tags, size in bytes."""
    out = pick_docker(item)
    tags = image_tags(item)
    if tags:
        out["tags"] = tags[:3]
    out.update(pick(item, "size"))
    return out


def is_dangling_image(item: dict[str, Any]) -> bool:
    """No tag at all — what Docker's ``dangling=true`` filter and Arcane's ``dangling`` prune mode select."""
    return not image_tags(item)


def is_anonymous_volume(item: dict[str, Any]) -> bool:
    labels = item.get("labels")
    return isinstance(labels, dict) and ANONYMOUS_VOLUME_LABEL in labels


def is_predefined_network(item: dict[str, Any]) -> bool:
    return item.get("isDefault") is True or item.get("name") in PREDEFINED_NETWORKS


def container_name(item: dict[str, Any]) -> str | None:
    """The first name of a listed container without Docker's leading slash (``/web`` -> ``web``)."""
    names = item.get("names")
    if isinstance(names, list) and names and isinstance(names[0], str):
        return names[0].removeprefix("/")
    return None


def counted(count: int, incomplete: bool) -> str:
    """``"12"``, or ``"500+"`` when more records exist than were scanned."""
    return f"{count}{'+' if incomplete else ''}"


async def scan(path: str, params: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """The full records of one preview category: ``(up to PREVIEW_SCAN records, more exist)``.  GET requests only."""
    found = await fetch_list(path, params=params, limit=PREVIEW_SCAN, detail=True, apply_budget=False)
    return [item for item in found["items"] if isinstance(item, dict)], bool(found["has_more"])


def category(rows: list[dict[str, Any]], *, incomplete: bool = False, size: int | None = None, mode: str | None = None) -> dict[str, Any]:
    """One preview category from the compact ``rows`` of everything that would be removed.

    ``size`` is the reclaimable space in bytes when it is known; ``mode`` the
    prune mode the category was computed for (``prune_system`` has one per
    kind).
    """
    out: dict[str, Any] = {}
    if mode is not None:
        out["mode"] = mode
    out["count"] = len(rows)
    if incomplete:
        out["count_is_minimum"] = True
    if size is not None:
        out["reclaimable_bytes"] = size
        out["reclaimable"] = human_size(size)
    out["items"] = rows[:PREVIEW_ITEMS]
    if len(rows) > PREVIEW_ITEMS:
        out["items_omitted"] = len(rows) - PREVIEW_ITEMS
    return out


def prune_report(
    body: Any,
    key: str,
    check: str,
    *,
    show: Callable[[str], Any] = lambda name: clip(name, 80),
    sized: bool = True,
    **subject: Any,
) -> dict[str, Any]:
    """The short result of an executed prune, from Arcane's answer whose ``key`` lists what was deleted.

    ``check`` is the call that shows the outcome when the answer carried no
    report; ``subject`` goes in front of the counts (``mode="dangling"``).
    """
    report = data_record(body)
    deleted = [name for name in report.get(key) or [] if isinstance(name, str)]
    result: dict[str, Any] = {"success": True, **subject, "deleted_count": len(deleted)}
    reclaimed = byte_count(report.get("spaceReclaimed")) if sized else None
    if reclaimed is not None:
        result["space_reclaimed_bytes"] = reclaimed
        result["space_reclaimed"] = human_size(reclaimed)
    result["deleted"] = [show(name) for name in deleted[:REPORT_ITEMS]]
    if len(deleted) > REPORT_ITEMS:
        result["deleted_omitted"] = len(deleted) - REPORT_ITEMS
    if report.get("activityId"):
        result["activity_id"] = report["activityId"]
    if key not in report:
        result["note"] = f"Arcane's answer carried no prune report; check {check}."
    return result


def _shown(value: Any) -> str:
    """A row's label as text; of a list (an image's tags) the first entry."""
    if isinstance(value, list):
        value = value[0] if value else None
    return str(value) if value else ""


def one_line(entry: dict[str, Any], label: str = "name") -> str:
    """A category as one line for a confirmation text: ``"2 (old-job, never-started), about 4.0 KB"``."""
    rows = entry.get("items") or []
    text = counted(int(entry.get("count") or 0), bool(entry.get("count_is_minimum")))
    names = [_shown(row.get(label)) or str(row.get("id") or "?") for row in rows[:3]]
    if names:
        text += f" ({', '.join(names)}{', ...' if int(entry.get('count') or 0) > 3 else ''})"
    if "reclaimable" in entry:
        text += f", about {entry['reclaimable']}"
    return text
