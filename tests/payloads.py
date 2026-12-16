"""Example API responses generated from the saved Arcane v3.1.1 spec.

No live Arcane is available to the test suite, so "realistic" payloads cannot
be recorded.  Instead they are built from the response schema of the operation
a request hits: every property of the schema is filled in (labels, mounts,
network settings, update info, descriptions, references, ...), which gives
records with the same fields — and roughly the same weight — as the real ones
(a generated ``ContainerSummary`` is about 3 KB; the 138 KB the brief measured
for ``list_containers`` came from about 50 containers).

Two users:

* ``tests/test_hermes_tools.py`` — realistic sizes (:data:`REALISTIC`);
* ``tests/test_budget_all_tools.py`` — deliberately oversized answers
  (:data:`HUGE`) for every tool.

The generator is deterministic: the same schema, index and scale always give
the same value.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

import httpx

from tests.spec_utils import ArcaneSpec

#: Property names that carry free text (their length is ``Scale.text``).
TEXT_FIELDS = frozenset(
    {"description", "message", "error", "latestMessage", "title", "detail", "reason", "composeContent", "envContent", "log", "command"}
)
LABEL_KEYS = (
    "com.docker.compose.project",
    "com.docker.compose.service",
    "com.docker.compose.project.working_dir",
    "com.docker.compose.project.config_files",
    "com.docker.compose.config-hash",
    "com.docker.compose.container-number",
    "com.docker.compose.oneoff",
    "com.docker.compose.version",
    "org.opencontainers.image.source",
    "org.opencontainers.image.revision",
    "org.opencontainers.image.created",
    "org.opencontainers.image.description",
    "org.opencontainers.image.licenses",
    "org.opencontainers.image.title",
    "org.opencontainers.image.url",
    "org.opencontainers.image.version",
    "traefik.enable",
    "traefik.http.routers.app.rule",
    "traefik.http.routers.app.entrypoints",
    "traefik.http.services.app.loadbalancer.server.port",
)
WORDS = "pulling layer digest verifying checksum extracting manifest for registry image container network volume status complete".split()
MAX_DEPTH = 6
#: Below this nesting level values stay small (2 items, short texts): the weight
#: of a real record is in its own fields and first-level blobs (labels, mounts,
#: services), not in ever deeper copies of them.
DEEP = 2
DEEP_ITEMS = 2
DEEP_TEXT = 80


@dataclass(frozen=True)
class Scale:
    """How heavy the generated values are."""

    #: Characters in a free-text field (:data:`TEXT_FIELDS`).
    text: int = 400
    #: Items in an array nested inside a record.
    arrays: int = 3
    #: Entries in a map (``additionalProperties``), e.g. container labels.
    maps: int = 12
    #: Items in an array that sits directly in the ``data`` object of a
    #: non-list answer (an activity's ``messages``, a scan's ``vulnerabilities``).
    top_arrays: int = 3
    #: Scalar values per generated record / answer.  Some schemas (a project's
    #: compose services) have hundreds of optional properties that no real
    #: record fills in; once the allowance is used up, nested objects and
    #: arrays stay empty.  Scalars of a level are generated before its nested
    #: values, so a record never loses its own fields to a nested blob.
    leaves: int = 250


REALISTIC = Scale()
HUGE = Scale(text=6000, arrays=4, maps=20, top_arrays=500, leaves=20000)


def text(length: int, index: int = 0) -> str:
    """Readable filler of exactly ``length`` characters (words, not one long token)."""
    out: list[str] = []
    size = 0
    position = index
    while size < length:
        word = WORDS[position % len(WORDS)]
        out.append(word)
        size += len(word) + 1
        position += 1
    return " ".join(out)[:length]


def _hex(index: int, salt: str, length: int = 64) -> str:
    seed = f"{abs(hash_code(salt)) + index:016x}"
    return (seed * (length // len(seed) + 1))[:length]


def hash_code(value: str) -> int:
    """A stable (not per-process) string hash."""
    code = 0
    for char in value:
        code = (code * 31 + ord(char)) % 0xFFFFFFFF
    return code


def _string(name: str, index: int, scale: Scale, schema: dict[str, Any], depth: int = 0) -> str:
    lower = name.lower()
    if schema.get("enum"):
        return str(schema["enum"][index % len(schema["enum"])])
    if schema.get("format") == "date-time" or lower.endswith(("at", "time", "date", "seen", "created")):
        return f"2026-12-{index % 28 + 1:02d}T{index % 24:02d}:{index % 60:02d}:07.123456789Z"
    if name in TEXT_FIELDS:
        return text(scale.text if depth <= DEEP + 1 else min(scale.text, DEEP_TEXT), index)
    if lower == "severity":
        return ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")[index % 5]
    if lower in ("status", "state"):
        return ("running", "exited", "failed", "success")[index % 4]
    if lower == "vulnerabilityid":
        return f"CVE-2026-{10000 + index}"
    if lower in ("imageid", "digest", "currentdigest", "latestdigest"):
        return "sha256:" + _hex(index, name)
    if lower in ("containerid",):
        return _hex(index, name)
    if lower == "id" or lower.endswith("id"):
        return f"{index:08x}-7a3d-4c55-9e0f-{_hex(index, name, 12)}"
    if "url" in lower or lower in ("references", "source"):
        return f"https://registry.example.com/library/{name.lower()}/advisories/GHSA-{_hex(index, name, 12)}"
    if lower in ("image", "imagename", "imageref", "repotags", "repodigests", "repo"):
        return f"ghcr.io/example-org/media-stack/{name.lower()}-service-{index:03d}:2026.12.{index % 30}"
    if "path" in lower or lower in ("mountpoint", "source", "destination", "dirname"):
        return f"/var/lib/docker/volumes/media-stack_{name.lower()}_{index:03d}/_data"
    if "name" in lower:
        return f"media-stack-{name.lower()}-{index:03d}"
    return f"{name}-value-{index:03d}"


def example(
    spec: ArcaneSpec,
    schema: Any,
    name: str = "value",
    index: int = 0,
    scale: Scale = REALISTIC,
    depth: int = 0,
    seen: tuple[str, ...] = (),
    allowance: list[int] | None = None,
) -> Any:
    """A value that fits ``schema`` with every property filled in (up to ``scale.leaves`` scalars)."""
    if not isinstance(schema, dict):
        return None
    if allowance is None:
        allowance = [scale.leaves]
    ref = schema.get("$ref")
    if isinstance(ref, str):
        ref_name = ref.rsplit("/", 1)[-1]
        if ref_name in seen or depth > MAX_DEPTH:
            return None  # a self-referencing schema (ImageUpdateResponse.imageUpdate) ends here
        return example(spec, spec.resolve_ref(schema), name, index, scale, depth, (*seen, ref_name), allowance)
    for key in ("anyOf", "oneOf", "allOf"):
        options = [option for option in schema.get(key, []) if option.get("type") != "null"]
        if options:
            return example(spec, options[0], name, index, scale, depth, seen, allowance)

    declared = schema.get("type")
    kinds = [kind for kind in (declared if isinstance(declared, list) else [declared]) if kind and kind != "null"]
    kind = kinds[0] if kinds else ("object" if "properties" in schema else None)

    if kind == "object":
        if "properties" in schema:
            out: dict[str, Any] = {}
            properties = {key: prop for key, prop in schema["properties"].items() if key != "$schema"}
            # Scalars first, then nested values: see Scale.leaves.
            ordered = sorted(properties, key=lambda key: _is_nested(spec, properties[key]))
            for prop_name in ordered:
                value = example(spec, properties[prop_name], prop_name, index, scale, depth + 1, seen, allowance)
                if value is not None:
                    out[prop_name] = value
            return {key: out[key] for key in properties if key in out}
        extra = schema.get("additionalProperties")
        entries = scale.maps if depth <= DEEP - 1 else DEEP_ITEMS
        if depth > MAX_DEPTH or allowance[0] <= 0:
            return {}
        if isinstance(extra, dict) and extra:
            return {
                LABEL_KEYS[i % len(LABEL_KEYS)] + ("" if i < len(LABEL_KEYS) else f".{i}"): example(
                    spec, extra, LABEL_KEYS[i % len(LABEL_KEYS)].rsplit(".", 1)[-1], index + i, scale, depth + 1, seen, allowance
                )
                for i in range(entries)
            }
        allowance[0] -= entries
        return {LABEL_KEYS[i % len(LABEL_KEYS)]: f"{name}-{index:03d}-{i}" for i in range(min(entries, len(LABEL_KEYS)))}
    if kind == "array":
        if depth > MAX_DEPTH or allowance[0] <= 0:
            return []
        count = scale.top_arrays if depth == 1 else (scale.arrays if depth <= DEEP else DEEP_ITEMS)
        items = schema.get("items") or {"type": "string"}
        made = [example(spec, items, name, index + i, scale, depth + 1, seen, allowance) for i in range(count)]
        return [value for value in made if value is not None and value != {}]
    if allowance[0] <= 0 and depth > 1:
        return None
    allowance[0] -= 1
    if kind == "boolean":
        return index % 2 == 0
    if kind == "integer":
        return 1_234_567_890 + index if "size" in name.lower() or "bytes" in name.lower() else 1000 + index
    if kind == "number":
        return 7.5 + index
    if kind == "string":
        return _string(name, index, scale, schema, depth)
    return None


def _is_nested(spec: ArcaneSpec, schema: Any) -> bool:
    resolved = spec.resolve_ref(schema) if isinstance(schema, dict) else {}
    kinds = resolved.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    return "object" in kinds or "array" in kinds or "properties" in resolved or "items" in resolved


def response_schema(spec: ArcaneSpec, method: str, path: str) -> dict[str, Any] | None:
    """The JSON schema of the 200 answer of the operation ``path`` hits, or ``None``."""
    match = spec.match(method, path)
    if match is None:
        return None
    content = match.operation.get("responses", {}).get("200", {}).get("content", {})
    media = content.get("application/json") or next(iter(content.values()), None)
    if not isinstance(media, dict):
        return None
    resolved: dict[str, Any] = spec.resolve_ref(media.get("schema") or {})
    return resolved


def list_item_schema(spec: ArcaneSpec, method: str, path: str) -> dict[str, Any] | None:
    """The item schema when the operation answers with a list (``data: [...]`` or a bare array)."""
    schema = response_schema(spec, method, path)
    if schema is None:
        return None
    if schema.get("type") == "array" or "items" in schema:
        return dict(schema.get("items") or {})
    data = spec.resolve_ref((schema.get("properties") or {}).get("data") or {})
    kinds = data.get("type")
    if "items" in data and (kinds == "array" or (isinstance(kinds, list) and "array" in kinds)):
        return dict(data["items"])
    return None


def is_list_endpoint(spec: ArcaneSpec, method: str, path: str) -> bool:
    return list_item_schema(spec, method, path) is not None


def records(spec: ArcaneSpec, method: str, path: str, count: int, scale: Scale = REALISTIC) -> list[Any]:
    """``count`` generated items of the list the operation returns."""
    item = list_item_schema(spec, method, path)
    assert item is not None, f"{method} {path} is not a list endpoint in the spec"
    # A list item's own arrays (mounts, ports, services) are ordinary nested arrays.
    record_scale = replace(scale, top_arrays=scale.arrays)
    return [example(spec, item, "item", index, record_scale) for index in range(count)]


def list_answer(rows: list[Any], request: httpx.Request, *, bare: bool = False) -> httpx.Response:
    """Serve ``rows`` like Arcane does: the ``start`` / ``limit`` window, ``totalItems`` and ``hasNextPage``.

    ``totalItems`` is ``-1`` on endpoints with ``includeTotal`` unless the
    request asks for it (``docs/api-notes.md`` §2.1).
    """
    params = request.url.params
    if "start" not in params and "limit" not in params:
        return httpx.Response(200, json=rows if bare else {"success": True, "data": rows})
    start = int(params.get("start", 0))
    limit = min(int(params.get("limit", 20)), 100)
    window = rows[start : start + limit]
    return httpx.Response(
        200,
        json={
            "success": True,
            "data": window,
            "pagination": {
                "totalItems": len(rows),
                "hasNextPage": start + len(window) < len(rows),
                "currentPage": start // max(limit, 1) + 1,
                "itemsPerPage": limit,
            },
        },
    )


def object_answer(spec: ArcaneSpec, method: str, path: str, scale: Scale = REALISTIC) -> Any:
    """A generated answer for a non-list operation (``None`` when the spec has no JSON schema for it)."""
    schema = response_schema(spec, method, path)
    if schema is None:
        return None
    properties = schema.get("properties") or {}
    if "data" in properties and "success" in properties:
        # Arcane's envelope: only `success` and `data` are sent for a single environment.
        return {"success": True, "data": example(spec, properties["data"], "data", 0, scale, depth=0)}
    return example(spec, schema, "data", 0, scale, depth=0)


def stream_body(lines: int, line_length: int) -> bytes:
    """An NDJSON action stream: ``lines`` log records of ``line_length`` characters, then ``done``."""
    out = [json.dumps({"type": "activity", "activityId": "0000002a-7a3d-4c55-9e0f-2a6f3b1c9d10"})]
    out += [json.dumps({"type": "log", "log": f"{i:04d} " + text(line_length - 5, i)}) for i in range(lines)]
    out.append(json.dumps({"done": True}))
    return ("\n".join(out) + "\n").encode()


def size(value: Any) -> int:
    """Characters of ``value`` as compact JSON — what the old pass-through tools handed to the client."""
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))
